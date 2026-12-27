from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from . import conpty_ops
from .audit import audit
from .errors import process_start_not_found_error
from .fs_ops import relative_display, resolve_path
from .models import CommandResult
from .process_utils import (
    create_raw_windows_subprocess,
    managed_process_kwargs,
    terminal_output_tail,
    windows_cmd_command_line,
)
from .settings import get_settings
from .shell_environment import (
    persistent_pipe_shell_args,
    persistent_shell_args,
    powershell_single_quoted,
    shell_command_args,
    subprocess_env,
)
from .shell_environment import (
    shell_program_name as _shell_program_name,
)
from .state_store import get_state_store, state_lock
from .tmux_helper import resolve_tmux, tmux_socket_name
from .worker_compat import to_thread

# A cold PowerShell startup and its diagnostic commands can take over 10s
# on slower hosts. Keep this bounded independently of ordinary shell calls.
ENVIRONMENT_PROBE_TIMEOUT_S = 30
GRACEFUL_TERMINATION_TIMEOUT_S = 5
KILL_TERMINATION_TIMEOUT_S = 2
READER_DRAIN_TIMEOUT_S = 2
_COMMAND_SEMAPHORE: asyncio.Semaphore | None = None
_COMMAND_SEMAPHORE_SIZE: int | None = None
_NATIVE_SHELL_SESSIONS = {}
_SHELL_START_LOCKS_GUARD = threading.Lock()
_SHELL_START_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
NATIVE_SHELL_BUFFER_BYTES = 1_000_000
PERSISTENT_SHELL_MIN_COLUMNS = 20
PERSISTENT_SHELL_MAX_COLUMNS = 1_600
PERSISTENT_SHELL_MIN_ROWS = 3
PERSISTENT_SHELL_MAX_ROWS = 500
SHELL_IDEMPOTENCY_TTL_S = 7 * 24 * 60 * 60
_SHELL_IDEMPOTENCY_GUARD = threading.Lock()
_SHELL_IDEMPOTENCY_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()


@dataclass
class TailBuffer:
    keep_bytes: int
    data: bytearray
    total_bytes: int = 0

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_bytes += len(chunk)
        self.data.extend(chunk)
        overflow = len(self.data) - self.keep_bytes
        if overflow > 0:
            del self.data[:overflow]

    @property
    def truncated(self) -> bool:
        return self.total_bytes > len(self.data)


@dataclass
class NativeShellSession:
    session_id: str
    process: object
    cwd: Path
    command: str
    created: int
    output: TailBuffer
    readers: list
    lock: object
    input_buffer: bytearray = field(default_factory=bytearray)
    retirement: asyncio.Task | None = None


def check_command_policy(command: str) -> None:
    settings = get_settings()
    normalized = command.casefold()
    for denied in settings.command_denylist:
        if denied and denied.casefold() in normalized:
            raise PermissionError(f"Command contains denylisted fragment: {denied!r}")


def clamp_timeout(timeout_s: int | None) -> int:
    settings = get_settings()
    timeout = timeout_s or settings.default_timeout_s
    return max(1, min(timeout, settings.max_timeout_s))


