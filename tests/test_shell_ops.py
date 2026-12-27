import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import python_shell_command
from mcp.types import CallToolResult

import local_shell_mcp.shell_ops as shell_ops_module
from local_shell_mcp.errors import PathNotFoundError
from local_shell_mcp.models import CommandResult
from local_shell_mcp.settings import get_settings
from local_shell_mcp.shell_ops import (
    _close_process_transport,
    clamp_timeout,
    resize_shell,
    run_shell,
    send_shell,
)
from local_shell_mcp.tmux_helper import TmuxSelection
from local_shell_mcp.tools import build_mcp


@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX cat")
@pytest.mark.parametrize("backend", ["shell", "exec"])
def test_one_shot_leaves_stdio_request_unread(tmp_path, monkeypatch, backend):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    driver = """
import asyncio, json, sys
from local_shell_mcp.shell_ops import _run_exec, run_shell
call = run_shell("cat", timeout_s=3) if sys.argv[1] == "shell" else _run_exec(["cat"], timeout_s=3)
result = asyncio.run(call)
print(json.dumps([result.timed_out, result.exit_code, result.stdout]))
"""
    request = b'{"jsonrpc":"2.0","method":"tools/list","id":2}\n'
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdin:
        with os.fdopen(writer, "wb") as client, subprocess.Popen(
            [sys.executable, "-c", driver, backend], stdin=stdin, stdout=subprocess.PIPE
        ) as child:
            client.write(request)
            client.flush()
            stdout, _ = child.communicate(timeout=15)
        assert child.returncode == 0
        assert stdin.readline() == request
        assert json.loads(stdout) == [False, 0, ""]


