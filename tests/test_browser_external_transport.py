from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from local_shell_mcp import browser_external_client
from local_shell_mcp.browser_external_client import ExternalBrowserSessionManager
from local_shell_mcp.settings import get_settings


class FakeProcess:
    def __init__(self, response: bytes = b"", *, returncode: int | None = None):
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(response)
        self.stdout.feed_eof()
        self.returncode = returncode

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


def _frame(request_id: int) -> bytes:
    payload = json.dumps({"id": request_id, "ok": True, "result": {}}).encode("ascii")
    return str(len(payload)).encode() + b"\n" + payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response,error_text",
    [
        (b"", "exited unexpectedly"),
        (b"a" * 17 + b"\n", "Invalid browser RPC frame header"),
        (b"67108865\n", "exceeds maximum frame size"),
        (b"nope\n", "invalid literal"),
        (_frame(987), "exited unexpectedly"),
    ],
)
async def test_external_rpc_reader_errors(response: bytes, error_text: str, tmp_path: Path):
    manager = ExternalBrowserSessionManager(tmp_path)
    process = FakeProcess(response)
    manager._process = process
    pending = asyncio.get_running_loop().create_future()
    manager._pending[1] = pending
    await manager._read_responses(process)
    with pytest.raises(RuntimeError, match=error_text):
        await pending
    assert manager._process is None
    assert manager._pending == {}
    assert process.returncode == -9


@pytest.mark.asyncio
async def test_external_rpc_reader_ignores_completed_and_old_process(tmp_path: Path):
    manager = ExternalBrowserSessionManager(tmp_path)
    completed = asyncio.get_running_loop().create_future()
    completed.cancel()
    manager._pending[1] = completed
    process = FakeProcess(_frame(1), returncode=1)
    await manager._read_responses(process)
    assert completed.cancelled()
    assert process.returncode == 1

    another = FakeProcess(returncode=1)
    manager._process = process
    await manager._read_responses(another)
    assert manager._process is process


@pytest.mark.asyncio
async def test_external_discard_rejects_outstanding_calls(tmp_path: Path):
    manager = ExternalBrowserSessionManager(tmp_path)
    future = asyncio.get_running_loop().create_future()
    manager._pending[123] = future
    await manager._discard()
    with pytest.raises(RuntimeError, match="stopped"):
        await future
    await manager._discard()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_write", [True, False])
async def test_external_rpc_write_errors_preserve_or_discard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_write: bool
):
    manager = ExternalBrowserSessionManager(tmp_path)

    class FakeStdin:
        def write(self, data):
            if not cancel_write:
                raise BrokenPipeError("broken pipe")

        async def drain(self):
            if cancel_write:
                raise asyncio.CancelledError()

    process = FakeProcess()
    process.stdin = FakeStdin()
    monkeypatch.setattr(manager, "_spawn", AsyncMock(return_value=process))
    discard = AsyncMock()
    monkeypatch.setattr(manager, "_discard", discard)
    if cancel_write:
        with pytest.raises(asyncio.CancelledError):
            await manager._request("snapshot", "session")
        discard.assert_not_awaited()
    else:
        with pytest.raises(BrokenPipeError, match="broken pipe"):
            await manager._request("snapshot", "session")
        discard.assert_awaited_once()
    assert not manager._pending


@pytest.mark.asyncio
async def test_external_spawn_reuses_stale_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = ExternalBrowserSessionManager(tmp_path)
    manager._process = FakeProcess(returncode=1)
    reader = asyncio.create_task(asyncio.sleep(0))
    await reader
    manager._reader_task = reader
    fresh = FakeProcess(returncode=1)
    monkeypatch.setattr(
        browser_external_client.asyncio,
        "create_subprocess_exec",
        AsyncMock(return_value=fresh),
    )
    try:
        assert await manager._spawn() is fresh
        await manager._discard()
    finally:
        get_settings.cache_clear()


def test_external_frozen_sidecar_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(browser_external_client.sys, "frozen", True, raising=False)
    monkeypatch.setattr(browser_external_client.sys, "_MEIPASS", str(tmp_path), raising=False)
    assert ExternalBrowserSessionManager._service_path() == (
        tmp_path / "local_shell_mcp" / "browser_external" / "browser_external_service.py"
    )


@pytest.mark.asyncio
async def test_external_service_forwards_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import io
    from queue import Queue

    from local_shell_mcp import browser_external_service

    started = asyncio.Event()
    cancelled = asyncio.Event()

    class FakeManager:
        def __init__(self, state_dir):
            pass

        async def act(self, session_id, actions):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def manage(self, **kwargs):
            return {"closed": 0}

    class Input:
        lines: Queue[bytes] = Queue()

        def readline(self):
            return self.lines.get()

    monkeypatch.setattr(browser_external_service, "BrowserSessionManager", FakeManager)
    input_stream = Input()
    input_stream.lines.put(
        json.dumps({"id": 7, "method": "act", "args": ["slow", []], "kwargs": {}}).encode() + b"\n"
    )
    output_stream = io.StringIO()
    service = asyncio.create_task(
        browser_external_service._serve(
            tmp_path, input_stream=input_stream, output_stream=output_stream
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        input_stream.lines.put(b'{"cancel":7}\n')
        await asyncio.wait_for(cancelled.wait(), timeout=3)
        input_stream.lines.put(b'{"cancel":999}\n')
    finally:
        input_stream.lines.put(b"")
        await asyncio.wait_for(service, timeout=3)
    assert not output_stream.getvalue()


@pytest.mark.asyncio
async def test_external_service_cancels_pending_tasks_on_eof(tmp_path, monkeypatch):
    import io
    import time

    from local_shell_mcp import browser_external_service as svc

    cancelled = False
    cleaned_up = False

    class SlowManager:
        def __init__(self, _state_dir):
            pass

        async def start(self, *args, **kwargs):
            nonlocal cancelled
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled = True
                raise

        async def manage(self, action="cleanup"):
            nonlocal cleaned_up
            if action == "cleanup":
                cleaned_up = True
            return {"ok": True}

    monkeypatch.setattr(svc, "BrowserSessionManager", SlowManager)
    inp = io.BytesIO(b'{"id":1,"method":"start","args":[],"kwargs":{}}\n')
    out = io.StringIO()
    started = time.monotonic()
    await svc._serve(tmp_path, input_stream=inp, output_stream=out)
    elapsed = time.monotonic() - started
    assert cancelled is True
    assert cleaned_up is True
    assert elapsed < 2.0


@pytest.mark.asyncio
async def test_external_client_terminate_process_reaps_process_group(tmp_path):
    import os
    import sys

    if os.name == "nt":
        pytest.skip("POSIX process group test")

    from local_shell_mcp.browser_external_client import ExternalBrowserSessionManager

    pid_file = tmp_path / "child.pid"
    script = (
        "import pathlib, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(50):
        if pid_file.exists():
            break
        await asyncio.sleep(0.05)
    assert pid_file.exists()
    child_pid = int(pid_file.read_text(encoding="utf-8").strip())

    await ExternalBrowserSessionManager._terminate_process(proc, grace_seconds=0.2)
    assert proc.returncode is not None
    await asyncio.sleep(0.1)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
