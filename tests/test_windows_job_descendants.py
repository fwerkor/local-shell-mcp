"""Real Windows Python and non-interactive job regression cases."""
import asyncio
import os
import sys
from pathlib import Path

import pytest

from local_shell_mcp import conpty_ops, jobs
from local_shell_mcp.settings import get_settings
from local_shell_mcp.shell_ops import quote_shell_argument, quote_shell_executable

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows only")


@pytest.fixture
def powershell_workspace(tmp_path, monkeypatch):
    ps = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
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


@pytest.mark.skipif(not conpty_ops.is_available(), reason="ConPTY required to reproduce the prior backend")
async def test_job_stop_prevents_grandchild_write(powershell_workspace):
    workspace = powershell_workspace
    ready = workspace / "ready.txt"
    late = workspace / "late.txt"
    child = workspace / "child with spaces.py"
    child.write_text(
        "from pathlib import Path\nimport time\n"
        "Path('ready.txt').write_text('started')\n"
        "time.sleep(5)\nPath('late.txt').write_text('late')\n",
        encoding="utf-8",
    )
    parent = workspace / "parent with spaces.py"
    parent.write_text(
        "import subprocess,sys\n"
        f"p=subprocess.Popen([sys.executable,{str(child)!r}]); p.wait()\n",
        encoding="utf-8",
    )
    command = (
        f"{quote_shell_executable(sys.executable)} {quote_shell_argument(str(parent))}; "
        "exit $LASTEXITCODE"
    )
    job = await jobs.start_job(command, name="native-descendants", cwd=".")
    jid = job["job_id"]
    try:
        deadline = asyncio.get_running_loop().time() + 20
        while not ready.exists() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        assert ready.exists(), await jobs.get_job(jid)
        stopped = await jobs.stop_job(jid)
        assert stopped["job"]["status"] == "stopped", stopped
        assert stopped["killed"], stopped
        await asyncio.sleep(5.5)
        assert not late.exists(), "A descendant wrote after job_stop reported success"
    finally:
        info = (await jobs.get_job(jid))["job"]
        if info["status"] not in {"succeeded", "failed", "stopped", "lost", "exited"}:
            await jobs.stop_job(jid)
