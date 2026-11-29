"""Regression coverage for the native Windows one-shot CMD command tail."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from local_shell_mcp import shell_ops
from local_shell_mcp.errors import ShellExecutableNotFoundError
from local_shell_mcp.settings import get_settings
from local_shell_mcp.shell_environment import subprocess_env
from local_shell_mcp.shell_ops import quote_shell_executable, run_shell

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Native Windows CMD")


@pytest.fixture
def cmd_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    shell = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    # A real native executable in a spaced, Unicode path, even if Python and
    # pytest's temporary directory reside on different drives.
    binary_dir = workspace / "工具 & (test)"
    binary_dir.mkdir()
    executable = binary_dir / "findstr.exe"
    shutil.copy2(shell.with_name("findstr.exe"), executable)
    (workspace / "input file.txt").write_text("lsm-marker\n", encoding="ascii")
    monkeypatch.delenv("LOCAL_SHELL_MCP_CONFIG", raising=False)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "file")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(shell))
    get_settings.cache_clear()
    try:
        yield workspace, shell, executable
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("shell_mode", ["absolute", "cmd.exe", "cmd", "spaced", "relative", "relative-exe"])
@pytest.mark.parametrize("compound", [False, True])
async def test_cmd_run_shell_quoted_executable(cmd_workspace, monkeypatch, shell_mode, compound):
    workspace, shell, executable = cmd_workspace
    if shell_mode in {"spaced", "relative", "relative-exe"}:
        parent = workspace.parent / "controller cwd"
        parent.mkdir()
        configured = parent / "shell 工具 & spaces" / "cmd.exe"
        configured.parent.mkdir()
        shutil.copy2(shell, configured)
        if shell_mode.startswith("relative"):
            monkeypatch.chdir(parent)
            configured = configured.relative_to(parent)
            if shell_mode == "relative":
                configured = configured.with_suffix("")
        shell_mode = str(configured)
    monkeypatch.setenv(
        "LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(shell) if shell_mode == "absolute" else shell_mode
    )
    get_settings.cache_clear()
    command = f'{quote_shell_executable(str(executable))} "lsm-marker" "input file.txt"'
    if compound:
        command = f"echo before & {command} & echo after"
    result = await run_shell(command, timeout_s=10)
    assert result.exit_code == 0, result.stderr
    assert not result.stderr.strip(), result.stderr
    assert [line.strip() for line in result.stdout.splitlines()] == (
        ["before", "lsm-marker", "after"] if compound else ["lsm-marker"]
    )
    failed = await run_shell("exit /b 7", timeout_s=10)
    assert failed.exit_code == 7


@pytest.mark.parametrize("command", [
    "echo plain",
    'echo "two words"',
    'echo one | findstr one',
    'echo literal ^& value',
    'echo "a & b"',
    'echo alpha > "output file.txt" & type "output file.txt"',
    'echo %LSM_CMD_TEST%',
    '(echo grouped & echo second)',
    'exit /b 7',
    'echo one && echo two',
    'echo "a" "b"',
    '"echo quoted"',
    'echo trailing ^',
    'echo first\necho second',
])
async def test_cmd_matches_native_command_tail(cmd_workspace, monkeypatch, command):
    workspace, shell, _ = cmd_workspace
    monkeypatch.setenv("LSM_CMD_TEST", "value")
    reference = subprocess.run(
        f'"{shell}" /S /C "{command}"',
        executable=str(shell), cwd=workspace, env=subprocess_env(),
        capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    result = await run_shell(command, timeout_s=10)
    assert (result.exit_code, result.stdout, result.stderr) == (
        reference.returncode,
        reference.stdout.decode(errors="replace"),
        reference.stderr.decode(errors="replace"),
    )
    assert not result.timed_out


async def test_cmd_preserves_s_switch_semantics(cmd_workspace):
    workspace, shell, _ = cmd_workspace
    executable = workspace / "native probe.exe"
    shutil.copy2(shell.with_name("whoami.exe"), executable)
    # An unquoted path with spaces is not valid under the existing /S contract.
    # CPython's shell=True instead adds /C and silently repairs this input.
    command = str(executable)
    reference = subprocess.run(
        f'"{shell}" /S /C "{command}"',
        executable=str(shell), cwd=workspace, env=subprocess_env(),
        capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert reference.returncode != 0
    result = await run_shell(command, timeout_s=10)
    assert (result.exit_code, result.stdout, result.stderr) == (
        reference.returncode,
        reference.stdout.decode(errors="replace"),
        reference.stderr.decode(errors="replace"),
    )


@pytest.mark.parametrize("compound", [False, True])
async def test_cmd_preserves_child_arguments(cmd_workspace, compound):
    workspace, shell, _ = cmd_workspace
    script = workspace / "argument probe.py"
    script.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "Path('executed').touch()\n"
        "print(json.dumps({'argv': sys.argv[1:], 'cwd': str(Path.cwd())}))\n"
        "print('probe-stderr', file=sys.stderr)\n",
        encoding="ascii",
    )
    # An unmatched literal quote changes CMD's metacharacter parsing. Pair
    # literal quotes in the compound case so the trailing echo stays a command.
    literal = 'a"b"c' if compound else 'a"b'
    expected = ["hello world", "a&b", "", "中 文", literal]
    tail = '"hello world" "a&b" "" "中 文" ' + subprocess.list2cmdline([literal])
    command = f'"{sys.executable}" "{script}" {tail}'
    if compound:
        command = f"echo before & {command} & echo after"
    reference = subprocess.run(
        f'"{shell}" /S /C "{command}"',
        executable=str(shell), cwd=workspace, env=subprocess_env(),
        capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert reference.returncode == 0
    assert (workspace / "executed").is_file()
    (workspace / "executed").unlink()
    result = await run_shell(command, timeout_s=10)
    assert (workspace / "executed").is_file()
    assert (result.exit_code, result.stdout, result.stderr) == (
        reference.returncode,
        reference.stdout.decode(errors="replace"),
        reference.stderr.decode(errors="replace"),
    )
    lines = result.stdout.splitlines()
    if compound:
        assert lines[0].strip() == "before"
        assert lines[-1].strip() == "after"
        lines = lines[1:-1]
    assert len(lines) == 1
    data = json.loads(lines[0])
    assert data["argv"] == expected
    assert Path(data["cwd"]) == workspace
    assert result.stderr.strip() == "probe-stderr"


def test_system_cmd_resolution_ignores_redirected_environment(cmd_workspace, monkeypatch):
    workspace, shell, _ = cmd_workspace
    fake = workspace / "fake-system"
    (fake / "System32").mkdir(parents=True)
    (fake / "System32" / "cmd.exe").write_bytes(b"not an executable")
    monkeypatch.setenv("SYSTEMROOT", str(fake))
    monkeypatch.setenv("WINDIR", str(fake))
    monkeypatch.setenv("COMSPEC", str(fake / "System32" / "cmd.exe"))
    for name in ("cmd", "CMD.EXE"):
        assert Path(shell_ops._windows_cmd_executable(name)) == shell


@pytest.mark.parametrize("name", ["cmd", "cmd.exe"])
async def test_bare_cmd_does_not_search_current_directory(cmd_workspace, monkeypatch, name):
    workspace, _, _ = cmd_workspace
    # An invalid placeholder suffices to detect accidental executable lookup.
    (workspace / "cmd.exe").write_bytes(b"not a Windows executable")
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("PATH", str(workspace) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", name)
    get_settings.cache_clear()
    result = await run_shell("echo system-cmd", timeout_s=10)
    assert result.exit_code == 0
    assert result.stdout.strip() == "system-cmd"


@pytest.mark.parametrize("absolute", [False, True])
@pytest.mark.parametrize("files", ["exe-only", "both", "extless-only", "neither"])
async def test_cmd_extensionless_path_keeps_native_lookup(cmd_workspace, monkeypatch, absolute, files):
    workspace, shell, _ = cmd_workspace
    parent = workspace.parent / "controller cwd"
    parent.mkdir()
    binary_dir = parent / "shell directory"
    binary_dir.mkdir()
    configured = binary_dir / "cmd"
    if files in {"exe-only", "both"}:
        shutil.copy2(shell, configured.with_suffix(".exe"))
    if files == "both":
        # Distinguish selection of an existing extensionless executable from
        # automatic .exe lookup; both files are trusted Windows binaries.
        shutil.copy2(shell.with_name("findstr.exe"), configured)
    elif files == "extless-only":
        shutil.copy2(shell, configured)
    monkeypatch.chdir(parent)
    if not absolute:
        configured = configured.relative_to(parent)
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(configured))
    get_settings.cache_clear()
    command = "echo native-lookup"
    try:
        reference = subprocess.run(
            [str(configured), "/S", "/C", command],
            cwd=workspace, env=subprocess_env(), capture_output=True,
            timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except FileNotFoundError:
        with pytest.raises(ShellExecutableNotFoundError):
            await run_shell(command, timeout_s=10)
        return
    result = await run_shell(command, timeout_s=10)
    assert (result.exit_code, result.stdout, result.stderr) == (
        reference.returncode,
        reference.stdout.decode(errors="replace"),
        reference.stderr.decode(errors="replace"),
    )


async def test_explicit_missing_cmd_path_is_not_replaced(cmd_workspace, monkeypatch):
    workspace, _, _ = cmd_workspace
    missing = workspace / "missing" / "cmd.exe"
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(missing))
    get_settings.cache_clear()
    with pytest.raises(ShellExecutableNotFoundError):
        await run_shell("echo never", timeout_s=10)


async def test_cmd_keeps_policy_and_environment_filter(cmd_workspace, monkeypatch):
    monkeypatch.setenv("LSM_CMD_BLOCKED", "private-test-marker")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_ENV_BLOCKLIST", "LSM_CMD_BLOCKED")
    monkeypatch.setenv("LOCAL_SHELL_MCP_COMMAND_DENYLIST", "denied-test-fragment")
    get_settings.cache_clear()
    with pytest.raises(PermissionError, match="denylisted"):
        await run_shell("echo denied-test-fragment")
    result = await run_shell("if defined LSM_CMD_BLOCKED (echo leaked) else (echo filtered)")
    assert result.exit_code == 0
    assert result.stdout.strip() == "filtered"


async def test_cmd_bounds_output(cmd_workspace):
    command = f'{quote_shell_executable(sys.executable)} -c "import sys; print(\'x\'*10000); print(\'y\'*10000,file=sys.stderr)"'
    result = await run_shell(command, max_output_bytes=1000)
    assert result.exit_code == 0
    assert result.truncated
    assert len(result.stdout.encode()) + len(result.stderr.encode()) == 1000
    assert result.stdout and result.stderr


@pytest.mark.parametrize("phase", ["timeout", "running", "spawn"])
async def test_cmd_stops_owned_process_tree(cmd_workspace, monkeypatch, phase):
    workspace, _, _ = cmd_workspace
    # Both scripts have finite lifetimes and only touch temporary marker
    # files, even if process-tree termination fails.
    child = workspace / "grandchild.py"
    child.write_text(
        "from pathlib import Path\nimport time\n"
        "Path('started').touch()\ntime.sleep(7)\nPath('survived').touch()\n",
        encoding="ascii",
    )
    parent = workspace / "parent script.py"
    parent.write_text(
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        "subprocess.Popen([sys.executable, 'grandchild.py'])\n"
        "time.sleep(7)\nPath('parent-survived').touch()\n",
        encoding="ascii",
    )
    command = f'"{sys.executable}" "{parent}"'
    release = asyncio.Event()
    gated = asyncio.Event()
    if phase == "spawn":
        loop = asyncio.get_running_loop()
        original_connect = loop.connect_read_pipe

        async def gated_connect(protocol_factory, pipe):
            # The OS process exists, but the native transport has not finished
            # establishing its stdout/stderr pipes or returned to run_shell.
            gated.set()
            await release.wait()
            return await original_connect(protocol_factory, pipe)

        monkeypatch.setattr(loop, "connect_read_pipe", gated_connect)

    task = asyncio.create_task(run_shell(command, timeout_s=5 if phase == "timeout" else 15))
    try:
        for _ in range(240):
            if (workspace / "started").exists() or task.done():
                break
            await asyncio.sleep(0.02)
        assert (workspace / "started").exists()
        if phase == "spawn":
            assert gated.is_set()
        if phase == "timeout":
            result = await task
            assert result.timed_out and not result.ok
            assert "termination failed" not in result.stderr
        else:
            task.cancel()
            # Ensure cancellation is delivered while the handle is gated.
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.sleep(7.2)
        assert not (workspace / "survived").exists()
        assert not (workspace / "parent-survived").exists()
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
