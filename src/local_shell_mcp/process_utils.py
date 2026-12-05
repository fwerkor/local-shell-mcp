from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import Any


def terminal_output_tail(data: bytes, lines: int) -> str:
    """Keep the last LF-delimited lines without changing terminal control bytes."""
    if lines > 0:
        # A final LF terminates the last line; it does not create another one.
        start = len(data) - int(data.endswith(b"\n"))
        for _ in range(lines):
            start = data.rfind(b"\n", 0, start)
            if start < 0:
                break
        data = data[start + 1 :]
    return data.decode(errors="replace")


def managed_process_creationflags() -> int:
    """Return Windows flags for LSM-managed subprocesses that never need a desktop console."""
    if sys.platform != "win32":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def managed_process_kwargs() -> dict[str, Any]:
    """Keyword arguments for subprocess APIs, preserving non-Windows call signatures."""
    flags = managed_process_creationflags()
    if not flags:
        return {}
    kwargs: dict[str, Any] = {"creationflags": flags}
    startupinfo_type = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_type is not None:
        startupinfo = startupinfo_type()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = startupinfo
    return kwargs


def windows_cmd_command_tail(command: str) -> str:
    """CMD /S /C parses its raw command tail, not a C-runtime argv token."""
    return f' /S /C "{command}"'


def windows_cmd_command_line(shell: str, command: str) -> str:
    """Serialize only the executable; preserve the CMD command tail."""
    return subprocess.list2cmdline([shell]) + windows_cmd_command_tail(command)


async def create_raw_windows_subprocess(
    command_line: str, *, stdout: int, stderr: int, stdin: int | None = None, **kwargs: Any
) -> asyncio.subprocess.Process:
    """Launch an already-serialized Windows command line without shell=True.

    asyncio's public exec API always builds an argv tuple (which Popen then
    serializes using C-runtime rules). Its shell API adds its own CMD /C
    wrapper. Reuse the same Proactor transport and stream protocol directly
    so Windows Popen receives the raw string with shell=False instead.
    """
    loop = asyncio.get_running_loop()
    protocol = asyncio.subprocess.SubprocessStreamProtocol(limit=2**16, loop=loop)
    transport = await loop._make_subprocess_transport(
        protocol, command_line, False, stdin, stdout, stderr, 0, **kwargs
    )
    return asyncio.subprocess.Process(transport, protocol, loop)
