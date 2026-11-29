"""Stopping a live native Windows shell must stop its owned descendants."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from local_shell_mcp import shell_ops
from local_shell_mcp.settings import get_settings


@pytest.mark.parametrize("error", ["", "Windows process tree termination failed"])
async def test_native_stop_delegates_to_owned_tree_cleanup(monkeypatch, error):
    # The synthetic process must never reach the real Windows PID helper.
    proc = SimpleNamespace(returncode=None)
    monkeypatch.setattr(shell_ops, "sys", SimpleNamespace(platform="win32"))
    terminate = AsyncMock(return_value=error)
    monkeypatch.setattr(shell_ops, "_terminate_windows_process_tree", terminate)
    # Old behavior should fail safely without invoking real process operations.
    proc.terminate = lambda: setattr(proc, "returncode", 0)
    monkeypatch.setattr(shell_ops, "_wait_for_process_exit", AsyncMock(return_value=True))
    assert await shell_ops._native_stop_process(proc) == error
    terminate.assert_awaited_once_with(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows process tree")
async def test_native_shell_stop_prevents_descendant_side_effects(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    monkeypatch.delenv("LOCAL_SHELL_MCP_CONFIG", raising=False)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "file")
    monkeypatch.setenv("LOCAL_SHELL_MCP_SHELL_EXECUTABLE",
                       str(Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"))
    monkeypatch.setattr(shell_ops.conpty_ops, "is_available", lambda: False)
    get_settings.cache_clear()
    # Only test-owned finite processes; no global process discovery or cleanup.
    child = workspace / "child script.py"
    child.write_text(
        "import os,time\nfrom pathlib import Path\n"
        "Path('child-pid.tmp').write_text(str(os.getpid()))\n"
        "Path('child-pid.tmp').replace('child-ready')\n"
        "for _ in range(600):\n"
        "    if Path('release').exists():\n"
        "        Path('child-survived').touch(); break\n"
        "    time.sleep(.05)\n"
        "else:\n    Path('child-timeout').touch()\n",
        encoding="ascii",
    )
    parent = workspace / "parent script.py"
    parent.write_text(
        "import os,subprocess,sys,time\nfrom pathlib import Path\n"
        "p=subprocess.Popen([sys.executable,'child script.py'],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "Path('parent-pid.tmp').write_text(str(os.getpid()))\n"
        "Path('parent-pid.tmp').replace('parent-ready')\n"
        "for _ in range(600):\n"
        "    if Path('release').exists():\n"
        "        Path('parent-survived').touch(); break\n"
        "    time.sleep(.05)\n"
        "else:\n    Path('parent-timeout').touch()\n"
        "p.wait(timeout=35)\n",
        encoding="ascii",
    )
    # Open wait-only handles to the two PIDs published by our own scripts.
    # Keep the handles across termination; this does not signal any PID.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handles = []
    session_id = None
    try:
        session = await shell_ops.start_shell(name="native-tree-regression")
        session_id = session["session_id"]
        assert session["backend"] == "native"
        await shell_ops.send_shell(session_id, f'"{sys.executable}" "{parent.name}" >nul 2>&1')
        for _ in range(200):
            if all((workspace / name).exists() for name in ("parent-ready", "child-ready")):
                break
            await asyncio.sleep(.05)
        assert (workspace / "parent-ready").exists()
        assert (workspace / "child-ready").exists()
        for name in ("parent-ready", "child-ready"):
            pid = int((workspace / name).read_text())
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            assert handle, ctypes.get_last_error()
            handles.append(handle)
            assert kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        result = await shell_ops.kill_shell(session_id)
        assert result["killed"], result["stderr"]
        assert session_id not in shell_ops._NATIVE_SHELL_SESSIONS
        for handle in handles:
            assert await asyncio.to_thread(kernel.WaitForSingleObject, handle, 5000) == 0
        (workspace / "release").touch()
        assert not (workspace / "parent-survived").exists()
        assert not (workspace / "child-survived").exists()
        assert not (workspace / "parent-timeout").exists()
        assert not (workspace / "child-timeout").exists()
    finally:
        try:
            # Surviving test children exit voluntarily on release, even on baseline.
            (workspace / "release").touch()
            if session_id in shell_ops._NATIVE_SHELL_SESSIONS:
                await shell_ops.kill_shell(session_id)
            for handle in handles:
                await asyncio.to_thread(kernel.WaitForSingleObject, handle, 5000)
        finally:
            for handle in handles:
                kernel.CloseHandle(handle)
            get_settings.cache_clear()