def _shared_tail_bytes(stdout: bytes, stderr: bytes, limit: int) -> tuple[bytes, bytes, bool]:
    total = len(stdout) + len(stderr)
    if total <= limit:
        return stdout, stderr, False

    stdout_keep = min(len(stdout), limit // 2)
    stderr_keep = min(len(stderr), limit // 2)
    remaining = limit - stdout_keep - stderr_keep
    if remaining > 0:
        stdout_extra = min(remaining, len(stdout) - stdout_keep)
        stdout_keep += stdout_extra
        remaining -= stdout_extra
    if remaining > 0:
        stderr_keep += min(remaining, len(stderr) - stderr_keep)

    return (
        stdout[-stdout_keep:] if stdout_keep else b"",
        stderr[-stderr_keep:] if stderr_keep else b"",
        True,
    )


def clamp_output(
    stdout: str, stderr: str, max_output_bytes: int | None = None
) -> tuple[str, str, bool]:
    limit = _effective_output_limit(max_output_bytes)
    stdout_bytes, stderr_bytes, truncated = _shared_tail_bytes(
        stdout.encode(), stderr.encode(), limit
    )
    return (
        stdout_bytes.decode(errors="replace"),
        stderr_bytes.decode(errors="replace"),
        truncated,
    )


def _effective_output_limit(max_output_bytes: int | None = None) -> int:
    settings = get_settings()
    configured = max(1, settings.max_output_bytes)
    if max_output_bytes is None:
        return configured
    return max(1, min(max_output_bytes, configured))


def _command_semaphore() -> asyncio.Semaphore:
    global _COMMAND_SEMAPHORE, _COMMAND_SEMAPHORE_SIZE
    size = max(1, get_settings().max_concurrent_commands)
    if _COMMAND_SEMAPHORE is None or size != _COMMAND_SEMAPHORE_SIZE:
        _COMMAND_SEMAPHORE = asyncio.Semaphore(size)
        _COMMAND_SEMAPHORE_SIZE = size
    return _COMMAND_SEMAPHORE


def _shell_idempotency_lock(key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _SHELL_IDEMPOTENCY_GUARD:
        locks = _SHELL_IDEMPOTENCY_LOCKS.get(loop)
        if locks is None:
            locks = {}
            _SHELL_IDEMPOTENCY_LOCKS[loop] = locks
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock


async def _run_shell_mutation_once(
    operation: str,
    idempotency_key: str | None,
    request_payload: dict[str, object],
    callback: Callable[[], Awaitable[dict]],
) -> dict:
    key = str(idempotency_key or "").strip()
    if not key:
        return await callback()
    if len(key) > 256:
        raise ValueError("idempotency_key must be 256 characters or fewer")
    fingerprint = hashlib.sha256(f"{operation}:{key}".encode()).hexdigest()
    state_key = f"shell-idempotency/{fingerprint}.json"
    request_fingerprint = hashlib.sha256(
        json.dumps(
            request_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()
    store = get_state_store()
    async with _shell_idempotency_lock(state_key):
        with state_lock(state_key):
            raw = store.read_bytes(state_key)
            entry = json.loads(raw.decode("utf-8")) if raw else None
            now = time.time()
            if isinstance(entry, dict):
                if entry.get("state") == "completed" and float(entry.get("expires_at") or 0) <= now:
                    store.delete(state_key)
                    entry = None
                elif entry.get("fingerprint") != request_fingerprint:
                    raise ValueError("idempotency_key was already used for a different shell request")
                elif entry.get("state") == "completed":
                    result = entry.get("result")
                    if not isinstance(result, dict):
                        raise RuntimeError("cached shell mutation result is invalid")
                    return result
                else:
                    raise RuntimeError(
                        "this idempotency_key was already used for a shell mutation whose "
                        "outcome is still being reconciled; inspect the shell before retrying"
                    )
            store.write_bytes(
                state_key,
                json.dumps(
                    {
                        "state": "pending",
                        "created_at": now,
                        "fingerprint": request_fingerprint,
                    }
                ).encode("utf-8"),
            )
        try:
            result = await callback()
        except BaseException:
            with suppress(Exception), state_lock(state_key):
                store.write_bytes(
                    state_key,
                    json.dumps(
                        {
                            "state": "uncertain",
                            "updated_at": time.time(),
                            "fingerprint": request_fingerprint,
                        }
                    ).encode("utf-8"),
                )
            raise
        with state_lock(state_key):
            store.write_bytes(
                state_key,
                json.dumps(
                    {
                        "state": "completed",
                        "result": result,
                        "fingerprint": request_fingerprint,
                        "expires_at": time.time() + SHELL_IDEMPOTENCY_TTL_S,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
        return result


def _shell_start_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _SHELL_START_LOCKS_GUARD:
        lock = _SHELL_START_LOCKS.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _SHELL_START_LOCKS[loop] = lock
        return lock


def quote_shell_argument(value: str) -> str:
    name = _shell_program_name(get_settings().shell_executable)
    powershell = "power" + "shell"
    if name in {powershell + ".exe", powershell, "pwsh.exe", "pwsh"}:
        return powershell_single_quoted(value)
    if name in {"cmd.exe", "cmd"}:
        return subprocess.list2cmdline([value])
    return shlex.quote(value)


def quote_shell_executable(value: str) -> str:
    quoted = quote_shell_argument(value)
    name = _shell_program_name(get_settings().shell_executable)
    powershell = "power" + "shell"
    if name in {powershell + ".exe", powershell, "pwsh.exe", "pwsh"}:
        return f"& {quoted}"
    return quoted


def python_script_command(path: Path) -> str:
    """Build the tracked Python job command with the child's real exit status."""
    settings = get_settings()
    command = f"{quote_shell_executable(settings.python_bin)} {quote_shell_argument(str(path))}"
    if sys.platform == "win32" and _shell_program_name(settings.shell_executable) in {
        "powershell.exe", "powershell", "pwsh.exe", "pwsh"
    }:
        # Reset the status first: a failed launch must not become a stale success.
        return f"$LASTEXITCODE = $null; {command}; if ($null -eq $LASTEXITCODE) {{ exit 1 }}; exit $LASTEXITCODE"
    return command


def environment_probe_command() -> str:
    """Build the environment diagnostics for the configured shell."""
    settings = get_settings()
    name = _shell_program_name(settings.shell_executable)
    python = quote_shell_executable(settings.python_bin)
    git = quote_shell_executable(settings.git_bin)
    powershell = "power" + "shell"
    if name in {powershell + ".exe", powershell, "pwsh.exe", "pwsh"}:
        probes = [
            "[Environment]::OSVersion.VersionString", "[Environment]::UserName",
            "(Get-Location).Path", f"{python} --version", f"{git} --version",
        ]
        checked = [f"{probe}; if (-not $?) {{ $lsmProbeFailed = 1 }}" for probe in probes]
        return (
            "$lsmProbeFailed = 0; " + "; echo '---'; ".join(checked[:3])
            + "; echo '---'; " + "; ".join(checked[3:]) + "; exit $lsmProbeFailed"
        )
    if name in {"cmd.exe", "cmd"}:
        probes = ["ver", "whoami", "cd", f"{python} --version", f"{git} --version"]
        checked = [f'({probe} || set "LSM_PROBE_FAILED=1")' for probe in probes]
        return (
            'set "LSM_PROBE_FAILED=" & ' + " & echo ---& ".join(checked[:3])
            + " & echo ---& " + " & ".join(checked[3:])
            + " & if defined LSM_PROBE_FAILED (exit /b 1) else (exit /b 0)"
        )
    probes = ["uname -a", "id", "pwd", f"{python} --version", f"{git} --version"]
    checked = [f"{probe} || lsm_probe_failed=1" for probe in probes]
    return (
        "lsm_probe_failed=0; " + "; echo '---'; ".join(checked[:3])
        + "; echo '---'; " + "; ".join(checked[3:]) + '; test "$lsm_probe_failed" -eq 0'
    )


def _shell_command_args(command: str) -> list[str]:
    return shell_command_args(get_settings().shell_executable, command)


def _persistent_shell_args(command: str | None = None) -> list[str]:
    return persistent_shell_args(get_settings().shell_executable, command)


def _persistent_pipe_shell_args(command: str | None = None) -> list[str]:
    return persistent_pipe_shell_args(get_settings().shell_executable, command)


def _use_native_persistent_shell_backend() -> bool:
    return sys.platform == "win32"


def _use_windows_persistent_shell_backend() -> bool:
    return _use_native_persistent_shell_backend()


async def _spawn_process(command: str, cwd: str) -> asyncio.subprocess.Process:
    args = _shell_command_args(command)
    try:
        kwargs = dict(
            cwd=cwd,
            env=subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(sys.platform != "win32"),
            **managed_process_kwargs(),
        )
        if sys.platform == "win32" and _shell_program_name(args[0]) in {"cmd", "cmd.exe"}:
            return await create_raw_windows_subprocess(
                windows_cmd_command_line(args[0], command), **kwargs
            )
        return await asyncio.create_subprocess_exec(*args, **kwargs)
    except FileNotFoundError as exc:
        raise process_start_not_found_error(
            exc,
            executable=str(args[0]),
            command=command,
            cwd=cwd,
        ) from exc


async def _await_process_start(awaitable):
    """Register the process handle before allowing cancellation to unwind.

    A Windows child can run before asyncio finishes connecting its pipes. If
    process creation is cancelled in that interval, killing only the untracked
    shell loses its descendant tree. Keep this short creation phase owned, then
    let the caller terminate the registered process with the normal native path.
    """
    task = asyncio.create_task(awaitable)
    cancelled = False
    while True:
        try:
            return await asyncio.shield(task), cancelled
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True


async def _read_stream_tail(stream: asyncio.StreamReader | None, tail: TailBuffer) -> None:
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        tail.append(chunk)


async def _wait_for_process_exit(proc: asyncio.subprocess.Process, timeout_s: int) -> bool:
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_s)
        return True
    except (asyncio.TimeoutError, TimeoutError):  # noqa: UP041
        return False


async def _terminate_windows_process_tree(proc: asyncio.subprocess.Process) -> str:
    """Stop the owned shell and descendants before losing the tree root PID."""
    if proc.returncode is not None:
        return ""
    windows = os.environ.get("SYSTEMROOT") or os.environ.get("WINDIR")
    executable = str(Path(windows) / "System32" / "taskkill.exe") if windows else "taskkill"
    killer = None
    error = ""
    try:
        killer = await asyncio.create_subprocess_exec(
            executable, "/PID", str(proc.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            **managed_process_kwargs(),
        )
        await asyncio.wait_for(killer.wait(), timeout=GRACEFUL_TERMINATION_TIMEOUT_S + KILL_TERMINATION_TIMEOUT_S)
        if killer.returncode and proc.returncode is None:
            error = f"Windows process tree termination failed (exit {killer.returncode})"
    except (OSError, asyncio.TimeoutError, TimeoutError) as exc:  # noqa: UP041
        error = "Windows process tree termination failed (" + type(exc).__name__ + ")"
    finally:
        if killer is not None and killer.returncode is None:
            killer.kill()
            await killer.wait()
    if error and proc.returncode is None:
        # Still reap the root on OS-helper failure, but never report tree cleanup
        # as successful when descendant termination could not be established.
        with suppress(ProcessLookupError):
            proc.kill()
    if await _wait_for_process_exit(proc, KILL_TERMINATION_TIMEOUT_S):
        return error
    return error or "Windows process did not exit after tree termination"


async def _terminate_process_group(proc: asyncio.subprocess.Process) -> str:
    if sys.platform == "win32":
        return await _terminate_windows_process_tree(proc)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        proc.terminate()

    output = await _wait_for_process_exit(proc, GRACEFUL_TERMINATION_TIMEOUT_S)
    if output:
        return ""

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        proc.kill()

    output = await _wait_for_process_exit(proc, KILL_TERMINATION_TIMEOUT_S)
    if output:
        return ""
    return "Process did not exit after SIGKILL"


async def _finish_reader_tasks(
    tasks: list[asyncio.Task[None]], timeout_s: float = READER_DRAIN_TIMEOUT_S
) -> None:
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=timeout_s)
    except (asyncio.TimeoutError, TimeoutError):  # noqa: UP041
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _close_process_transport(proc: asyncio.subprocess.Process) -> None:
    """Close subprocess pipes before the owning event loop shuts down.

    Windows Proactor transports can otherwise survive until garbage collection and emit an
    unraisable ``Event loop is closed`` exception after an otherwise successful call. The
    private transport fallback is isolated here because asyncio Process has no public close.
    """

    if proc.stdin is not None:
        proc.stdin.close()
        with suppress(OSError, asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(proc.stdin.wait_closed(), timeout=1)
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        transport.close()
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def run_shell(
    command: str, cwd: str = ".", timeout_s: int | None = None, max_output_bytes: int | None = None
) -> CommandResult:
    check_command_policy(command)
    resolved_cwd = resolve_path(cwd, must_exist=True)
    start = time.time()
    audit("run_shell_start", command=command, cwd=str(resolved_cwd))
    timeout = clamp_timeout(timeout_s)

    proc: asyncio.subprocess.Process | None = None
    timed_out = False
    termination_error = ""
    output_limit = _effective_output_limit(max_output_bytes)
    stdout_tail = TailBuffer(output_limit, bytearray())
    stderr_tail = TailBuffer(output_limit, bytearray())
    reader_tasks: list[asyncio.Task[None]] = []

    async def spawn_and_wait() -> None:
        nonlocal proc
        proc, cancelled = await _await_process_start(_spawn_process(command, str(resolved_cwd)))
        # A child may have produced output before its handle was registered.
        # Start draining both pipes even if registration outlasted the deadline.
        if proc is not None:
            reader_tasks.extend(
                [
                    asyncio.create_task(_read_stream_tail(proc.stdout, stdout_tail)),
                    asyncio.create_task(_read_stream_tail(proc.stderr, stderr_tail)),
                ]
            )
        if cancelled:
            raise asyncio.CancelledError
        await proc.wait()

    semaphore = _command_semaphore()
    acquired = False
    try:
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
            acquired = True
            elapsed = max(0.0, time.time() - start)
            remaining_timeout = max(0.001, timeout - elapsed)
            await asyncio.wait_for(spawn_and_wait(), timeout=remaining_timeout)
        except (asyncio.TimeoutError, TimeoutError):  # noqa: UP041
            timed_out = True
            if proc is None:
                reader_tasks = []
                termination_error = "Timed out while starting subprocess"
            else:
                termination_error = await _terminate_process_group(proc)
        except asyncio.CancelledError:
            if proc is not None:
                await asyncio.shield(_terminate_process_group(proc))
            raise
    finally:
        try:
            if reader_tasks:
                await _finish_reader_tasks(reader_tasks)
        finally:
            try:
                if proc is not None:
                    await _close_process_transport(proc)
            finally:
                if acquired:
                    semaphore.release()

    if termination_error:
        stderr_tail.append(termination_error.encode())

    stdout_b, stderr_b, total_truncated = _shared_tail_bytes(
        bytes(stdout_tail.data), bytes(stderr_tail.data), output_limit
    )
    stdout = stdout_b.decode(errors="replace")
    stderr = stderr_b.decode(errors="replace")
    truncated = stdout_tail.truncated or stderr_tail.truncated or total_truncated
    duration_ms = int((time.time() - start) * 1000)
    result = CommandResult(
        ok=(proc is not None and proc.returncode == 0 and not timed_out),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        cwd=relative_display(resolved_cwd),
        command=command,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
    )
    audit(
        "run_shell_end",
        command=command,
        cwd=str(resolved_cwd),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        truncated=truncated,
    )
    return result


async def public_run_shell(
    command: str, cwd: str = ".", timeout_s: int | None = None, max_output_bytes: int | None = None
) -> CommandResult:
    return await run_shell(command, cwd, timeout_s, max_output_bytes)


async def _run_exec(
    argv: list[str],
    *,
    cwd: str = ".",
    timeout_s: int = 10,
    env: dict[str, str] | None = None,
    bypass_limit: bool = False,
) -> CommandResult:
    resolved_cwd = resolve_path(cwd, must_exist=True)
    command = shlex.join(argv)
    check_command_policy(command)
    start = time.time()
    audit("run_shell_start", command=command, cwd=str(resolved_cwd))
    timeout = clamp_timeout(timeout_s)
    output_limit = _effective_output_limit()
    stdout_tail = TailBuffer(output_limit, bytearray())
    stderr_tail = TailBuffer(output_limit, bytearray())
    reader_tasks: list[asyncio.Task[None]] = []
    proc: asyncio.subprocess.Process | None = None
    timed_out = False
    termination_error = ""

    async def spawn_and_wait() -> None:
        nonlocal proc
        proc, cancelled = await _await_process_start(asyncio.create_subprocess_exec(
            *argv,
            cwd=str(resolved_cwd),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=(sys.platform != "win32"),
            **managed_process_kwargs(),
        ))
        # A child may have produced output before its handle was registered.
        # Start draining both pipes even if registration outlasted the deadline.
        if proc is not None:
            reader_tasks.extend(
                [
                    asyncio.create_task(_read_stream_tail(proc.stdout, stdout_tail)),
                    asyncio.create_task(_read_stream_tail(proc.stderr, stderr_tail)),
                ]
            )
        if cancelled:
            raise asyncio.CancelledError
        await proc.wait()

    semaphore = None if bypass_limit else _command_semaphore()
    acquired = False
    try:
        try:
            if semaphore is not None:
                await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
                acquired = True
                elapsed = max(0.0, time.time() - start)
                timeout = max(0.001, timeout - elapsed)
            await asyncio.wait_for(spawn_and_wait(), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):  # noqa: UP041
            timed_out = True
            if proc is None:
                termination_error = "Timed out while starting subprocess"
            else:
                termination_error = await _terminate_process_group(proc)
        except asyncio.CancelledError:
            if proc is not None:
                await asyncio.shield(_terminate_process_group(proc))
            raise
    finally:
        try:
            if reader_tasks:
                await _finish_reader_tasks(reader_tasks)
        finally:
            try:
                if proc is not None:
                    await _close_process_transport(proc)
            finally:
                if acquired and semaphore is not None:
                    semaphore.release()

    if termination_error:
        stderr_tail.append(termination_error.encode())
    stdout_b, stderr_b, total_truncated = _shared_tail_bytes(
        bytes(stdout_tail.data), bytes(stderr_tail.data), output_limit
    )
    duration_ms = int((time.time() - start) * 1000)
    result = CommandResult(
        ok=(proc is not None and proc.returncode == 0 and not timed_out),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        cwd=relative_display(resolved_cwd),
        command=command,
        stdout=stdout_b.decode(errors="replace"),
        stderr=stderr_b.decode(errors="replace"),
        truncated=stdout_tail.truncated or stderr_tail.truncated or total_truncated,
    )
    audit(
        "run_shell_end",
        command=command,
        cwd=str(resolved_cwd),
        exit_code=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        duration_ms=duration_ms,
        truncated=result.truncated,
    )
    return result


def _tmux_session_name(name: str | None = None) -> str:
    base = name or f"mcp-{uuid.uuid4().hex[:8]}"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", base.strip())[:64].strip(".-")
    return cleaned or f"mcp-{uuid.uuid4().hex[:8]}"


def _tmux_session_cwd(args: list[str]) -> str:
    if args and args[0] == "new-session":
        with suppress(ValueError, IndexError):
            return args[args.index("-c") + 1]
    return "."


def _resolved_tmux_shell(session_cwd: str = ".") -> str:
    configured = os.path.expanduser(get_settings().shell_executable)
    candidate = shutil.which(configured) or configured
    if os.path.isabs(candidate):
        return candidate
    return os.path.abspath(os.path.join(session_cwd, candidate))


async def tmux(
    args: list[str], timeout_s: int = 10, *, bypass_limit: bool = False
) -> CommandResult:
    selection = resolve_tmux()
    if selection.path is None:
        raise RuntimeError("tmux is unavailable and no bundled helper matches this platform")
    env = subprocess_env()
    env["SHELL"] = _resolved_tmux_shell(_tmux_session_cwd(args))
    return await _run_exec(
        [selection.path, "-L", tmux_socket_name(), *args],
        cwd=".",
        timeout_s=timeout_s,
        env=env,
        bypass_limit=bypass_limit,
    )


async def _read_native_shell_stream(
    session: NativeShellSession, stream: asyncio.StreamReader | None
) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            session.output.append(chunk)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        session.output.append(f"\n<native shell reader stopped: {exc!r}>\n".encode())


async def _drain_exited_native_session(session_id: str, session: NativeShellSession) -> None:
    try:
        pending = [task for task in session.readers if not task.done()]
        if pending:
            # A descendant may still own the write end after the root exits.
            await asyncio.wait(pending, timeout=0.25)
    finally:
        try:
            for task in session.readers:
                if not task.done():
                    task.cancel()
            if session.readers:
                await asyncio.gather(*session.readers, return_exceptions=True)
        finally:
            await _close_process_transport(session.process)
            if _NATIVE_SHELL_SESSIONS.get(session_id) is session:
                _NATIVE_SHELL_SESSIONS.pop(session_id)


async def _retire_exited_native_session(session_id: str, session: NativeShellSession) -> None:
    """Reap each departed shell once, even if a caller is cancelled."""
    if _NATIVE_SHELL_SESSIONS.get(session_id) is not session:
        return
    owner_task = session.retirement or next(iter(session.readers), None)
    if owner_task is not None and owner_task.get_loop().is_closed():
        # This process has exited and its loop can no longer run pipe callbacks.
        # Drop the stale entry instead of awaiting or closing foreign-loop objects.
        _NATIVE_SHELL_SESSIONS.pop(session_id)
        return
    if session.retirement is None:
        session.retirement = asyncio.create_task(_drain_exited_native_session(session_id, session))
    task = session.retirement
    cancelled = False
    while True:
        try:
            await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def _get_native_session(session_id: str) -> NativeShellSession:
    session = _NATIVE_SHELL_SESSIONS.get(session_id)
    if session is None:
        raise RuntimeError(f"Persistent shell session not found: {session_id}")
    if session.process.returncode is not None:
        await _retire_exited_native_session(session_id, session)
        raise RuntimeError(
            f"Persistent shell session exited with code {session.process.returncode}: {session_id}"
        )
    return session


async def _native_start_shell(
    cwd: str = ".", name: str | None = None, command: str | None = None,
    *, runner_argv: list[str] | None = None,
) -> dict:
    resolved_cwd = resolve_path(cwd, must_exist=True)
    max_sessions = max(1, get_settings().max_tmux_sessions)
    active = (await _native_list_shells())["sessions"]
    if len(active) >= max_sessions:
        raise RuntimeError(f"Refusing to start more than {max_sessions} persistent shell sessions")

    session_id = _tmux_session_name(name)
    if session_id in _NATIVE_SHELL_SESSIONS or (
        sys.platform == "win32" and conpty_ops.has_session(session_id)
    ):
        raise RuntimeError(f"Persistent shell session already exists: {session_id}")

    initial = command or get_settings().shell_executable
    check_command_policy(initial)
    args = runner_argv if runner_argv is not None else _persistent_pipe_shell_args(command)
    try:
        kwargs = dict(
            cwd=str(resolved_cwd),
            env=subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL if runner_argv is not None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=(sys.platform != "win32"),
            **managed_process_kwargs(),
        )
        if (
            runner_argv is None and command and sys.platform == "win32"
            and _shell_program_name(args[0]) in {"cmd", "cmd.exe"}
        ):
            proc = await create_raw_windows_subprocess(
                windows_cmd_command_line(args[0], command), **kwargs
            )
        else:
            proc = await asyncio.create_subprocess_exec(*args, **kwargs)
    except FileNotFoundError as exc:
        raise process_start_not_found_error(
            exc,
            executable=str(args[0]),
            command=initial,
            cwd=resolved_cwd,
        ) from exc
    session = NativeShellSession(
        session_id=session_id,
        process=proc,
        cwd=resolved_cwd,
        command=initial,
        created=int(time.time()),
        output=TailBuffer(NATIVE_SHELL_BUFFER_BYTES, bytearray()),
        readers=[],
        lock=asyncio.Lock(),
    )
    session.readers.append(asyncio.create_task(_read_native_shell_stream(session, proc.stdout)))
    _NATIVE_SHELL_SESSIONS[session_id] = session
    audit(
        "shell_start", session=session_id, cwd=str(resolved_cwd), command=initial, backend="native"
    )
    return {
        "session_id": session_id,
        "cwd": relative_display(resolved_cwd),
        "command": initial,
        "backend": "native",
    }


def _native_descendant_pids(parent_pid: int) -> list[int]:
    """Return descendants deepest-first without signaling the persistent shell itself."""
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            check=False,
            timeout=1,
            **managed_process_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []

    children: dict[int, list[int]] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            pid, ppid = map(int, fields)
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)

    descendants: list[tuple[int, int]] = []
    stack = [(pid, 1) for pid in children.get(parent_pid, [])]
    while stack:
        pid, depth = stack.pop()
        descendants.append((pid, depth))
        stack.extend((child, depth + 1) for child in children.get(pid, []))
    descendants.sort(key=lambda item: item[1], reverse=True)
    return [pid for pid, _depth in descendants]


async def _native_send_shell(session_id: str, input_text: str, enter: bool = True) -> dict:
    session = await _get_native_session(session_id)
    if session.process.stdin is None:
        raise RuntimeError(f"Persistent shell session has no stdin: {session_id}")
    newline = "\r\n" if sys.platform == "win32" else "\n"

    async def write_input(value: str, append_newline: bool) -> None:
        if not value and not append_newline:
            return
        if not append_newline:
            value = value.replace("\r\n", "\n").replace("\r", "\n")
            if newline != "\n":
                value = value.replace("\n", newline)
        session.process.stdin.write((value + (newline if append_newline else "")).encode())
        await session.process.stdin.drain()

    async def interrupt() -> None:
        if sys.platform != "win32":
            descendants = await to_thread(
                _native_descendant_pids, session.process.pid
            )
            for pid in descendants:
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGINT)
            return
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                session.process.send_signal(ctrl_break)
                return
            except (OSError, ValueError):
                pass
        await write_input("\x03", False)

    async def send_unix_pipe_input(value: str, append_newline: bool) -> None:
        normalized = value.replace("\r\n", "\n").replace("\r", "\n")
        if append_newline:
            normalized += "\n"
        for character in normalized:
            if character == "\x03":
                session.input_buffer.clear()
                session.output.append(b"^C\n")
                await interrupt()
            elif character in {"\x08", "\x7f"}:
                if session.input_buffer:
                    # Back up over UTF-8 continuation bytes to erase one code point.
                    start = len(session.input_buffer) - 1
                    while start > 0 and session.input_buffer[start] & 0xC0 == 0x80:
                        start -= 1
                    del session.input_buffer[start:]
                    session.output.append(b"\b \b")
            elif character == "\n":
                pending = bytes(session.input_buffer)
                session.input_buffer.clear()
                session.output.append(b"\n")
                session.process.stdin.write(pending + b"\n")
                await session.process.stdin.drain()
            else:
                encoded = character.encode()
                session.input_buffer.extend(encoded)
                session.output.append(encoded)

    async with session.lock:
        if sys.platform != "win32":
            await send_unix_pipe_input(input_text, enter)
        else:
            parts = input_text.split("\x03")
            for index, part in enumerate(parts):
                await write_input(part, enter and index == len(parts) - 1)
                if index < len(parts) - 1:
                    await interrupt()
    audit(
        "shell_send",
        session=session_id,
        bytes=len(input_text.encode()),
        enter=enter,
        backend="native",
    )
    return {"session_id": session_id, "sent_bytes": len(input_text.encode()), "enter": enter}


async def _native_read_shell(session_id: str, lines: int = 200) -> dict:
    session = _NATIVE_SHELL_SESSIONS.get(session_id)
    if session is None:
        raise RuntimeError(f"Persistent shell session not found: {session_id}")
    output = terminal_output_tail(bytes(session.output.data), lines)
    audit("shell_read", session=session_id, lines=lines, backend="native")
    return {"session_id": session_id, "output": output}


def _kill_native_process_group(proc: asyncio.subprocess.Process) -> None:
    """Escalate to SIGKILL without waiting when a timed stop is abandoned."""
    if proc.returncode is not None:
        return
    if sys.platform == "win32":
        with suppress(OSError):
            proc.kill()
        return
    with suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with suppress(OSError):
        proc.kill()


async def _native_stop_process(proc: asyncio.subprocess.Process) -> str:
    if proc.returncode is not None:
        return ""
    if sys.platform == "win32":
        return await _terminate_windows_process_tree(proc)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        proc.terminate()

    if await _wait_for_process_exit(proc, GRACEFUL_TERMINATION_TIMEOUT_S):
        return ""

    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        proc.kill()

    if await _wait_for_process_exit(proc, KILL_TERMINATION_TIMEOUT_S):
        return ""
    return "Process did not exit after termination"


async def _native_kill_shell(session_id: str) -> dict:
    session = _NATIVE_SHELL_SESSIONS.get(session_id)
    if session is None:
        return {
            "session_id": session_id,
            "killed": False,
            "stderr": "Persistent shell session not found",
        }
    if session.process.returncode is not None:
        await _retire_exited_native_session(session_id, session)
        audit("shell_kill", session=session_id, ok=True, backend="native")
        return {"session_id": session_id, "killed": True, "stderr": ""}
    _NATIVE_SHELL_SESSIONS.pop(session_id)
    try:
        stderr = await _native_stop_process(session.process)
    except asyncio.CancelledError:
        # A shutdown timeout may abandon the graceful stop; escalate so the
        # already-untracked shell does not keep running.
        _kill_native_process_group(session.process)
        raise
    for reader in session.readers:
        reader.cancel()
    if session.readers:
        await asyncio.gather(*session.readers, return_exceptions=True)
    await _close_process_transport(session.process)
    audit("shell_kill", session=session_id, ok=not stderr, backend="native")
    return {"session_id": session_id, "killed": not stderr, "stderr": stderr}


async def shutdown_native_shells(*, keep: set[str] | None = None) -> int:
    """Stop native shells except the session ids in ``keep`` (durable jobs)."""
    skip = keep or set()
    session_ids = [session_id for session_id in _NATIVE_SHELL_SESSIONS if session_id not in skip]
    if not session_ids:
        return 0
    await asyncio.gather(
        *(_native_kill_shell(session_id) for session_id in session_ids),
        return_exceptions=True,
    )
    return len(session_ids)


async def _native_list_shells() -> dict:
    exited = [(sid, session) for sid, session in _NATIVE_SHELL_SESSIONS.items()
              if session.process.returncode is not None]
    if exited:
        await asyncio.gather(*(_retire_exited_native_session(sid, session) for sid, session in exited))
    sessions = []
    for session_id, session in _NATIVE_SHELL_SESSIONS.items():
        if session.process.returncode is not None:
            continue
        sessions.append(
            {
                "session_id": session_id,
                "created": str(session.created),
                "attached": "0",
                "backend": "native",
            }
        )
    return {"sessions": sessions}


async def _start_shell_unlocked(
    cwd: str = ".", name: str | None = None, command: str | None = None
) -> dict:
    if _use_windows_persistent_shell_backend():
        if conpty_ops.is_available():
            await _check_windows_session_capacity(name)
            return await conpty_ops.start_shell(cwd, name, command, check_command_policy)
        return await _native_start_shell(cwd, name, command)

    selection = resolve_tmux()
    if selection.path is None:
        return await _native_start_shell(cwd, name, command)

    resolved_cwd = resolve_path(cwd, must_exist=True)
    sessions = await list_shells()
    max_sessions = max(1, get_settings().max_tmux_sessions)
    if len(sessions.get("sessions", [])) >= max_sessions:
        raise RuntimeError(f"Refusing to start more than {max_sessions} persistent shell sessions")
    session = _tmux_session_name(name)
    initial = command or get_settings().shell_executable
    check_command_policy(initial)
    cmd = [
        "new-session",
        "-d",
        "-s",
        session,
        "-c",
        str(resolved_cwd),
        initial,
    ]
    result = await tmux(cmd)
    if not result.ok:
        raise RuntimeError(result.stderr or result.stdout)
    if not command:
        alive = await tmux(
            ["has-session", "-t", f"={session}"], timeout_s=5, bypass_limit=True
        )
        if not alive.ok:
            with suppress(Exception):
                await tmux(
                    ["kill-session", "-t", f"={session}"],
                    timeout_s=5,
                    bypass_limit=True,
                )
            detail = (alive.stderr or alive.stdout).strip()
            message = f"Persistent shell session exited during startup: {session}"
            if detail:
                message += f" ({detail})"
            raise RuntimeError(message)
    backend = f"tmux-{selection.source}"
    audit("shell_start", session=session, cwd=str(resolved_cwd), command=initial, backend=backend)
    return {
        "session_id": session,
        "cwd": relative_display(resolved_cwd),
        "command": initial,
        "backend": backend,
    }


def lookup_shell_idempotency(idempotency_key: str, operation: str = "start") -> dict:
    """Inspect the original shell idempotency journal without invoking a shell."""
    if operation not in {"start", "send", "kill"}:
        raise ValueError("Unknown native shell mutation")
    key = str(idempotency_key or "").strip()
    if not key or len(key) > 256:
        raise ValueError("Invalid idempotency key")
    state_key = "shell-idempotency/" + hashlib.sha256(f"{operation}:{key}".encode()).hexdigest() + ".json"
    raw = get_state_store().read_bytes(state_key)
    entry = json.loads(raw) if raw else {}
    if entry.get("state") != "completed":
        return {"session_id": None, "status": entry.get("state", "not_found")}
    result = entry.get("result") or {}
    return {"session_id": result.get("session_id"), "status": "completed"}


async def _check_windows_session_capacity(name: str | None) -> None:
    """Preserve the shared shell-session budget across native jobs and ConPTY."""
    sessions = (await list_shells())["sessions"]
    if name is not None and any(
        session["session_id"] in {_tmux_session_name(name), conpty_ops._session_name(name)}
        for session in sessions
    ):
        raise RuntimeError(f"Persistent shell session already exists: {name}")
    maximum = max(1, get_settings().max_tmux_sessions)
    if len(sessions) >= maximum:
        raise RuntimeError(f"Refusing to start more than {maximum} persistent shell sessions")


async def start_windows_job_runner(cwd: str, name: str, command: str, argv: list[str]) -> dict:
    """Start a non-interactive Job Runner under native tree ownership, not ConPTY."""
    async with _shell_start_lock():
        await _check_windows_session_capacity(name)
        return await _native_start_shell(cwd, name, command, runner_argv=argv)


async def start_shell(
    cwd: str = ".", name: str | None = None, command: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    async def start() -> dict:
        async with _shell_start_lock():
            return await _start_shell_unlocked(cwd, name, command)
    return await _run_shell_mutation_once(
        "start", idempotency_key, {"cwd": cwd, "name": name, "command": command}, start
    )


def _validate_persistent_shell_size(cols: int, rows: int) -> tuple[int, int]:
    columns = int(cols)
    lines = int(rows)
    if not PERSISTENT_SHELL_MIN_COLUMNS <= columns <= PERSISTENT_SHELL_MAX_COLUMNS:
        raise ValueError(
            f"cols must be between {PERSISTENT_SHELL_MIN_COLUMNS} and "
            f"{PERSISTENT_SHELL_MAX_COLUMNS}"
        )
    if not PERSISTENT_SHELL_MIN_ROWS <= lines <= PERSISTENT_SHELL_MAX_ROWS:
        raise ValueError(
            f"rows must be between {PERSISTENT_SHELL_MIN_ROWS} and "
            f"{PERSISTENT_SHELL_MAX_ROWS}"
        )
    return columns, lines


async def _native_resize_shell(session_id: str, cols: int, rows: int) -> dict:
    await _get_native_session(session_id)
    return {
        "session_id": session_id,
        "cols": cols,
        "rows": rows,
        "resized": False,
        "backend": "native",
    }


async def resize_shell(session_id: str, cols: int, rows: int) -> dict:
    columns, lines = _validate_persistent_shell_size(cols, rows)
    if _use_windows_persistent_shell_backend():
        if conpty_ops.has_session(session_id):
            return await conpty_ops.resize_shell(session_id, columns, lines)
        return await _native_resize_shell(session_id, columns, lines)
    if session_id in _NATIVE_SHELL_SESSIONS or resolve_tmux().path is None:
        return await _native_resize_shell(session_id, columns, lines)

    result = await tmux(
        [
            "resize-window",
            "-t",
            session_id,
            "-x",
            str(columns),
            "-y",
            str(lines),
        ]
    )
    if not result.ok:
        raise RuntimeError(result.stderr or result.stdout)
    return {
        "session_id": session_id,
        "cols": columns,
        "rows": lines,
        "resized": True,
        "backend": "tmux",
    }


async def send_shell(
    session_id: str,
    input_text: str,
    enter: bool = True,
    idempotency_key: str | None = None,
) -> dict:
    async def send() -> dict:
        if _use_windows_persistent_shell_backend():
            if conpty_ops.has_session(session_id):
                return await conpty_ops.send_shell(session_id, input_text, enter)
            return await _native_send_shell(session_id, input_text, enter)
        if session_id in _NATIVE_SHELL_SESSIONS or resolve_tmux().path is None:
            return await _native_send_shell(session_id, input_text, enter)

        result = await tmux(["send-keys", "-t", session_id, "-l", input_text])
        if not result.ok:
            raise RuntimeError(result.stderr or result.stdout)
        if enter:
            result = await tmux(["send-keys", "-t", session_id, "Enter"])
            if not result.ok:
                raise RuntimeError(result.stderr or result.stdout)
        audit(
            "shell_send",
            session=session_id,
            bytes=len(input_text.encode()),
            enter=enter,
            backend="tmux",
        )
        return {"session_id": session_id, "sent_bytes": len(input_text.encode()), "enter": enter}

    return await _run_shell_mutation_once(
        "send",
        idempotency_key,
        {"session_id": session_id, "input_text": input_text, "enter": enter},
        send,
    )


async def read_shell(session_id: str, lines: int = 200) -> dict:
    if _use_windows_persistent_shell_backend():
        if conpty_ops.has_session(session_id):
            return await conpty_ops.read_shell(session_id, lines)
        return await _native_read_shell(session_id, lines)
    if session_id in _NATIVE_SHELL_SESSIONS or resolve_tmux().path is None:
        return await _native_read_shell(session_id, lines)

    result = await tmux(["capture-pane", "-p", "-t", session_id, "-S", f"-{max(1, lines)}"])
    if not result.ok:
        raise RuntimeError(result.stderr or result.stdout)
    audit("shell_read", session=session_id, lines=lines, backend="tmux")
    return {"session_id": session_id, "output": result.stdout}


async def _tmux_pane_pids(session_id: str) -> list[int]:
    panes = await tmux(
        ["list-panes", "-s", "-t", session_id, "-F", "#{pane_pid}"],
        timeout_s=5,
        bypass_limit=True,
    )
    if not panes.ok:
        return []
    return [int(line.strip()) for line in panes.stdout.splitlines() if line.strip().isdigit()]


def _signal_posix_pid_group(pid: int, sig: int) -> bool:
    if os.name != "posix" or pid <= 1 or pid == os.getpid():
        return False
    own_pgid = os.getpgrp()
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        pgid = pid
    except OSError:
        pgid = 0
    if pgid > 1 and pgid != own_pgid:
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            pass
    try:
        os.kill(pid, sig)
        return True
    except OSError:
        return False


async def _reap_tmux_pane_pids(pane_pids: list[int]) -> None:
    if os.name != "posix":
        return
    alive = [pid for pid in pane_pids if _signal_posix_pid_group(pid, signal.SIGTERM)]
    if not alive:
        return
    deadline = asyncio.get_running_loop().time() + 1.0
    while alive and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.05)
        alive = [pid for pid in alive if _signal_posix_pid_group(pid, 0)]
    for pid in alive:
        _signal_posix_pid_group(pid, signal.SIGKILL)


async def kill_shell(session_id: str, idempotency_key: str | None = None) -> dict:
    async def kill() -> dict:
        if _use_windows_persistent_shell_backend():
            if conpty_ops.has_session(session_id):
                return await conpty_ops.kill_shell(session_id)
            return await _native_kill_shell(session_id)
        if session_id in _NATIVE_SHELL_SESSIONS or resolve_tmux().path is None:
            return await _native_kill_shell(session_id)

        pane_pids = await _tmux_pane_pids(session_id) if os.name == "posix" else []
        result = await tmux(["kill-session", "-t", session_id])
        if pane_pids:
            await _reap_tmux_pane_pids(pane_pids)
        audit("shell_kill", session=session_id, ok=result.ok, backend="tmux")
        return {"session_id": session_id, "killed": result.ok, "stderr": result.stderr}

    return await _run_shell_mutation_once("kill", idempotency_key, {"session_id": session_id}, kill)


async def _tmux_list_shells() -> list[dict]:
    if resolve_tmux().path is None:
        return []
    result = await tmux(
        [
            "list-sessions",
            "-F",
            "#{session_name}\t#{session_created}\t#{session_attached}",
        ],
        timeout_s=5,
    )
    if not result.ok:
        # tmux exits nonzero when no server or sessions exist.
        return []
    sessions = []
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if parts:
            sessions.append(
                {
                    "session_id": parts[0],
                    "created": parts[1] if len(parts) > 1 else None,
                    "attached": parts[2] if len(parts) > 2 else None,
                    "backend": f"tmux-{resolve_tmux().source}",
                }
            )
    return sessions


async def list_shells() -> dict:
    native_sessions = await _native_list_shells()
    sessions = list(native_sessions.get("sessions", []))
    if _use_windows_persistent_shell_backend():
        conpty_sessions = await conpty_ops.list_shells()
        sessions[0:0] = conpty_sessions.get("sessions", [])
    else:
        sessions[0:0] = await _tmux_list_shells()
    return {"sessions": sessions}
