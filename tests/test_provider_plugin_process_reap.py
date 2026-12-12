from __future__ import annotations

import asyncio
import os
import signal
import sys

import pytest

from local_shell_mcp.webui.provider_plugins.runtime import Process


@pytest.mark.asyncio
async def test_provider_plugin_process_close_reaps_child_process_group():
    if os.name != "posix":
        pytest.skip("POSIX process groups only")

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        (
            "import subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print(p.pid, flush=True); "
            "time.sleep(60)"
        ),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    child_pid = int((await asyncio.wait_for(proc.stdout.readline(), 5.0)).decode().strip())
    host = Process(proc, timeout=5)
    host.busy = True
    await host.close()

    # Wait briefly for kernel to reap child process in the killed process group
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)

    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, signal.SIGKILL)
