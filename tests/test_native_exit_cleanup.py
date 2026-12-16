"""Real process cleanup on each natural-exit eviction path."""
import asyncio
import gc
import sys

import pytest

from local_shell_mcp import shell_ops as ops
from local_shell_mcp.settings import get_settings


@pytest.mark.parametrize("eviction", ["list", "lookup", "new_start"])
async def test_native_natural_exit_closes_pipes(tmp_path, monkeypatch, eviction):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    get_settings.cache_clear()
    name = "natural-exit-probe"
    # Use real stdin/stdout pipe ownership, not the noninteractive runner's DEVNULL.
    monkeypatch.setattr(
        ops, "_persistent_pipe_shell_args",
        lambda command: [sys.executable, "-c", "print('finished')"],
    )
    try:
        result = await ops._native_start_shell(name=name, command="echo synthetic")
        session = ops._NATIVE_SHELL_SESSIONS[result["session_id"]]
        proc = session.process
        await asyncio.wait_for(proc.wait(), timeout=10)
        await asyncio.gather(*session.readers)
        assert proc.stdin is not None
        if eviction == "list":
            assert not any(row["session_id"] == name for row in (await ops._native_list_shells())["sessions"])
        elif eviction == "lookup":
            with pytest.raises(RuntimeError, match="exited"):
                await ops._native_send_shell(name, "echo no")
        else:
            await ops._native_start_shell(name=name, command="echo synthetic")
        # Require cleanup *before* the loop closes, not eventual GC.
        assert proc.stdin.is_closing()
        assert proc._transport.is_closing()
        assert all(task.done() for task in session.readers)
        del proc, session
        gc.collect()
        await asyncio.sleep(0)
    finally:
        if name in ops._NATIVE_SHELL_SESSIONS:
            await ops._native_kill_shell(name)
        get_settings.cache_clear()


@pytest.mark.parametrize("eviction", ["list", "lookup", "new_start"])
async def test_native_exit_with_inherited_output_pipe(tmp_path, monkeypatch, eviction):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    get_settings.cache_clear()
    name = "inherited-pipe-probe"
    code = (
        "import subprocess,sys; "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(4)']); "
        "print('parent-exit',flush=True)"
    )
    monkeypatch.setattr(ops, "_persistent_pipe_shell_args", lambda command: [sys.executable, "-c", code])
    session = None
    try:
        result = await ops._native_start_shell(name=name, command="echo synthetic")
        session = ops._NATIVE_SHELL_SESSIONS[result["session_id"]]
        proc = session.process
        deadline = asyncio.get_running_loop().time() + 3
        while proc.returncode is None and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(.02)
        assert proc.returncode == 0
        # The root has exited, but a descendant still owns its stdout pipe.
        assert any(not task.done() for task in session.readers)
        if eviction == "list":
            assert not any(row["session_id"] == name for row in (await ops._native_list_shells())["sessions"])
        elif eviction == "lookup":
            with pytest.raises(RuntimeError, match="exited"):
                await ops._native_send_shell(name, "echo no")
        else:
            monkeypatch.setattr(ops, "_persistent_pipe_shell_args",
                                lambda command: [sys.executable, "-c", "print('next')"])
            await ops._native_start_shell(name=name, command="echo next")
        assert proc._transport.is_closing()
        assert all(task.done() for task in session.readers)
    finally:
        # Even the intentionally failing baseline must release its own handles.
        if session is not None:
            for task in session.readers:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*session.readers, return_exceptions=True)
            await ops._close_process_transport(session.process)
        if name in ops._NATIVE_SHELL_SESSIONS:
            await ops._native_kill_shell(name)
        get_settings.cache_clear()


def _exited_session(tmp_path, name, readers):
    from types import SimpleNamespace

    return ops.NativeShellSession(
        name, SimpleNamespace(returncode=0), tmp_path, "synthetic", 1,
        ops.TailBuffer(100, bytearray()), readers, asyncio.Lock(),
    )


async def test_retirement_survives_cancelled_list_and_concurrent_shutdown(tmp_path, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    closed = []
    original_wait = asyncio.wait

    async def gated_wait(tasks, **kwargs):
        entered.set()
        await release.wait()
        return await original_wait(tasks, timeout=0)

    async def close(proc):
        closed.append(proc)

    monkeypatch.setattr(ops.asyncio, "wait", gated_wait)
    monkeypatch.setattr(ops, "_close_process_transport", close)
    reader = asyncio.create_task(asyncio.Event().wait())
    session = _exited_session(tmp_path, "cancelled-list", [reader])
    monkeypatch.setattr(ops, "_NATIVE_SHELL_SESSIONS", {session.session_id: session})
    listing = asyncio.create_task(ops._native_list_shells())
    shutdown = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        listing.cancel()
        await asyncio.sleep(0)
        assert ops._NATIVE_SHELL_SESSIONS[session.session_id] is session
        shutdown = asyncio.create_task(ops.shutdown_native_shells())
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(listing, 2)
        assert await asyncio.wait_for(shutdown, 2) == 1
        assert reader.cancelled()
        assert closed == [session.process]
        assert not ops._NATIVE_SHELL_SESSIONS
    finally:
        release.set()
        reader.cancel()
        await asyncio.gather(listing, reader, *([shutdown] if shutdown else []), return_exceptions=True)


async def test_retirement_drains_exited_sessions_concurrently(tmp_path, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    closed = []

    async def close(proc):
        closed.append(proc)
        if len(closed) == 3:
            entered.set()
        await release.wait()

    monkeypatch.setattr(ops, "_close_process_transport", close)
    sessions = {name: _exited_session(tmp_path, name, []) for name in ("one", "two", "three")}
    monkeypatch.setattr(ops, "_NATIVE_SHELL_SESSIONS", sessions.copy())
    listing = asyncio.create_task(ops._native_list_shells())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert len(ops._NATIVE_SHELL_SESSIONS) == 3
        release.set()
        assert await asyncio.wait_for(listing, 2) == {"sessions": []}
        assert not ops._NATIVE_SHELL_SESSIONS
    finally:
        release.set()
        await asyncio.gather(listing, return_exceptions=True)


async def test_retirement_discards_exited_session_from_closed_loop(tmp_path, monkeypatch):
    async def close(proc):
        pytest.fail("cannot close a transport through an already closed owner loop")

    monkeypatch.setattr(ops, "_close_process_transport", close)
    owner = asyncio.new_event_loop()
    try:
        reader = owner.create_future()
        reader.set_result(None)
    finally:
        owner.close()
    session = _exited_session(tmp_path, "stale-loop", [reader])
    monkeypatch.setattr(ops, "_NATIVE_SHELL_SESSIONS", {session.session_id: session})

    assert await ops._native_list_shells() == {"sessions": []}
    assert not ops._NATIVE_SHELL_SESSIONS
