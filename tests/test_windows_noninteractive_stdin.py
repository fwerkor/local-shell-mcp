"""A one-shot subprocess must not consume its Controller's input stream."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows only")


@pytest.mark.parametrize("backend", ["exec", "cmd", "powershell"])
def test_one_shot_child_cannot_read_parent_input(tmp_path, monkeypatch, backend):
    from local_shell_mcp import shell_ops

    source = str(Path(shell_ops.__file__).resolve().parents[1])
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("LOCAL_SHELL_MCP_CONFIG", raising=False)
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    shell = (
        Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if backend == "powershell"
        else Path(os.environ["SYSTEMROOT"]) / "System32/cmd.exe"
    )
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE", str(shell))
    child = tmp_path / "reader.py"
    child.write_text("import sys\nprint(repr(sys.stdin.buffer.readline()), flush=True)\n", encoding="utf-8")
    driver = """
import asyncio, json, sys
sys.path.insert(0, sys.argv[1])
from local_shell_mcp import shell_ops as ops
async def main():
    child = sys.argv[2]
    if sys.argv[3] == "exec":
        result = await ops._run_exec([sys.executable, child], timeout_s=5)
    else:
        command = ops.quote_shell_executable(sys.executable) + " " + ops.quote_shell_argument(child)
        result = await ops.run_shell(command, timeout_s=5)
    print(json.dumps({"stdout": result.stdout.strip(), "timed_out": result.timed_out,
                      "exit_code": result.exit_code, "remaining": sys.stdin.readline().strip()}))
asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", driver, source, str(child), backend],
        input="mcp-frame-sentinel\n", capture_output=True, text=True, timeout=18, check=True,
        cwd=tmp_path,
    )
    row = json.loads(result.stdout.strip().splitlines()[-1])
    assert row == {"stdout": "b''", "timed_out": False, "exit_code": 0,
                   "remaining": "mcp-frame-sentinel"}, row
