"""Real Windows Python and non-interactive job regression cases."""
import os
import shutil
import sys
from pathlib import Path

import pytest

from local_shell_mcp import remote, tools
from local_shell_mcp.settings import get_settings

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows only")


@pytest.fixture(params=["powershell", "pwsh"])
def powershell_workspace(tmp_path, monkeypatch, request):
    if request.param == "powershell":
        ps = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    else:
        executable = shutil.which("pwsh")
        if executable is None:
            pytest.skip("PowerShell 7 unavailable")
        ps = Path(executable)
    if not ps.is_file():
        pytest.skip("Windows PowerShell unavailable")
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    monkeypatch.delenv("LOCAL_SHELL_MCP_CONFIG", raising=False)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "file")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(ps))
    monkeypatch.setenv("LOCAL_SHELL_MCP_PYTHON_BIN", sys.executable)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    get_settings.cache_clear()
    try:
        yield workspace
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("entrypoint", ["controller", "worker"])
@pytest.mark.parametrize("exit_code", [0, 1, 7, 17, 127])
async def test_python_retains_exit_code(powershell_workspace, entrypoint, exit_code):
    code = f"import sys; print('out'); print('err', file=sys.stderr); sys.exit({exit_code})"
    if entrypoint == "controller":
        result = await tools._run_python(code, timeout_s=20)
    else:
        result = await remote._run_python(code, timeout_s=20)
    assert not result.get("timed_out"), result
    assert result["exit_code"] == exit_code, result
    assert result["stdout"].strip() == "out", result
    assert result["stderr"].strip() == "err", result


@pytest.mark.parametrize("entrypoint", ["controller", "worker"])
async def test_persistent_python_retains_exit_code(powershell_workspace, entrypoint):
    code = "import sys; print('out', flush=True); sys.exit(17)"
    if entrypoint == "controller":
        result = await tools._run_python(code, timeout_s=20, persist_on_timeout=True)
    else:
        result = await remote._run_python(code, timeout_s=20, persist_on_timeout=True)
    assert not result.get("timed_out"), result
    assert result["exit_code"] == 17, result
    assert "out" in result["stdout"], result


@pytest.mark.parametrize("entrypoint", ["controller", "worker"])
@pytest.mark.parametrize("persistent", [False, True])
async def test_python_missing_executable_is_not_success(powershell_workspace, monkeypatch, entrypoint, persistent):
    monkeypatch.setenv("LOCAL_SHELL_MCP_PYTHON_BIN", str(powershell_workspace / "missing.exe"))
    get_settings.cache_clear()
    run = tools._run_python if entrypoint == "controller" else remote._run_python
    result = await run("print('should not run')", timeout_s=20, persist_on_timeout=persistent)
    assert not result.get("timed_out"), result
    assert result["exit_code"] != 0, result
    assert "should not run" not in result["stdout"], result
