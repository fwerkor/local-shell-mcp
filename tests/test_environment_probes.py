"""Exercise environment diagnostics through real local and worker shells."""

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from local_shell_mcp import remote, tools
from local_shell_mcp.models import CommandResult
from local_shell_mcp.remote import execute_worker_tool
from local_shell_mcp.settings import get_settings
from local_shell_mcp.shell_ops import ENVIRONMENT_PROBE_TIMEOUT_S, environment_probe_command
from local_shell_mcp.tools import build_mcp


def _shell_path(shell: str, git: str) -> str:
    if shell in {"powershell", "cmd"} and os.name != "nt":
        pytest.skip("Windows shell")
    if shell == "bash" and os.name == "nt":
        # Prefer Git for Windows rather than the Windows Subsystem for Linux shim.
        for parent in Path(git).parents:
            candidate = parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
        pytest.skip("Git Bash is not installed")
    executable = shell + ".exe" if os.name == "nt" else shell
    path = shutil.which(executable)
    if path is None:
        pytest.skip(f"{executable} is not installed")
    return path


@pytest.mark.parametrize("entrypoint", ["controller", "worker"])
@pytest.mark.parametrize("shell", ["powershell", "cmd", "bash", "pwsh"])
@pytest.mark.parametrize("with_spaces", [False, True], ids=["installed-paths", "spaced-paths"])
async def test_environment_probe_outputs(tmp_path, monkeypatch, shell, entrypoint, with_spaces):
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is not installed")
    shell_path = _shell_path(shell, git)
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    monkeypatch.delenv("LOCAL_SHELL_MCP_CONFIG", raising=False)
    if os.name == "nt" and not os.environ.get("PATHEXT"):
        # Some test launchers omit the standard Windows executable extensions.
        # Restore them to isolate probe syntax from the parent environment.
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "file")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", shell_path)
    python = sys.executable
    if with_spaces:
        # Use real executable paths via a directory with spaces, without copying binaries.
        try:
            python = str(workspace / os.path.relpath(python, workspace))
            git = str(workspace / os.path.relpath(git, workspace))
        except ValueError:
            pytest.skip("Executable is on another Windows drive")
    monkeypatch.setenv("LOCAL_SHELL_MCP_PYTHON_BIN", python)
    monkeypatch.setenv("LOCAL_SHELL_MCP_GIT_BIN", git)
    get_settings.cache_clear()
    try:
        if entrypoint == "controller":
            _, result = await build_mcp().call_tool("environment_get", {"verbose": True})
            assert result["ok"], result
            data = result["data"]
        else:
            data = await execute_worker_tool("environment_info", {})
        probe = data["probe"]
        assert probe["exit_code"] == 0, (probe["stdout"], probe["stderr"])
        assert not probe["stderr"].strip(), probe["stderr"]
        assert not probe["timed_out"], probe
        raw_lines = [line for line in probe["stdout"].splitlines() if line.strip()]
        assert len(raw_lines) == 8, raw_lines
        assert raw_lines[1:6:2] == ["---"] * 3, probe
        lines = [line.strip() for line in raw_lines]
        os_info, identity, cwd, python_version, git_version = (*lines[:6:2], *lines[6:])
        if shell == "cmd":
            # Git for Windows may supply whoami on PATH (username only),
            # whereas native Windows whoami returns domain\\username.
            expected_identity = subprocess.check_output(
                f'"{shell_path}" /S /C "whoami"', executable=shell_path,
                cwd=workspace, timeout=ENVIRONMENT_PROBE_TIMEOUT_S,
            ).decode(errors="replace").strip()
            assert "windows" in os_info.lower(), probe
            assert identity.casefold() == expected_identity.casefold(), probe
        elif shell in {"powershell", "pwsh"}:
            expected_identity = subprocess.check_output(
                [shell_path, "-NoProfile", "-NonInteractive", "-Command", "[Environment]::UserName"],
                cwd=workspace, timeout=ENVIRONMENT_PROBE_TIMEOUT_S,
            ).decode(errors="replace").strip()
            assert os_info and identity == expected_identity, probe
            if os.name == "nt":
                assert "windows" in os_info.lower(), probe
        else:
            assert "uid=" in identity and os_info, probe
        expected_cwd = str(workspace.resolve()).replace("\\", "/")
        if os.name == "nt" and shell == "bash":
            expected_cwd = subprocess.check_output(
                [shell_path, "-lc", "pwd"], cwd=workspace, text=True, timeout=ENVIRONMENT_PROBE_TIMEOUT_S,
            ).strip()
        if os.name == "nt":
            assert cwd.replace("\\", "/").casefold() == expected_cwd.casefold(), probe
        else:
            assert cwd == expected_cwd, probe
        assert python_version == f"Python {platform.python_version()}", probe
        assert git_version.startswith("git version "), probe
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("entrypoint", ["controller", "worker"])
@pytest.mark.parametrize("shell", ["powershell", "cmd", "bash", "pwsh"])
@pytest.mark.parametrize("failure", ["python", "git", "both", "nonzero-python"])
async def test_environment_probe_retains_partial_output_and_reports_failure(
    tmp_path, monkeypatch, shell, entrypoint, failure
):
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is not installed")
    shell_path = _shell_path(shell, git)
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    monkeypatch.delenv("LOCAL_SHELL_MCP_CONFIG", raising=False)
    if os.name == "nt" and not os.environ.get("PATHEXT"):
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "file")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", shell_path)
    python = sys.executable
    missing = str(workspace / "missing executable.exe")
    if failure in {"python", "both"}:
        python = missing
    elif failure == "nonzero-python":
        python = (str(Path(os.environ["SYSTEMROOT"]) / "System32" / "where.exe")
                  if os.name == "nt" else shutil.which("false"))
        if not python:
            pytest.skip("No native failing executable")
    if failure in {"git", "both"}:
        git = missing
    monkeypatch.setenv("LOCAL_SHELL_MCP_PYTHON_BIN", python)
    monkeypatch.setenv("LOCAL_SHELL_MCP_GIT_BIN", git)
    get_settings.cache_clear()
    try:
        if entrypoint == "controller":
            _, result = await build_mcp().call_tool("environment_get", {"verbose": True})
            assert result["ok"], result
            data = result["data"]
        else:
            data = await execute_worker_tool("environment_info", {})
        probe = data["probe"]
        assert not probe["ok"], probe
        assert probe["exit_code"] == 1, probe
        assert not probe["timed_out"], probe
        lines = [line.strip() for line in probe["stdout"].splitlines() if line.strip()]
        assert lines[1:6:2] == ["---"] * 3, probe
        assert all(lines[i] for i in (0, 2, 4)), probe
        if failure in {"python", "nonzero-python"}:
            assert any(line.startswith("git version ") for line in lines), probe
        if failure == "git":
            assert f"Python {platform.python_version()}" in lines, probe
        if failure != "nonzero-python":
            assert probe["stderr"].strip(), probe
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("entrypoint", ["controller", "worker"])
async def test_environment_probe_uses_bounded_cold_start_budget(
    isolated_controller_settings, monkeypatch, entrypoint
):
    probe = CommandResult(
        ok=True, exit_code=0, duration_ms=11000, cwd=".", command="probe", stdout="ready"
    )
    run = AsyncMock(return_value=probe)
    if entrypoint == "controller":
        monkeypatch.setattr(tools, "run_shell", run)
        _, result = await build_mcp().call_tool("environment_get", {"verbose": True})
        assert result["ok"], result
        data = result["data"]
    else:
        monkeypatch.setattr(remote, "run_shell", run)
        data = await execute_worker_tool("environment_info", {})
    assert data["probe"]["ok"]
    run.assert_awaited_once()
    assert run.await_args.kwargs["timeout_s"] == ENVIRONMENT_PROBE_TIMEOUT_S == 30