@pytest.mark.asyncio
async def test_run_shell_tool_returns_output_after_command_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    # Leave room for interpreter startup on contended hosted runners. The
    # registration-boundary regression below separately checks the race.
    response = await build_mcp().call_tool(
        "run_shell",
        {
            "command": python_shell_command(
                'import sys, time; print("partial-out", flush=True); '
                'print("partial-err", file=sys.stderr, flush=True); time.sleep(60)'
            ),
            "timeout_s": 15,
        },
    )
    payload = json.loads(response[0][0].text)
    result = payload["data"]

    assert result["timed_out"] is True
    assert "partial-out" in result["stdout"]
    assert "partial-err" in result["stderr"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shell", "exec"])
async def test_timeout_drains_output_from_late_registered_process(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()

    stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
    stdout.feed_data(b"partial-out")
    stderr.feed_data(b"partial-err")
    process = SimpleNamespace(stdout=stdout, stderr=stderr, stdin=None, returncode=None)

    async def spawn(*args, **kwargs):
        return process

    async def late_registration(awaitable):
        # Model a child that has emitted bytes while the registration handshake
        # is pending. Return its owned handle only when the deadline cancels us.
        proc = await awaitable
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return proc, True

    async def terminate(proc):
        assert proc is process
        proc.returncode = -15
        stdout.feed_eof()
        stderr.feed_eof()
        return ""

    monkeypatch.setattr(shell_ops_module, "_spawn_process", spawn)
    monkeypatch.setattr(shell_ops_module.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(shell_ops_module, "_await_process_start", late_registration)
    monkeypatch.setattr(shell_ops_module, "_terminate_process_group", terminate)
    try:
        if mode == "shell":
            result = await run_shell("echo unused", timeout_s=1)
        else:
            result = await shell_ops_module._run_exec(["unused"], timeout_s=1)
        assert result.timed_out is True
        assert result.exit_code == -15
        assert result.stdout == "partial-out"
        assert result.stderr == "partial-err"
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_run_shell_tool_clamps_timeout_above_max(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    response = await build_mcp().call_tool(
        "run_shell", {"command": python_shell_command("print('ok')"), "timeout_s": 3601}
    )
    assert response[1]["ok"] is True
    assert response[1]["data"]["stdout"].strip() == "ok"


@pytest.mark.asyncio
async def test_run_shell_tool_accepts_one_hour_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    response = await build_mcp().call_tool(
        "run_shell", {"command": python_shell_command("print('ok')"), "timeout_s": 3600}
    )
    assert response[1]["ok"] is True
    assert response[1]["data"]["exit_code"] == 0
    assert response[1]["data"]["stdout"].strip() == "ok"
    assert "ok" not in response[1]["data"]


@pytest.mark.asyncio
async def test_run_python_tool_accepts_one_hour_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    response = await build_mcp().call_tool(
        "run_python", {"code": "print('ok')", "timeout_s": 3600}
    )
    assert response[1]["ok"] is True
    assert response[1]["data"]["exit_code"] == 0
    assert response[1]["data"]["stdout"].strip() == "ok"
    assert "ok" not in response[1]["data"]


def test_run_shell_timeout_uses_configured_default(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_DEFAULT_TIMEOUT_S", "45")
    get_settings.cache_clear()

    assert clamp_timeout(None) == 45
    assert clamp_timeout(0) == 45


def test_run_shell_timeout_clamps_to_configured_max(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    assert clamp_timeout(3600) == 3600
    assert clamp_timeout(3601) == 3600


@pytest.mark.asyncio
async def test_close_process_transport_closes_stdin_and_transport():
    events = []

    class FakeStdin:
        def close(self):
            events.append("stdin-close")

        async def wait_closed(self):
            events.append("stdin-wait-closed")

    class FakeTransport:
        def close(self):
            events.append("transport-close")

    class FakeProcess:
        stdin = FakeStdin()
        _transport = FakeTransport()

    await _close_process_transport(FakeProcess())  # type: ignore[arg-type]

    assert events == ["stdin-close", "stdin-wait-closed", "transport-close"]


@pytest.mark.asyncio
async def test_run_shell_timeout_includes_subprocess_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    async def hanging_spawn(command: str, cwd: str):  # noqa: ARG001
        await asyncio.sleep(5)

    monkeypatch.setattr("local_shell_mcp.shell_ops._spawn_process", hanging_spawn)

    result = await run_shell("echo never", timeout_s=1)

    assert result.ok is False
    assert result.timed_out is True
    assert result.exit_code is None
    assert "Timed out while starting subprocess" in result.stderr


@pytest.mark.asyncio
async def test_run_shell_fast_command_succeeds(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    result = await run_shell("echo ok", timeout_s=5)

    assert result.ok is True
    assert result.timed_out is False
    assert "ok" in result.stdout


@pytest.mark.asyncio
async def test_run_shell_tool_reports_missing_shell_executable(tmp_path, monkeypatch):
    executable = "local-shell-mcp-missing-shell-issue-106"
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", executable)
    get_settings.cache_clear()

    result = await build_mcp().call_tool("run_shell", {"command": "echo ok"})

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert result.structuredContent["ok"] is False
    assert result.structuredContent["message"] == f"Shell executable not found: {executable}"
    data = result.structuredContent["data"]
    assert data["status"] == "executable_not_found"
    assert data["error_type"] == "FileNotFoundError"
    assert data["executable"] == executable
    assert data["command"] == "echo ok"
    assert "path" not in data
    assert str(tmp_path) not in result.structuredContent["message"]


@pytest.mark.asyncio
async def test_spawn_process_reports_vanished_cwd_as_path_error(tmp_path, monkeypatch):
    missing_cwd = tmp_path / "vanished"

    async def fail_spawn(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        raise FileNotFoundError(2, "No such file or directory", str(missing_cwd))

    monkeypatch.setattr(shell_ops_module.asyncio, "create_subprocess_exec", fail_spawn)

    with pytest.raises(PathNotFoundError) as raised:
        await shell_ops_module._spawn_process("echo ok", str(missing_cwd))

    assert raised.value.path == missing_cwd


@pytest.mark.asyncio
async def test_run_shell_streams_and_bounds_large_output(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    result = await run_shell(
        python_shell_command('import sys; sys.stdout.write("x" * 200000)'),
        timeout_s=5,
        max_output_bytes=1000,
    )

    assert result.ok is True
    assert result.truncated is True
    assert len(result.stdout.encode()) == 1000
    assert result.stderr == ""


@pytest.mark.asyncio
async def test_run_shell_timeout_marks_result_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    result = await run_shell(python_shell_command("import time; time.sleep(30)"), timeout_s=1)

    assert result.ok is False
    assert result.timed_out is True


@pytest.mark.asyncio
async def test_resize_shell_resizes_tmux_window(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "local_shell_mcp.shell_ops._use_windows_persistent_shell_backend", lambda: False
    )
    monkeypatch.setattr(
        "local_shell_mcp.shell_ops.resolve_tmux",
        lambda: TmuxSelection("tmux", "system"),
    )

    async def fake_tmux(args: list[str], timeout_s: int = 10):
        calls.append((args, timeout_s))
        return CommandResult(
            ok=True,
            exit_code=0,
            timed_out=False,
            duration_ms=1,
            cwd=".",
            command="tmux",
        )

    monkeypatch.setattr("local_shell_mcp.shell_ops.tmux", fake_tmux)

    result = await resize_shell("session-1", 180, 42)

    assert result == {
        "session_id": "session-1",
        "cols": 180,
        "rows": 42,
        "resized": True,
        "backend": "tmux",
    }
    assert calls == [
        (["resize-window", "-t", "session-1", "-x", "180", "-y", "42"], 10)
    ]


@pytest.mark.asyncio
async def test_resize_shell_rejects_invalid_dimensions():
    with pytest.raises(ValueError, match="cols must be between"):
        await resize_shell("session-1", 10, 24)
    with pytest.raises(ValueError, match="rows must be between"):
        await resize_shell("session-1", 80, 2)


@pytest.mark.asyncio
async def test_send_shell_invokes_tmux_promptly(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "local_shell_mcp.shell_ops._use_windows_persistent_shell_backend", lambda: False
    )
    monkeypatch.setattr(
        "local_shell_mcp.shell_ops.resolve_tmux",
        lambda: TmuxSelection("tmux", "system"),
    )

    async def fake_tmux(args: list[str], timeout_s: int = 10):
        calls.append((args, timeout_s))
        return CommandResult(
            ok=True,
            exit_code=0,
            timed_out=False,
            duration_ms=1,
            cwd=".",
            command="tmux",
        )

    monkeypatch.setattr("local_shell_mcp.shell_ops.tmux", fake_tmux)

    result = await asyncio.wait_for(
        send_shell("session-1", "echo $HOME && Enter", enter=True), timeout=1
    )

    assert result == {"session_id": "session-1", "sent_bytes": 19, "enter": True}
    assert calls == [
        (["send-keys", "-t", "session-1", "-l", "echo $HOME && Enter"], 10),
        (["send-keys", "-t", "session-1", "Enter"], 10),
    ]


@pytest.mark.asyncio
async def test_run_shell_uses_unused_stderr_budget_for_stdout(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    result = await run_shell(
        python_shell_command('import sys; sys.stdout.write("x" * 1500)'),
        timeout_s=5,
        max_output_bytes=2000,
    )

    assert result.ok is True
    assert result.truncated is False
    assert len(result.stdout.encode()) == 1500
    assert result.stderr == ""


@pytest.mark.asyncio
async def test_run_shell_shares_total_budget_between_streams(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    result = await run_shell(
        python_shell_command(
            'import sys; sys.stdout.write("o" * 900); sys.stderr.write("e" * 900)'
        ),
        timeout_s=5,
        max_output_bytes=1000,
    )

    assert result.ok is True
    assert result.truncated is True
    assert len(result.stdout.encode()) == 500
    assert len(result.stderr.encode()) == 500
    assert len(result.stdout.encode()) + len(result.stderr.encode()) == 1000


@pytest.mark.asyncio
async def test_tmux_command_uses_selected_binary_and_private_socket(tmp_path, monkeypatch):
    from local_shell_mcp import shell_ops
    from local_shell_mcp.tmux_helper import TmuxSelection

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", "/bin/bash")
    get_settings.cache_clear()
    calls = []

    async def fake_run_exec(
        argv, *, cwd=".", timeout_s=10, env=None, bypass_limit=False
    ):
        calls.append((argv, cwd, timeout_s, env, bypass_limit))
        return CommandResult(
            ok=True,
            exit_code=0,
            timed_out=False,
            duration_ms=1,
            cwd=cwd,
            command="tmux",
        )

    monkeypatch.setattr(shell_ops, "resolve_tmux", lambda: TmuxSelection("/opt/lsm/tmux", "bundled"))
    monkeypatch.setattr(shell_ops, "tmux_socket_name", lambda: "lsm-test")
    monkeypatch.setattr(shell_ops, "_run_exec", fake_run_exec)

    result = await shell_ops.tmux(["list-sessions"], timeout_s=5)

    assert result.ok is True
    assert calls[0][:3] == (["/opt/lsm/tmux", "-L", "lsm-test", "list-sessions"], ".", 5)
    assert calls[0][3]["SHELL"] == "/bin/bash"
    assert calls[0][4] is False


@pytest.mark.asyncio
async def test_unix_persistent_shell_falls_back_when_tmux_is_missing(tmp_path, monkeypatch):
    import os

    if os.name == "nt":
        pytest.skip("Unix fallback test")

    from local_shell_mcp import shell_ops
    from local_shell_mcp.tmux_helper import TmuxSelection

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    monkeypatch.setattr(shell_ops, "resolve_tmux", lambda: TmuxSelection(None, "native"))

    session = await shell_ops.start_shell(cwd=".", name="native-fallback")
    try:
        assert session["backend"] == "native"
        await shell_ops.send_shell(
            session["session_id"],
            "printf 'fallback-ready\\n'\r",
            enter=False,
        )
        deadline = time.monotonic() + 2
        output = ""
        while time.monotonic() < deadline:
            output = (await shell_ops.read_shell(session["session_id"], 20))["output"]
            if "fallback-ready" in output:
                break
            await asyncio.sleep(0.05)
        assert "fallback-ready" in output

        native = shell_ops._NATIVE_SHELL_SESSIONS[session["session_id"]]
        await shell_ops.send_shell(session["session_id"], "sleep 30\r", enter=False)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if shell_ops._native_descendant_pids(native.process.pid):
                break
            await asyncio.sleep(0.05)
        assert shell_ops._native_descendant_pids(native.process.pid)

        await shell_ops.send_shell(session["session_id"], "\x03", enter=False)
        await shell_ops.send_shell(
            session["session_id"],
            "printf 'interrupt-survived\\n'\r",
            enter=False,
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            output = (await shell_ops.read_shell(session["session_id"], 20))["output"]
            if "interrupt-survived" in output:
                break
            await asyncio.sleep(0.05)
        assert "interrupt-survived" in output

        listed = await shell_ops.list_shells()
        assert any(row["session_id"] == session["session_id"] for row in listed["sessions"])
    finally:
        await shell_ops.kill_shell(session["session_id"])


@pytest.mark.asyncio
async def test_native_pipe_shell_translates_terminal_enter_and_interrupt(monkeypatch):
    from local_shell_mcp import shell_ops

    class Stdin:
        def __init__(self):
            self.writes = []

        def write(self, data):
            self.writes.append(data)

        async def drain(self):
            return None

    stdin = Stdin()
    signals = []
    process = SimpleNamespace(
        stdin=stdin,
        returncode=None,
        pid=42,
    )
    session = shell_ops.NativeShellSession(
        session_id="native-terminal",
        process=process,
        cwd=Path("."),
        command="shell",
        created=0,
        output=shell_ops.TailBuffer(1024, bytearray()),
        readers=[],
        lock=asyncio.Lock(),
    )
    monkeypatch.setitem(shell_ops._NATIVE_SHELL_SESSIONS, session.session_id, session)
    monkeypatch.setattr(shell_ops.sys, "platform", "linux")
    monkeypatch.setattr(shell_ops, "_native_descendant_pids", lambda pid: [84])
    monkeypatch.setattr(
        shell_ops.os,
        "kill",
        lambda pid, value: signals.append((pid, value)),
        raising=False,
    )

    await shell_ops._native_send_shell(session.session_id, "printf ok\r", enter=False)
    await shell_ops._native_send_shell(session.session_id, "\x03", enter=False)

    assert stdin.writes == [b"printf ok\n"]
    assert signals == [(84, shell_ops.signal.SIGINT)]


@pytest.mark.asyncio
async def test_native_pipe_shell_ctrl_c_clears_idle_input(monkeypatch):
    from local_shell_mcp import shell_ops

    class Stdin:
        def __init__(self):
            self.writes = []

        def write(self, data):
            self.writes.append(data)

        async def drain(self):
            return None

    stdin = Stdin()
    session = shell_ops.NativeShellSession(
        session_id="native-idle",
        process=SimpleNamespace(stdin=stdin, returncode=None, pid=42),
        cwd=Path("."),
        command="shell",
        created=0,
        output=shell_ops.TailBuffer(1024, bytearray()),
        readers=[],
        lock=asyncio.Lock(),
    )
    monkeypatch.setitem(shell_ops._NATIVE_SHELL_SESSIONS, session.session_id, session)
    monkeypatch.setattr(shell_ops.sys, "platform", "linux")
    monkeypatch.setattr(shell_ops, "_native_descendant_pids", lambda pid: [])

    await shell_ops._native_send_shell(session.session_id, "echo should-not-run", enter=False)
    await shell_ops._native_send_shell(session.session_id, "\x03", enter=False)
    await shell_ops._native_send_shell(session.session_id, "echo safe\r", enter=False)

    assert stdin.writes == [b"echo safe\n"]
    assert session.input_buffer == bytearray()
    assert b"^C\n" in session.output.data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("character", "erase"), [("x", "\x08"), ("é", "\x7f"), ("界", "\x08"), ("🐍", "\x7f")]
)
async def test_native_pipe_shell_buffers_line_editing(monkeypatch, character, erase):
    from local_shell_mcp import shell_ops

    class Stdin:
        def __init__(self):
            self.writes = []

        def write(self, data):
            self.writes.append(data)

        async def drain(self):
            return None

    stdin = Stdin()
    session = shell_ops.NativeShellSession(
        session_id="native-editing",
        process=SimpleNamespace(stdin=stdin, returncode=None, pid=42),
        cwd=Path("."),
        command="shell",
        created=0,
        output=shell_ops.TailBuffer(1024, bytearray()),
        readers=[],
        lock=asyncio.Lock(),
    )
    monkeypatch.setitem(shell_ops._NATIVE_SHELL_SESSIONS, session.session_id, session)
    monkeypatch.setattr(shell_ops.sys, "platform", "linux")
    monkeypatch.setattr(shell_ops, "_native_descendant_pids", lambda pid: [])

    await shell_ops._native_send_shell(session.session_id, f"echo a{character}", enter=False)
    await shell_ops._native_send_shell(session.session_id, f"{erase}b\r\n", enter=False)
    await shell_ops._native_send_shell(session.session_id, "\x7fnext", enter=True)

    assert stdin.writes == [b"echo ab\n", b"next\n"]
    assert session.input_buffer == bytearray()
    assert f"echo a{character}\b \bb\nnext\n".encode() in session.output.data


@pytest.mark.asyncio
async def test_native_windows_shell_ctrl_c_fallback_and_ctrl_break(monkeypatch):
    from local_shell_mcp import shell_ops

    class Stdin:
        def __init__(self):
            self.writes = []

        def write(self, data):
            self.writes.append(data)

        async def drain(self):
            return None

    class Process:
        def __init__(self, stdin):
            self.stdin = stdin
            self.returncode = None
            self.pid = 42
            self.signals = []

        def send_signal(self, value):
            self.signals.append(value)
            if len(self.signals) == 1:
                raise OSError("ctrl-break unavailable")

    stdin = Stdin()
    process = Process(stdin)
    session = shell_ops.NativeShellSession(
        session_id="native-windows",
        process=process,
        cwd=Path("."),
        command="shell",
        created=0,
        output=shell_ops.TailBuffer(1024, bytearray()),
        readers=[],
        lock=asyncio.Lock(),
    )
    monkeypatch.setitem(shell_ops._NATIVE_SHELL_SESSIONS, session.session_id, session)
    monkeypatch.setattr(shell_ops.sys, "platform", "win32")
    monkeypatch.setattr(shell_ops.signal, "CTRL_BREAK_EVENT", 123, raising=False)

    await shell_ops._native_send_shell(session.session_id, "one\r\ntwo\x03three", enter=True)
    await shell_ops._native_send_shell(session.session_id, "\x03", enter=False)

    assert stdin.writes == [b"one\r\ntwo", b"\x03", b"three\r\n"]
    assert process.signals == [123, 123]


@pytest.mark.asyncio
async def test_native_shell_rejects_missing_stdin(monkeypatch):
    from local_shell_mcp import shell_ops

    session = shell_ops.NativeShellSession(
        session_id="native-no-stdin",
        process=SimpleNamespace(stdin=None, returncode=None, pid=42),
        cwd=Path("."),
        command="shell",
        created=0,
        output=shell_ops.TailBuffer(1024, bytearray()),
        readers=[],
        lock=asyncio.Lock(),
    )
    monkeypatch.setitem(shell_ops._NATIVE_SHELL_SESSIONS, session.session_id, session)

    with pytest.raises(RuntimeError, match="has no stdin"):
        await shell_ops._native_send_shell(session.session_id, "echo")


def test_native_descendant_pids_are_deepest_first(monkeypatch):
    from local_shell_mcp import shell_ops

    monkeypatch.setattr(
        shell_ops.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout="42 1\n84 42\n126 84\n100 42\ninvalid\n"
        ),
    )

    descendants = shell_ops._native_descendant_pids(42)

    assert descendants[0] == 126
    assert set(descendants) == {84, 100, 126}


@pytest.mark.asyncio
async def test_shell_mutation_idempotency_replays_cached_result(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    calls = 0

    async def callback():
        nonlocal calls
        calls += 1
        return {"session_id": "shell-1", "sent_bytes": 4}

    payload = {"session_id": "shell-1", "input_text": "echo", "enter": True}
    first = await shell_ops_module._run_shell_mutation_once(
        "send", "request-1", payload, callback
    )
    replay = await shell_ops_module._run_shell_mutation_once(
        "send", "request-1", payload, callback
    )

    assert replay == first
    assert calls == 1


@pytest.mark.asyncio
async def test_shell_mutation_idempotency_rejects_changed_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    calls = 0

    async def callback():
        nonlocal calls
        calls += 1
        return {"ok": True}

    await shell_ops_module._run_shell_mutation_once(
        "send", "request-2", {"session_id": "shell-1", "input_text": "echo a"}, callback
    )

    with pytest.raises(ValueError, match="different shell request"):
        await shell_ops_module._run_shell_mutation_once(
            "send",
            "request-2",
            {"session_id": "shell-1", "input_text": "echo b"},
            callback,
        )

    assert calls == 1


@pytest.mark.asyncio
async def test_shell_mutation_idempotency_keeps_uncertain_outcome_for_same_request(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    calls = 0
    payload = {"session_id": "shell-1", "input_text": "start job", "enter": True}

    async def ambiguous_callback():
        nonlocal calls
        calls += 1
        raise RuntimeError("connection lost after send")

    with pytest.raises(RuntimeError, match="connection lost after send"):
        await shell_ops_module._run_shell_mutation_once(
            "send", "request-3", payload, ambiguous_callback
        )

    async def retry_callback():
        nonlocal calls
        calls += 1
        return {"ok": True}

    with pytest.raises(RuntimeError, match="outcome is still being reconciled"):
        await shell_ops_module._run_shell_mutation_once(
            "send", "request-3", payload, retry_callback
        )

    assert calls == 1


@pytest.mark.asyncio
async def test_shutdown_native_shells_reaps_active_sessions_and_children(tmp_path, monkeypatch):
    import os

    if os.name == "nt":
        pytest.skip("POSIX native shell shutdown test")
    from local_shell_mcp import shell_ops
    from local_shell_mcp.settings import get_settings

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    started = await shell_ops._native_start_shell(cwd=str(tmp_path), name="shutdown-test")
    session_id = started["session_id"]
    assert session_id in shell_ops._NATIVE_SHELL_SESSIONS
    pid = shell_ops._NATIVE_SHELL_SESSIONS[session_id].process.pid

    closed = await shell_ops.shutdown_native_shells()
    assert closed >= 1
    assert session_id not in shell_ops._NATIVE_SHELL_SESSIONS
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_native_shell_shutdown_keeps_job_runner_sessions(tmp_path, monkeypatch):
    import os

    if os.name == "nt":
        pytest.skip("POSIX native shell shutdown test")
    from local_shell_mcp import shell_ops
    from local_shell_mcp.settings import get_settings

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    kept = await shell_ops._native_start_shell(cwd=str(tmp_path), name="job-kept")
    dropped = await shell_ops._native_start_shell(cwd=str(tmp_path), name="shell-dropped")
    kept_id = kept["session_id"]
    dropped_id = dropped["session_id"]

    closed = await shell_ops.shutdown_native_shells(keep={kept_id})

    assert closed >= 1
    assert kept_id in shell_ops._NATIVE_SHELL_SESSIONS
    assert shell_ops._NATIVE_SHELL_SESSIONS[kept_id].process.returncode is None
    assert dropped_id not in shell_ops._NATIVE_SHELL_SESSIONS
    await shell_ops._native_kill_shell(kept_id)


@pytest.mark.asyncio
async def test_native_shell_kill_escalates_to_sigkill_when_cancelled(tmp_path, monkeypatch):
    import os
    import signal as signal_module

    if os.name == "nt":
        pytest.skip("POSIX native shell shutdown test")
    from local_shell_mcp import shell_ops
    from local_shell_mcp.settings import get_settings

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    started = await shell_ops._native_start_shell(cwd=str(tmp_path), name="cancel-test")
    session_id = started["session_id"]
    session = shell_ops._NATIVE_SHELL_SESSIONS[session_id]
    proc = session.process

    async def never_finishes(_proc):
        await asyncio.sleep(60)

    monkeypatch.setattr(shell_ops, "_native_stop_process", never_finishes)
    task = asyncio.create_task(shell_ops._native_kill_shell(session_id))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.wait_for(proc.wait(), timeout=2.0)
    assert proc.returncode == -signal_module.SIGKILL
    for reader in session.readers:
        reader.cancel()
    await asyncio.gather(*session.readers, return_exceptions=True)
