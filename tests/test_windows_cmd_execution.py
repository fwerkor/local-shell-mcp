"""Native one-shot CMD must receive its command tail unchanged."""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from local_shell_mcp import process_utils, shell_ops
from local_shell_mcp.settings import get_settings


@pytest.mark.parametrize("shell", ["cmd", "C:/Program Files/Custom/cmd.exe"])
async def test_cmd_spawn_passes_raw_tail_and_existing_process_options(monkeypatch, shell):
    command = 'echo before & "C:\\tools with spaces\\findstr.exe" "marker" "file.txt"'
    raw_spawn = AsyncMock()
    argv_spawn = AsyncMock()
    monkeypatch.setattr(shell_ops, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(shell_ops, "_shell_command_args", lambda _: [shell, "/S", "/C", command])
    monkeypatch.setattr(shell_ops, "create_raw_windows_subprocess", raw_spawn)
    monkeypatch.setattr(shell_ops.asyncio, "create_subprocess_exec", argv_spawn)
    monkeypatch.setattr(shell_ops, "subprocess_env", lambda: {"VISIBLE": "yes"})
    monkeypatch.setattr(shell_ops, "managed_process_kwargs", lambda: {"creationflags": 8})

    await shell_ops._spawn_process(command, "workspace")

    raw_spawn.assert_awaited_once_with(
        f'{subprocess.list2cmdline([shell])} /S /C "{command}"',
        cwd="workspace",
        env={"VISIBLE": "yes"},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=False,
        creationflags=8,
    )
    argv_spawn.assert_not_awaited()


async def test_raw_transport_does_not_rewrap_or_use_shell_true(monkeypatch):
    loop = asyncio.get_running_loop()
    transport = SimpleNamespace(get_pid=lambda: 1234)
    spawn = AsyncMock(return_value=transport)
    monkeypatch.setattr(loop, "_make_subprocess_transport", spawn)
    command_line = 'cmd /S /C "echo "literal""'

    process = await process_utils.create_raw_windows_subprocess(
        command_line, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )

    args, kwargs = spawn.await_args
    assert isinstance(args[0], asyncio.subprocess.SubprocessStreamProtocol)
    assert args[1:] == (command_line, False, None, -1, -1, 0)
    assert kwargs == {}
    assert process.pid == 1234


@pytest.fixture
def cmd_workspace(tmp_path, monkeypatch):
    cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(cmd))
    get_settings.cache_clear()
    try:
        yield cmd, tmp_path
    finally:
        get_settings.cache_clear()


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows CMD")
@pytest.mark.parametrize("case", ["compound", "redirect", "literal", "nonzero", "unquoted"])
async def test_cmd_one_shot_matches_raw_s_c_contract(cmd_workspace, case):
    cmd, cwd = cmd_workspace
    executable = cwd / "tools with spaces é" / "findstr.exe"
    executable.parent.mkdir()
    shutil.copy2(cmd.with_name("findstr.exe"), executable)
    (cwd / "input file.txt").write_text("lsm-marker\n", encoding="ascii")
    quoted = f'"{executable}" "lsm-marker" "input file.txt"'
    command = {
        "compound": f"echo before & {quoted} & echo after",
        "redirect": f'{quoted} > "output file.txt" & type "output file.txt"',
        "literal": 'echo "literal quotes"',
        "nonzero": 'echo "before" & exit /b 7',
        "unquoted": f'{executable} "lsm-marker" "input file.txt"',
    }[case]
    reference = subprocess.run(
        f'"{cmd}" /S /C "{command}"',
        executable=str(cmd),
        cwd=cwd,
        capture_output=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    result = await shell_ops.run_shell(command, timeout_s=30)
    assert not result.timed_out
    assert result.exit_code == reference.returncode
    assert result.stdout == reference.stdout.decode(errors="replace")
    assert result.stderr == reference.stderr.decode(errors="replace")
    if case in {"compound", "redirect"}:
        assert result.ok and "lsm-marker" in result.stdout
        assert not result.stderr.strip()
    if case == "unquoted":
        assert not result.ok  # /S /C deliberately differs from the shell=True /C path.


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows CMD")
async def test_cmd_bare_executable_preserves_environment_and_output_limit(cmd_workspace, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", "cmd.exe")
    monkeypatch.setenv("LOCAL_SHELL_MCP_EXAMPLE_SECRET", "should-not-leak")
    monkeypatch.setenv("VISIBLE_TO_SHELL", "visible")
    get_settings.cache_clear()
    # Inspect each variable independently: CMD can treat the remainder of
    # a compound IF command as conditional, even after an ampersand.
    result = await shell_ops.run_shell('echo %VISIBLE_TO_SHELL%', timeout_s=30)
    assert result.ok
    assert result.stdout.strip() == "visible"

    result = await shell_ops.run_shell('set LOCAL_SHELL_MCP_EXAMPLE_SECRET', timeout_s=30)
    assert not result.timed_out
    assert result.exit_code == 1
    assert not result.stdout.strip()

    result = await shell_ops.run_shell(
        'for /L %i in (1,1,500) do @echo 0123456789',
        timeout_s=30,
        max_output_bytes=128,
    )
    assert result.ok and result.truncated
    assert len(result.stdout.encode()) <= 128


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows CMD")
@pytest.mark.parametrize("conpty_available", [False, True])
async def test_persistent_cmd_job_with_spaced_state_and_workspace(tmp_path, monkeypatch, conpty_available):
    from local_shell_mcp import conpty_ops, jobs

    if conpty_available and not conpty_ops.is_available():
        pytest.skip("pywinpty not installed")
    if not conpty_available:
        monkeypatch.setattr(conpty_ops, "is_available", lambda: False)
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state with spaces"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "file")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(cmd))
    get_settings.cache_clear()
    job_id = None
    try:
        job = await jobs.start_job('echo "job marker"')
        job_id = job["job_id"]
        for attempt in (1, 2):
            if attempt == 2:
                await jobs.retry_job(job_id)
            for _ in range(300):
                result = await jobs.tail_job(job_id)
                row = result["job"]
                if row["status"] not in {"starting", "running", "retrying"}:
                    break
                await asyncio.sleep(0.1)
            assert row["status"] == "succeeded", result
            assert row["exit_code"] == 0, result
            assert row["attempts"] == attempt, result
            # Background jobs must use native tree ownership even with ConPTY installed.
            assert row["backend"] == "native", result
            assert result["output"].strip() == '"job marker"', result
    finally:
        if job_id is not None:
            row = (await jobs.get_job(job_id))["job"]
            if row["status"] in {"starting", "running", "retrying"}:
                await jobs.stop_job(job_id)
        get_settings.cache_clear()