@pytest.mark.parametrize("failed", [False, True])
def test_environment_probe_does_not_run_bash_logout_hook(tmp_path, monkeypatch, failed):
    git = shutil.which("git")
    if git is None:
        pytest.skip("Git is not installed")
    bash = _shell_path("bash", git)
    home = tmp_path / "home"
    home.mkdir()
    marker = "LSM_TEST_LOGOUT_HOOK"
    (home / ".bash_logout").write_text(f"echo {marker}\n", encoding="utf-8")
    env = os.environ.copy()
    env.update(HOME=home.as_posix(), SHLVL="0")
    env.pop("BASH_ENV", None)
    args = [bash, "--noprofile", "--login", "-c"]
    explicit = subprocess.run([*args, "exit 0"], env=env, cwd=tmp_path,
                              capture_output=True, text=True, timeout=10, check=True)
    if marker not in explicit.stdout:
        pytest.skip("This Bash build does not execute the noninteractive login logout hook")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", bash)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_PYTHON_BIN", str(tmp_path / "missing-python") if failed else sys.executable)
    monkeypatch.setenv("LOCAL_SHELL_MCP_GIT_BIN", git)
    get_settings.cache_clear()
    try:
        command = environment_probe_command()
        result = subprocess.run([*args, command], env=env, cwd=tmp_path,
                                capture_output=True, text=True, timeout=ENVIRONMENT_PROBE_TIMEOUT_S, check=False)
        assert result.returncode == int(failed), result.stderr
        assert marker not in result.stdout
        assert "git version " in result.stdout
        if not failed:
            assert "Python " in result.stdout
    finally:
        get_settings.cache_clear()
