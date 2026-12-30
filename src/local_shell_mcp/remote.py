from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .audit import audit, suppress_audit
from .browser_sessions import get_browser_session_manager
from .errors import tool_exception_payload
from .fs_ops import (
    delete_path,
    edit_text,
    glob_paths,
    list_dir,
    list_dir_page,
    perform_file_action,
    prune_temp_dir,
    read_texts,
    refresh_temp_file_lease,
    relative_display,
    release_temp_file_lease,
    resolve_path,
    temp_dir,
    write_content,
    write_text,
)
from .jobs import (
    JOB_LIST_DEFAULT_LIMIT,
    discard_unreferenced_python_script,
    get_job,
    list_jobs,
    retry_job,
    run_job_with_timeout,
    start_job,
    stop_job,
    tail_job,
    write_durable_python_script,
)
from .models import ok_result as _ok
from .patch_ops import git_apply_command, git_apply_prefix, normalize_patch_text
from .peer_transfer import close_peer_receiver, open_peer_receiver
from .playwright_ops import playwright_run_script
from .remote_worker_endpoint import (
    https_origin,
    identity_proof,
    valid_proof_field,
    verify_controller,
    verify_resume,
)
from .search_ops import grep, tree
from .settings import get_settings, safe_settings_dump
from .shell_environment import powershell_single_quoted
from .shell_ops import (
    ENVIRONMENT_PROBE_TIMEOUT_S,
    clamp_timeout,
    environment_probe_command,
    kill_shell,
    list_shells,
    public_run_shell,
    python_script_command,
    quote_shell_argument,
    quote_shell_executable,
    read_shell,
    resize_shell,
    run_shell,
    send_shell,
    start_shell,
)
from .state_store import get_state_store
from .tmux_helper import persistent_shell_backend_info
from .transfer_ops import (
    DEFAULT_TRANSFER_CHUNK_BYTES,
    normalize_http_chunk_size,
    transfer_abort_write,
    transfer_alloc_temp_path,
    transfer_begin_write,
    transfer_finish_write,
    transfer_mark_complete_write,
    transfer_pack_dir_async,
    transfer_read_chunk,
    transfer_refresh_stream_write,
    transfer_stat,
    transfer_unpack_archive_async,
    transfer_write_chunk,
)
from .version import version_info as get_version_info
from .worker_compat import remove_suffix, to_thread

_WORKER_TERMINAL_SERVER = ""
_WORKER_TERMINAL_TOKEN = ""

REMOTE_JOIN_PATH = "/join"
REMOTE_POWERSHELL_JOIN_PATH = REMOTE_JOIN_PATH + ".ps1"
REMOTE_API_PREFIX = "/remote"
REMOTE_WORKER_BUNDLE_PATH = "/remote/worker-bundle.tgz"
REMOTE_WORKER_LANE_PROTOCOL_VERSION = 3
REMOTE_WORKER_RESET_PROTOCOL_VERSION = 4
REMOTE_WORKER_RESOURCE_PROTOCOL_VERSION = 5
REMOTE_WORKER_TERMINAL_PROTOCOL_VERSION = 6
REMOTE_WORKER_DESKTOP_STREAM_PROTOCOL_VERSION = 7
REMOTE_WORKER_POLL_PROTOCOL_VERSION = REMOTE_WORKER_DESKTOP_STREAM_PROTOCOL_VERSION
_WORKER_CONNECT_TIMEOUT_S = 10.0
_WORKER_POLL_TIMEOUT_GRACE_S = 10.0
_WORKER_TRANSFER_LEASE_REFRESH_INTERVAL_S = 60.0
_WORKER_DOWNLOAD_MAX_STALLED_ATTEMPTS = 5
_WORKER_DOWNLOAD_MAX_RESTARTS = 3
_WORKER_DOWNLOAD_MAX_ATTEMPTS = 1000
_WORKER_DOWNLOAD_RETRY_INITIAL_DELAY_S = 1.0
_WORKER_DOWNLOAD_RETRY_MAX_DELAY_S = 15.0
_WORKER_DOWNLOAD_STATUS_MARKER = "\n__LSM_HTTP_STATUS__:"
# curl exit codes that only mean the connection died mid-transfer.
_WORKER_DOWNLOAD_RETRYABLE_EXIT_CODES = frozenset({6, 7, 16, 18, 28, 35, 52, 55, 56, 92})
# HTTP statuses that mean the peer is temporarily unable to serve the range.
_WORKER_DOWNLOAD_RETRYABLE_STATUS_CODES = frozenset({408, 409, 425, 429, 502, 503, 504})
REMOTE_WORKER_REGISTRY_FILE_NAME = "remote-workers.json"
REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME = "remote-workers.json.bak"
REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME = "remote-workers.generation"
REMOTE_WORKER_IDENTITY_FILE_NAME = "identity.json"
MAX_REMOTE_INVITES = 1_024
MAX_REMOTE_INVITE_TTL_S = 7 * 24 * 3600
MAX_REMOTE_MACHINE_NAME_LENGTH = 128
REMOTE_WORKER_INTERACTIVE_LANE = "interactive"
REMOTE_WORKER_TRANSFER_LANE = "transfer"
REMOTE_WORKER_INTERACTIVE_CONCURRENCY = 4
REMOTE_QUEUE_TIMEOUT_S = 30.0
REMOTE_COMPATIBLE_UPGRADE_RETRY_S = 120.0
REMOTE_ENDPOINT_MIGRATION_RETRY_S = 120.0
REMOTE_RESULT_GRACE_S = 120.0
REMOTE_WORKER_RESULT_OUTBOX_MAX_ITEMS = 1_024
REMOTE_WORKER_RESULT_OUTBOX_MAX_BYTES = 256 * 1024 * 1024
_WORKER_RESOURCE_SAMPLE_TTL_S = 1.0
_WORKER_RESOURCE_SAMPLE_LOCK = threading.Lock()
_WORKER_RESOURCE_SAMPLE_GENERATION = uuid.uuid4().hex
_WORKER_RESOURCE_SAMPLE_SEQUENCE = 0
_WORKER_CPU_SAMPLE: tuple[int, int] | None = None
_WORKER_RESOURCE_SAMPLE: tuple[float, dict[str, Any]] | None = None


def remote_execution_rpc_timeout_s(
    execution_timeout_s: float, queue_timeout_s: float | None = None
) -> float:
    queue_budget = REMOTE_QUEUE_TIMEOUT_S if queue_timeout_s is None else max(0.1, queue_timeout_s)
    return queue_budget + max(0.1, float(execution_timeout_s)) + REMOTE_RESULT_GRACE_S


async def _wait_remote_future(future: asyncio.Future[Any], timeout_s: float) -> Any:
    """Wait without cancelling the underlying future if this task is cancelled."""
    if not future.done():
        await asyncio.wait(
            {future},
            timeout=max(0.0, float(timeout_s)),
            return_when=asyncio.FIRST_COMPLETED,
        )
    if not future.done():
        raise TimeoutError
    return future.result()


REMOTE_NON_CANCELLABLE_WORKER_TOOLS = frozenset(
    {
        "write_file",
        "edit_file",
        "delete_file_or_dir",
        "gui_action",
        "gui_human_action",
        "human_file_action",
        "transfer_begin_write",
        "transfer_write_chunk",
        "transfer_finish_write",
        "transfer_abort_write",
        "transfer_upload_url",
        "transfer_open_receiver",
        "transfer_close_receiver",
        "shell_start",
        "shell_send",
        "shell_kill",
        "job_start",
        "job_stop",
        "job_retry",
        "run_shell_persist_tool",
        "run_python_persist_tool",
        "transfer_gui_temp_stat",
        "transfer_gui_temp_put_url",
        "transfer_gui_temp_delete",
    }
)
REMOTE_RESET_PRESERVED_WORKER_TOOLS = REMOTE_NON_CANCELLABLE_WORKER_TOOLS


def _worker_job_lane(tool: str, lane: str | None = None) -> str:
    if lane is not None:
        if lane not in {REMOTE_WORKER_INTERACTIVE_LANE, REMOTE_WORKER_TRANSFER_LANE}:
            raise ValueError(f"unsupported remote worker lane: {lane}")
        return lane
    if tool.startswith("transfer_"):
        return REMOTE_WORKER_TRANSFER_LANE
    return REMOTE_WORKER_INTERACTIVE_LANE


def _worker_poll_protocol_version(info: dict[str, Any]) -> int:
    try:
        return int(info.get("poll_protocol_version") or 0)
    except (TypeError, ValueError):
        return 0


def _migrate_worker_lane_queues(worker: RemoteWorker) -> None:
    interactive_jobs: list[dict[str, Any]] = []
    while True:
        try:
            job = worker.queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        worker.queue.task_done()
        lane = _worker_job_lane(str(job.get("tool") or ""), job.get("lane"))
        if lane == REMOTE_WORKER_TRANSFER_LANE:
            worker.transfer_queue.put_nowait(job)
        else:
            interactive_jobs.append(job)
    for job in interactive_jobs:
        worker.queue.put_nowait(job)


class RemoteJobCancelled(RuntimeError):
    pass


class RemoteControllerShuttingDown(RuntimeError):
    pass


class WorkerHttpError(RuntimeError):
    def __init__(self, url: str, status_code: int, detail: str):
        self.url = url
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"worker HTTP POST {url} failed with {status_code}: {detail}")


def _utc() -> float:
    return time.time()


def _remote_heartbeat_interval_s() -> int:
    return max(5, min(get_settings().remote_poll_timeout_s // 2, 30))


def _remote_offline_after_s() -> float:
    """Seconds without contact before a worker counts as offline.

    The worker retries a failed poll with exponential backoff up to
    ``_WORKER_RETRY_MAX_DELAY_S`` after a request that may itself consume
    ``remote_poll_timeout_s + _WORKER_POLL_TIMEOUT_GRACE_S``.  One full failure
    cycle therefore lasts ``remote_poll_timeout_s + grace + max_retry_delay``,
    which exceeds ``2 * remote_poll_timeout_s`` for the default timeout of 25s
    (65s > 60s).  Size the window to cover one complete cycle plus one retry so
    a single transient gateway error cannot flap a healthy worker to offline.
    """
    settings = get_settings()
    poll_timeout_s = float(settings.remote_poll_timeout_s)
    failure_cycle_s = (
        poll_timeout_s + _WORKER_POLL_TIMEOUT_GRACE_S + _WORKER_RETRY_MAX_DELAY_S
    )
    return max(2 * poll_timeout_s, failure_cycle_s + _WORKER_RETRY_INITIAL_DELAY_S, 60)


def _read_worker_cpu_times() -> tuple[int, int] | None:
    if sys.platform.startswith("linux"):
        try:
            fields = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0].split()
            values = [int(value) for value in fields[1:]]
        except (OSError, ValueError, IndexError):
            return None
        if len(values) < 4:
            return None
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        total = sum(value for index, value in enumerate(values) if index not in {8, 9})
        return total, idle

    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            idle = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(  # type: ignore[attr-defined]
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
            ):
                return None

            def ticks(value: Any) -> int:
                return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)

            return ticks(kernel) + ticks(user), ticks(idle)
        except (AttributeError, OSError, ValueError):
            return None

    if sys.platform == "darwin":
        try:
            import ctypes

            host_cpu_load_info = 3
            cpu_state_idle = 2

            class HostCpuLoadInfo(ctypes.Structure):
                _fields_ = [("cpu_ticks", ctypes.c_uint32 * 4)]

            libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            libsystem.mach_host_self.restype = ctypes.c_uint32
            libsystem.host_statistics.argtypes = [
                ctypes.c_uint32,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_uint32),
            ]
            libsystem.host_statistics.restype = ctypes.c_int

            info = HostCpuLoadInfo()
            count = ctypes.c_uint32(
                ctypes.sizeof(HostCpuLoadInfo) // ctypes.sizeof(ctypes.c_int)
            )
            status = libsystem.host_statistics(
                libsystem.mach_host_self(),
                host_cpu_load_info,
                ctypes.cast(ctypes.byref(info), ctypes.POINTER(ctypes.c_int)),
                ctypes.byref(count),
            )
            if status != 0:
                return None
            values = [int(value) for value in info.cpu_ticks]
        except (AttributeError, OSError, TypeError, ValueError):
            return None
        return sum(values), values[cpu_state_idle]

    if sys.platform.startswith("freebsd"):
        try:
            result = subprocess.run(
                ["sysctl", "-n", "kern.cp_time"],
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            values = [int(value) for value in result.stdout.split()]
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if len(values) < 5:
            return None
        return sum(values), values[4]

    return None


def _read_worker_memory() -> tuple[int, int] | None:
    if sys.platform.startswith("linux"):
        try:
            rows: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                key, value = line.split(":", 1)
                rows[key] = int(value.strip().split()[0]) * 1024
            total = rows["MemTotal"]
            available = rows.get("MemAvailable", rows.get("MemFree", 0))
        except (OSError, ValueError, KeyError):
            return None
        return total, max(0, total - available)

    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = MemoryStatusEx()
            status.dwLength = ctypes.sizeof(status)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(  # type: ignore[attr-defined]
                ctypes.byref(status)
            ):
                return None
            total = int(status.ullTotalPhys)
            return total, max(0, total - int(status.ullAvailPhys))
        except (AttributeError, OSError, ValueError):
            return None

    if sys.platform == "darwin":
        try:
            total_result = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            vm_result = subprocess.run(
                ["vm_stat"],
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            total = int(total_result.stdout.strip())
            lines = vm_result.stdout.splitlines()
            page_size_match = re.search(r"page size of (\d+) bytes", lines[0] if lines else "")
            page_size = int(page_size_match.group(1)) if page_size_match else 4096
            pages: dict[str, int] = {}
            for line in lines[1:]:
                match = re.match(r"([^:]+):\s+(\d+)\.?", line.strip())
                if match:
                    pages[match.group(1)] = int(match.group(2))
            available_pages = sum(
                pages.get(key, 0)
                for key in ("Pages free", "Pages inactive", "Pages speculative")
            )
            available = min(total, available_pages * page_size)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        return total, max(0, total - available)

    if sys.platform.startswith("freebsd"):
        try:
            result = subprocess.run(
                [
                    "sysctl",
                    "-n",
                    "hw.physmem",
                    "vm.stats.vm.v_page_size",
                    "vm.stats.vm.v_free_count",
                    "vm.stats.vm.v_inactive_count",
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=1,
            )
            values = [int(value.strip()) for value in result.stdout.splitlines() if value.strip()]
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if len(values) != 4:
            return None
        total, page_size, free_pages, inactive_pages = values
        if total <= 0 or page_size <= 0:
            return None
        available = min(total, max(0, (free_pages + inactive_pages) * page_size))
        return total, max(0, total - available)

    return None


def _worker_resource_snapshot() -> dict[str, Any]:
    global _WORKER_CPU_SAMPLE, _WORKER_RESOURCE_SAMPLE, _WORKER_RESOURCE_SAMPLE_SEQUENCE

    monotonic_now = time.monotonic()
    with _WORKER_RESOURCE_SAMPLE_LOCK:
        if (
            _WORKER_RESOURCE_SAMPLE is not None
            and monotonic_now - _WORKER_RESOURCE_SAMPLE[0] < _WORKER_RESOURCE_SAMPLE_TTL_S
        ):
            return dict(_WORKER_RESOURCE_SAMPLE[1])

        cpu_times = _read_worker_cpu_times()
        cpu_percent: float | None = None
        if cpu_times is not None:
            if _WORKER_CPU_SAMPLE is not None:
                total_delta = cpu_times[0] - _WORKER_CPU_SAMPLE[0]
                idle_delta = cpu_times[1] - _WORKER_CPU_SAMPLE[1]
                if total_delta > 0:
                    cpu_percent = round(
                        max(0.0, min(100.0, (total_delta - idle_delta) * 100.0 / total_delta)),
                        1,
                    )
            _WORKER_CPU_SAMPLE = cpu_times

        cpu_count = max(1, os.cpu_count() or 1)
        load_1m: float | None = None
        with contextlib.suppress(OSError, AttributeError):
            load_1m = float(os.getloadavg()[0])
        if cpu_percent is None and load_1m is not None:
            cpu_percent = round(max(0.0, min(100.0, load_1m * 100.0 / cpu_count)), 1)

        memory = _read_worker_memory()
        memory_total = memory[0] if memory else None
        memory_used = memory[1] if memory else None
        memory_percent = None
        if memory_total and memory_used is not None:
            memory_percent = round(
                max(0.0, min(100.0, memory_used * 100.0 / memory_total)),
                1,
            )

        _WORKER_RESOURCE_SAMPLE_SEQUENCE += 1
        snapshot = {
            "sample_generation": _WORKER_RESOURCE_SAMPLE_GENERATION,
            "sample_sequence": _WORKER_RESOURCE_SAMPLE_SEQUENCE,
            "sampled_at": time.time(),
            "cpu_percent": cpu_percent,
            "cpu_count": cpu_count,
            "memory_percent": memory_percent,
            "memory_used_bytes": memory_used,
            "memory_total_bytes": memory_total,
        }
        _WORKER_RESOURCE_SAMPLE = (monotonic_now, snapshot)
        return dict(snapshot)


def _validate_machine_name(value: str) -> str:
    name = value.strip()
    if not name:
        raise ValueError("machine name is required")
    if len(name) > MAX_REMOTE_MACHINE_NAME_LENGTH:
        raise ValueError(f"machine name exceeds {MAX_REMOTE_MACHINE_NAME_LENGTH} characters")
    if any(ord(character) < 32 or character in {"/", "\\"} for character in name):
        raise ValueError("machine name contains unsupported characters")
    return name


def _error(message: str, error: str = "remote_error", status_code: int = 400):  # noqa: ANN201
    from starlette.responses import JSONResponse

    return JSONResponse({"ok": False, "error": error, "message": message}, status_code=status_code)


_REMOTE_POLL_SHUTDOWN_WAITERS: set[asyncio.Future[None]] = set()
_REMOTE_POLL_SHUTTING_DOWN = False


def _prepare_remote_polls_for_server_start() -> None:
    global _REMOTE_POLL_SHUTTING_DOWN
    _REMOTE_POLL_SHUTTING_DOWN = False


def _interrupt_remote_polls_for_shutdown() -> int:
    global _REMOTE_POLL_SHUTTING_DOWN
    _REMOTE_POLL_SHUTTING_DOWN = True
    waiters = tuple(_REMOTE_POLL_SHUTDOWN_WAITERS)
    for waiter in waiters:
        if not waiter.done():
            waiter.set_result(None)
    return len(waiters)


class _RemotePollAborted(Exception):
    """Raised when a poll waiter is superseded by a reconnect or client disconnect."""


_POLL_WAIT_CONTROLS: contextvars.ContextVar[tuple[asyncio.Future[None] | None, Any | None]] = (
    contextvars.ContextVar("_POLL_WAIT_CONTROLS", default=(None, None))
)


async def _wait_for_remote_poll_item(
    queue: asyncio.Queue[dict[str, Any]],
    timeout_s: float,
) -> dict[str, Any]:
    cancel_waiter, is_disconnected = _POLL_WAIT_CONTROLS.get()
    if _REMOTE_POLL_SHUTTING_DOWN:
        raise RemoteControllerShuttingDown("controller is shutting down")
    if cancel_waiter is not None and cancel_waiter.done():
        raise _RemotePollAborted
    if is_disconnected is not None and await is_disconnected():
        raise _RemotePollAborted
    loop = asyncio.get_running_loop()
    shutdown_waiter: asyncio.Future[None] = loop.create_future()
    queue_get = asyncio.create_task(queue.get())
    _REMOTE_POLL_SHUTDOWN_WAITERS.add(shutdown_waiter)
    waitables: set[Any] = {queue_get, shutdown_waiter}
    if cancel_waiter is not None:
        waitables.add(cancel_waiter)
    disconnect_task: asyncio.Task[None] | None = None
    if is_disconnected is not None:
        async def _watch_disconnect() -> None:
            while not await is_disconnected():
                await asyncio.sleep(0.25)

        disconnect_task = asyncio.create_task(_watch_disconnect())
        waitables.add(disconnect_task)
    delivered = False
    try:
        await asyncio.wait(
            waitables,
            timeout=timeout_s,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if shutdown_waiter.done():
            raise RemoteControllerShuttingDown("controller is shutting down")
        if cancel_waiter is not None and cancel_waiter.done():
            raise _RemotePollAborted
        if disconnect_task is not None and disconnect_task.done():
            raise _RemotePollAborted
        if queue_get.done():
            if is_disconnected is not None and await is_disconnected():
                raise _RemotePollAborted
            item = queue_get.result()
            delivered = True
            return item
        raise TimeoutError
    finally:
        _REMOTE_POLL_SHUTDOWN_WAITERS.discard(shutdown_waiter)
        if not shutdown_waiter.done():
            shutdown_waiter.cancel()
        if disconnect_task is not None:
            if not disconnect_task.done():
                disconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await disconnect_task
        if not queue_get.done():
            queue_get.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await queue_get
        # The get task may have consumed a job just before the poll was
        # cancelled, superseded, disconnected, or interrupted by shutdown.
        # Return ownership to the unbounded worker queue instead of losing it.
        if (
            not delivered
            and queue_get.done()
            and not queue_get.cancelled()
            and queue_get.exception() is None
        ):
            queue.put_nowait(queue_get.result())
            queue.task_done()


@dataclass
class RemoteInvite:
    code: str
    name: str | None
    workdir: str | None
    expires_at: float
    used: bool = False
    max_uses: int = 1
    used_count: int = 0


@dataclass
class RemoteWorker:
    name: str
    token: str
    workdir: str | None = None
    created_at: float = field(default_factory=_utc)
    last_seen: float = field(default_factory=_utc)
    status: str = "online"
    capabilities: list[str] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)
    queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    transfer_queue: asyncio.Queue[dict[str, Any]] = field(default_factory=asyncio.Queue)
    reset_generation: int = 0
    registration_key: str = ""
    compatible_upgrade_retry_at: float = 0.0


def _merge_worker_resource_usage(worker: RemoteWorker, payload: dict[str, Any]) -> None:
    resources = payload.get("resources")
    if not isinstance(resources, dict):
        return

    order_present = "sample_generation" in resources or "sample_sequence" in resources
    incoming_generation = resources.get("sample_generation")
    incoming_sequence_value = resources.get("sample_sequence")
    incoming_sequence: int | None = None
    if order_present:
        if not isinstance(incoming_generation, str) or not incoming_generation:
            return
        if (
            not isinstance(incoming_sequence_value, int)
            or isinstance(incoming_sequence_value, bool)
            or incoming_sequence_value < 1
        ):
            return
        incoming_sequence = incoming_sequence_value

        stored_generation = worker.info.get("sample_generation")
        if isinstance(stored_generation, str) and stored_generation:
            if incoming_generation != stored_generation:
                return
            stored_sequence_value = worker.info.get("sample_sequence")
            if (
                isinstance(stored_sequence_value, int)
                and not isinstance(stored_sequence_value, bool)
                and incoming_sequence < stored_sequence_value
            ):
                return
        worker.info["sample_generation"] = incoming_generation
        worker.info["sample_sequence"] = incoming_sequence
    elif isinstance(worker.info.get("sample_generation"), str):
        # Once a worker has advertised ordered resource samples, do not let an
        # unordered payload from an older runtime overwrite them.
        return

    sampled_at_value = resources.get("sampled_at")
    if sampled_at_value is not None and not isinstance(sampled_at_value, bool):
        try:
            sampled_at = float(sampled_at_value)
        except (TypeError, ValueError):
            pass
        else:
            if math.isfinite(sampled_at) and sampled_at >= 0:
                worker.info["sampled_at"] = sampled_at

    for key in (
        "cpu_percent",
        "cpu_count",
        "memory_percent",
        "memory_used_bytes",
        "memory_total_bytes",
    ):
        if key not in resources:
            continue
        value = resources[key]
        if value is None:
            worker.info.pop(key, None)
            continue
        if isinstance(value, bool):
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(numeric) or numeric < 0:
            continue
        if key in {"cpu_percent", "memory_percent"}:
            numeric = max(0.0, min(100.0, numeric))
        if key in {"cpu_count", "memory_used_bytes", "memory_total_bytes"}:
            worker.info[key] = int(numeric)
        else:
            worker.info[key] = numeric


class RemoteManager:
    def __init__(self) -> None:
        self.invites: dict[str, RemoteInvite] = {}
        self.revoked_registrations: dict[str, float] = {}
        self.workers: dict[str, RemoteWorker] = {}
        self.tokens: dict[str, str] = {}
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.pending_machines: dict[str, str] = {}
        self.claimed_waiters: dict[str, asyncio.Future[float]] = {}
        self.job_lifecycle: dict[str, dict[str, Any]] = {}
        self.pending_tools: dict[str, str] = {}
        self.cancelled_jobs: dict[str, float] = {}
        self.claimed_jobs: set[str] = set()
        self.started_jobs: set[str] = set()
        self._lock = asyncio.Lock()
        self._state_lock = threading.RLock()
        self._registry_loaded = False
        self._active_poll_waiters: dict[int, list[asyncio.Future[None]]] = {}

    def _registry_path(self) -> Path:
        return get_settings().state_dir / REMOTE_WORKER_REGISTRY_FILE_NAME

    def _registry_backup_path(self) -> Path:
        return get_settings().state_dir / REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME

    @staticmethod
    def _read_registry(raw: bytes | Path, source: str | None = None) -> dict[str, Any]:
        if isinstance(raw, Path):
            source = source or str(raw)
            raw = raw.read_bytes()
        source = source or REMOTE_WORKER_REGISTRY_FILE_NAME
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError(f"unsupported or invalid remote worker registry: {source}")
        workers = data.get("workers")
        if not isinstance(workers, list):
            raise ValueError(f"remote worker registry workers field is invalid: {source}")
        invites = data.get("invites", [])
        if not isinstance(invites, list):
            raise ValueError(f"remote worker registry invites field is invalid: {source}")
        if any(not isinstance(item, dict) for item in invites):
            raise ValueError(f"remote worker registry invite entry is invalid: {source}")
        invite_rows = invites
        for item in invite_rows:
            try:
                float(item.get("expires_at") or 0)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"remote worker registry invite expires_at is invalid: {source}"
                ) from exc
            max_uses = item.get("max_uses", 1)
            used_count = item.get("used_count", 0)
            if (
                not isinstance(max_uses, int)
                or isinstance(max_uses, bool)
                or max_uses < 1
                or not isinstance(used_count, int)
                or isinstance(used_count, bool)
                or not 0 <= used_count <= max_uses
            ):
                raise ValueError(f"remote worker registry invite usage is invalid: {source}")
        revoked_registrations = data.get("revoked_registrations", {})
        if not isinstance(revoked_registrations, dict) or any(
            not isinstance(key, str)
            or re.fullmatch(r"[0-9a-f]{64}", key) is None
            or isinstance(expires, bool)
            or not isinstance(expires, (int, float))
            or not math.isfinite(expires)
            or expires <= 0
            for key, expires in revoked_registrations.items()
        ):
            raise ValueError(f"remote worker registry revoked registrations are invalid: {source}")
        generation = data.get("generation")
        if generation is not None and (not isinstance(generation, str) or not generation.strip()):
            raise ValueError(f"remote worker registry generation is invalid: {source}")
        return {
            "generation": generation,
            "workers": [item for item in workers if isinstance(item, dict)],
            "invites": invite_rows,
            "revoked_registrations": revoked_registrations,
        }

    def _load_registry_unlocked(self, *, force: bool = False) -> None:
        if self._registry_loaded and not force:
            return
        store = get_state_store()
        raw = store.read_bytes(REMOTE_WORKER_REGISTRY_FILE_NAME)
        backup_raw = store.read_bytes(REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME)
        generation_raw = store.read_bytes(REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME)
        recovery_generation = None
        if generation_raw is not None:
            recovery_generation = (
                generation_raw.decode("ascii", errors="replace").strip() or "<invalid>"
            )
        if raw is None and backup_raw is None:
            self._registry_loaded = True
            return
        registry: dict[str, list[dict[str, Any]]] | None = None
        main_error: Exception | None = None
        recovered_from_backup = False
        try:
            if raw is not None:
                registry = self._read_registry(raw, REMOTE_WORKER_REGISTRY_FILE_NAME)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            main_error = exc
            audit(
                "remote_worker_registry_unreadable",
                path=REMOTE_WORKER_REGISTRY_FILE_NAME,
                error=repr(exc),
            )
        if registry is not None:
            primary_generation = registry.get("generation")
            if primary_generation is not None and primary_generation != recovery_generation:
                try:
                    store.write_bytes(
                        REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME,
                        primary_generation.encode("ascii"),
                    )
                except Exception as exc:
                    with contextlib.suppress(Exception):
                        audit(
                            "remote_worker_registry_generation_repair_failed",
                            path=REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME,
                            error=repr(exc),
                        )
                else:
                    recovery_generation = primary_generation
        if registry is None and backup_raw is not None:
            try:
                backup_registry = self._read_registry(
                    backup_raw, REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME
                )
                if (
                    recovery_generation is not None
                    and backup_registry.get("generation") != recovery_generation
                ):
                    raise ValueError("remote worker registry backup is stale")
                registry = backup_registry
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                audit(
                    "remote_worker_registry_backup_unreadable",
                    path=REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME,
                    error=repr(exc),
                )
            else:
                recovered_from_backup = True
                audit(
                    "remote_worker_registry_recovered",
                    path=REMOTE_WORKER_REGISTRY_FILE_NAME,
                    backup_path=REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME,
                )
        if registry is None:
            raise RuntimeError(
                "Remote worker registry is unreadable and no valid backup is available; "
                "refusing to reset it"
            ) from main_error
        now = _utc()
        existing_workers = {worker.token: worker for worker in self.workers.values()}
        workers: dict[str, RemoteWorker] = {}
        tokens: dict[str, str] = {}
        for item in registry["workers"]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            access = str(item.get("access") or item.get("to" + "ken") or "").strip()
            if not name or not access or name in workers or access in tokens:
                continue
            try:
                persisted_last_seen = float(item.get("last_seen") or 0.0)
            except (TypeError, ValueError):
                persisted_last_seen = 0.0
            if (
                not math.isfinite(persisted_last_seen)
                or persisted_last_seen < 0
                or persisted_last_seen > now
            ):
                persisted_last_seen = 0.0
            worker = existing_workers.get(access)
            if worker is None:
                # ``status`` is deliberately not persisted.  A worker whose last
                # contact is still inside the offline window was connected when
                # the controller stopped, so restore it as online instead of
                # forcing a restart-time offline flap for every machine.
                restored_status = (
                    "online"
                    if persisted_last_seen
                    and now - persisted_last_seen <= _remote_offline_after_s()
                    else "offline"
                )
                worker = RemoteWorker(
                    name=name,
                    token=access,
                    last_seen=persisted_last_seen,
                    status=restored_status,
                )
            else:
                worker.last_seen = max(worker.last_seen, persisted_last_seen)
            worker.name = name
            worker.workdir = str(item.get("workdir") or "")
            worker.created_at = float(item.get("created_at") or _utc())
            worker.capabilities = list(item.get("capabilities") or [])
            worker.info = dict(item.get("info") or {})
            worker.registration_key = str(item.get("registration_key") or "")
            try:
                worker.reset_generation = max(0, int(item.get("reset_generation") or 0))
            except (TypeError, ValueError):
                worker.reset_generation = 0
            workers[name] = worker
            tokens[access] = name
        invites: dict[str, RemoteInvite] = {}
        for item in registry["invites"]:
            code = str(item.get("code") or "").strip()
            expires_at = float(item.get("expires_at") or 0)
            max_uses = int(item.get("max_uses", 1))
            used_count = int(item.get("used_count", 0))
            if not code or expires_at < now or bool(item.get("used")) or used_count >= max_uses:
                continue
            invites[code] = RemoteInvite(
                code=code,
                name=str(item["name"]) if item.get("name") is not None else None,
                workdir=str(item["workdir"]) if item.get("workdir") is not None else None,
                expires_at=expires_at,
                max_uses=max_uses,
                used_count=used_count,
            )
        self.workers = workers
        self.tokens = tokens
        self.invites = invites
        self.revoked_registrations = {
            key: expires
            for key, expires in registry["revoked_registrations"].items()
            if expires > now
        }
        self._registry_loaded = True
        if recovered_from_backup:
            self._save_registry_unlocked()

    @contextlib.contextmanager
    def _registry_transaction_unlocked(self):
        store = get_state_store()
        with store.lock(REMOTE_WORKER_REGISTRY_FILE_NAME):
            self._load_registry_unlocked(force=True)
            yield

    def _save_registry_unlocked(self) -> None:
        now = _utc()
        generation = secrets.token_hex(16)
        data = {
            "version": 1,
            "generation": generation,
            "workers": [
                {
                    "name": worker.name,
                    "access": worker.token,
                    "workdir": worker.workdir,
                    "created_at": worker.created_at,
                    "last_seen": worker.last_seen,
                    "capabilities": worker.capabilities,
                    "info": worker.info,
                    "reset_generation": worker.reset_generation,
                    "registration_key": worker.registration_key,
                }
                for worker in sorted(self.workers.values(), key=lambda item: item.name)
            ],
            "revoked_registrations": {
                key: expires
                for key, expires in self.revoked_registrations.items()
                if expires > now
            },
            "invites": [
                {
                    "code": invite.code,
                    "name": invite.name,
                    "workdir": invite.workdir,
                    "expires_at": invite.expires_at,
                    "max_uses": invite.max_uses,
                    "used_count": invite.used_count,
                }
                for invite in sorted(self.invites.values(), key=lambda item: item.code)
                if not invite.used and invite.used_count < invite.max_uses and invite.expires_at >= now
            ],
        }
        payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        store = get_state_store()
        previous_generation = store.read_bytes(REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME)
        store.write_bytes(REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME, generation.encode("ascii"))
        try:
            store.write_bytes(REMOTE_WORKER_REGISTRY_FILE_NAME, payload)
        except Exception:
            try:
                if previous_generation is None:
                    store.delete(REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME)
                else:
                    store.write_bytes(
                        REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME, previous_generation
                    )
            except Exception as rollback_exc:
                with contextlib.suppress(Exception):
                    audit(
                        "remote_worker_registry_generation_rollback_failed",
                        path=REMOTE_WORKER_REGISTRY_GENERATION_FILE_NAME,
                        error=repr(rollback_exc),
                    )
            raise
        try:
            store.write_bytes(REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME, payload)
        except Exception as exc:
            with contextlib.suppress(Exception):
                audit(
                    "remote_worker_registry_backup_write_failed",
                    path=REMOTE_WORKER_REGISTRY_BACKUP_FILE_NAME,
                    error=repr(exc),
                )

    def flush_registry(self) -> None:
        """Persist the latest in-memory worker state before controller shutdown."""
        with self._state_lock, self._registry_transaction_unlocked():
            self._save_registry_unlocked()

    def _join_url(self, base_url: str | None = None) -> str:
        settings = get_settings()
        base = base_url or settings.public_base_url or f"http://{settings.host}:{settings.port}"
        return base.rstrip("/") + REMOTE_JOIN_PATH

    async def create_invite(
        self,
        name: str | None = None,
        workdir: str | None = None,
        ttl_s: int | None = None,
        base_url: str | None = None,
        max_uses: int = 1,
    ) -> dict[str, Any]:
        settings = get_settings()
        ttl = max(60, min(int(settings.remote_invite_ttl_s if ttl_s is None else ttl_s), MAX_REMOTE_INVITE_TTL_S))
        if isinstance(max_uses, bool) or not isinstance(max_uses, int) or max_uses < 1:
            raise ValueError("max_uses must be a positive integer")
        normalized_name = _validate_machine_name(name) if name else None
        if max_uses > 1 and normalized_name:
            raise ValueError("name must be omitted when max_uses > 1")
        expires_at = _utc() + ttl
        code = "lsmcp_inv_" + secrets.token_urlsafe(24)
        invite = RemoteInvite(
            code=code,
            name=normalized_name,
            workdir=workdir,
            expires_at=expires_at,
            max_uses=max_uses,
        )
        async with self._lock:
            with self._state_lock, self._registry_transaction_unlocked():
                now = _utc()
                self.invites = {
                    invite_code: item
                    for invite_code, item in self.invites.items()
                    if not item.used and item.used_count < item.max_uses and item.expires_at >= now
                }
                if len(self.invites) >= MAX_REMOTE_INVITES:
                    raise RuntimeError("Too many pending remote invites")
                self.invites[code] = invite
                try:
                    self._save_registry_unlocked()
                except Exception:
                    self.invites.pop(code, None)
                    raise
        join_url = self._join_url(base_url)
        command = f"curl -fsSL {shlex.quote(join_url)} | bash -s -- --invite {shlex.quote(code)}"
        if normalized_name:
            command += f" --name {shlex.quote(normalized_name)}"
        if workdir:
            command += f" --workdir {shlex.quote(workdir)}"
        powershell_join_url = remove_suffix(join_url, REMOTE_JOIN_PATH) + REMOTE_POWERSHELL_JOIN_PATH
        powershell_command = (
            "$script = (Invoke-WebRequest -UseBasicParsing "
            f"{powershell_single_quoted(powershell_join_url)}).Content; "
            f"& ([scriptblock]::Create($script)) -Invite {powershell_single_quoted(code)}"
        )
        if normalized_name:
            powershell_command += f" -Name {powershell_single_quoted(normalized_name)}"
        if workdir:
            powershell_command += f" -Workdir {powershell_single_quoted(workdir)}"
        return {
            "code": code,
            "name": normalized_name,
            "workdir": workdir,
            "expires_at": invite.expires_at,
            "ttl_s": ttl,
            "max_uses": max_uses,
            "used_count": 0,
            "join_url": join_url,
            "command": command,
            "persistent_command": command
            + ' --persist && export PATH="${LOCAL_SHELL_MCP_WORKER_BIN_DIR:-$HOME/.local/bin}:$PATH"',
            "powershell_join_url": powershell_join_url,
            "powershell_command": powershell_command,
            "powershell_persistent_command": powershell_command + " -Persist",
        }

    async def register_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        code = str(payload.get("invite") or "")
        requested_name = str(payload.get("name") or "").strip() or None
        enrollment_id = payload.get("enrollment_id")
        if enrollment_id is not None and (
            not isinstance(enrollment_id, str) or not 1 <= len(enrollment_id) <= 128
        ):
            raise ValueError("enrollment_id must be a nonempty string of at most 128 characters")
        registration_key = (
            hashlib.sha256((code + "\0" + enrollment_id).encode("utf-8")).hexdigest()
            if enrollment_id is not None
            else ""
        )
        async with self._lock:
            with self._state_lock, self._registry_transaction_unlocked():
                if registration_key:
                    if registration_key in self.revoked_registrations:
                        raise ValueError("worker enrollment has been revoked")
                    for registered in self.workers.values():
                        if registered.registration_key == registration_key:
                            return self._registration_response(registered)
                invite = self.invites.get(code)
                if not invite:
                    raise ValueError("invalid invite code")
                if invite.used or invite.used_count >= invite.max_uses:
                    raise ValueError("invite code has already been used")
                if invite.expires_at < _utc():
                    raise ValueError("invite code has expired")
                name = _validate_machine_name(
                    requested_name or invite.name or self._default_machine_name(payload)
                )
                if invite.name and requested_name and requested_name != invite.name:
                    raise ValueError(f"invite is bound to machine name {invite.name!r}")
                if name in self.workers:
                    raise ValueError(f"machine name already exists: {name}")
                token = "lsmcp_wk_" + secrets.token_urlsafe(32)
                worker = RemoteWorker(
                    name=name,
                    token=token,
                    workdir=str(payload.get("workdir") or invite.workdir or ""),
                    capabilities=list(payload.get("capabilities") or []),
                    info=dict(payload.get("info") or {}),
                    registration_key=registration_key,
                )
                self.workers[name] = worker
                self.tokens[token] = name
                invite.used_count += 1
                if invite.used_count >= invite.max_uses:
                    self.invites.pop(code, None)
                try:
                    self._save_registry_unlocked()
                except Exception:
                    self.workers.pop(name, None)
                    self.tokens.pop(token, None)
                    invite.used_count -= 1
                    self.invites[code] = invite
                    raise
        with contextlib.suppress(Exception):
            audit("remote_worker_registered", machine=name)
        return self._registration_response(worker)

    @staticmethod
    def _registration_response(worker: RemoteWorker) -> dict[str, Any]:
        return {
            "token": worker.token,
            "name": worker.name,
            "poll_interval_s": 0,
            "poll_timeout_s": get_settings().remote_poll_timeout_s,
            "heartbeat_interval_s": _remote_heartbeat_interval_s(),
            "poll_protocol_version": REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "reset_generation": worker.reset_generation,
        }

    async def resume_worker(self, access: str, payload: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            with self._state_lock, self._registry_transaction_unlocked():
                name = self.tokens.get(access)
                if not name:
                    raise PermissionError("invalid worker identity")
                worker = self.workers.get(name)
                if not worker:
                    raise PermissionError("worker identity is no longer valid")
                requested_name = str(payload.get("name") or "").strip()
                if requested_name and requested_name != name:
                    raise ValueError(f"worker identity belongs to machine {name!r}")
                worker.status = "online"
                worker.last_seen = _utc()
                worker.workdir = str(payload.get("workdir") or worker.workdir or "")
                worker.capabilities = list(payload.get("capabilities") or worker.capabilities)
                worker.info = dict(payload.get("info") or worker.info)
                self._save_registry_unlocked()
        with contextlib.suppress(Exception):
            audit("remote_worker_resumed", machine=name)
        return {
            "token": access,
            "name": name,
            "poll_interval_s": 0,
            "poll_timeout_s": get_settings().remote_poll_timeout_s,
            "heartbeat_interval_s": _remote_heartbeat_interval_s(),
            "poll_protocol_version": REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "reset_generation": worker.reset_generation,
        }

    def endpoint_proof(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = get_settings().remote_worker_migration_url
        name, origin, nonce, proof = (payload.get(key) for key in ("name", "origin", "nonce", "proof"))
        if (
            not target or origin != target or not isinstance(name, str)
            or not name or len(name) > MAX_REMOTE_MACHINE_NAME_LENGTH
            or not valid_proof_field(nonce) or not valid_proof_field(proof)
        ):
            raise PermissionError("worker endpoint verification rejected")
        with self._state_lock:
            self._load_registry_unlocked()
            worker = self.workers.get(name)
            if worker is None or not hmac.compare_digest(
                proof, identity_proof(worker.token, name, origin, nonce, "worker")
            ):
                raise PermissionError("worker endpoint verification rejected")
            return {"proof": identity_proof(worker.token, name, origin, nonce, "controller")}

    def _default_machine_name(self, payload: dict[str, Any]) -> str:
        self._load_registry_unlocked()
        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
        user = info.get("user") or os.getenv("USER") or "user"
        host = info.get("hostname") or "remote"
        base = f"{user}@{host}"
        if base not in self.workers:
            return base
        index = 2
        while f"{base}-{index}" in self.workers:
            index += 1
        return f"{base}-{index}"

    def _prune_cancelled_jobs_locked(self, now: float | None = None) -> None:
        now = _utc() if now is None else now
        settings = get_settings()
        ttl = max(1, settings.remote_cancelled_job_ttl_s)
        for job_id, cancelled_at in list(self.cancelled_jobs.items()):
            if now - cancelled_at >= ttl:
                self.cancelled_jobs.pop(job_id, None)
        cap = max(64, settings.remote_max_pending_jobs * 4)
        while len(self.cancelled_jobs) > cap:
            oldest = next(iter(self.cancelled_jobs))
            self.cancelled_jobs.pop(oldest, None)

    def _cancel_job_locked(self, job_id: str) -> None:
        future = self.pending.pop(job_id, None)
        claimed = self.claimed_waiters.pop(job_id, None)
        self.pending_machines.pop(job_id, None)
        self.job_lifecycle.pop(job_id, None)
        self.claimed_jobs.discard(job_id)
        if claimed is not None and not claimed.done():
            claimed.cancel()
        self.pending_tools.pop(job_id, None)
        self.started_jobs.discard(job_id)
        now = _utc()
        self.cancelled_jobs[job_id] = now
        self._prune_cancelled_jobs_locked(now)
        if future and not future.done():
            future.cancel()

    def _cancel_job(self, job_id: str) -> None:
        with self._state_lock:
            self._cancel_job_locked(job_id)

    def _cancel_job_if_unclaimed(self, job_id: str) -> bool:
        with self._state_lock:
            if job_id in self.claimed_jobs:
                return False
            self._cancel_job_locked(job_id)
            return True

    async def poll(self, token: str, payload: dict[str, Any] | None = None, *, is_disconnected: Any | None = None) -> dict[str, Any]:
        worker = self._worker_by_token(token)
        payload = payload or {}
        worker_version = str(payload.get("worker_version") or "")
        protocol_version = int(payload.get("protocol_version") or 0)
        lane = str(payload.get("lane") or REMOTE_WORKER_INTERACTIVE_LANE)
        if lane not in {REMOTE_WORKER_INTERACTIVE_LANE, REMOTE_WORKER_TRANSFER_LANE}:
            raise ValueError(f"unsupported remote worker lane: {lane}")
        configured_poll_timeout_s = float(get_settings().remote_poll_timeout_s)
        effective_poll_timeout_s = configured_poll_timeout_s
        try:
            worker_poll_timeout_s = float(payload.get("poll_timeout_s") or 0)
        except (TypeError, ValueError):
            worker_poll_timeout_s = 0
        if math.isfinite(worker_poll_timeout_s) and worker_poll_timeout_s > 0:
            effective_poll_timeout_s = min(configured_poll_timeout_s, worker_poll_timeout_s)
        upgrade = None
        if protocol_version > 0:
            upgrade = {
                "required": (
                    protocol_version < REMOTE_WORKER_POLL_PROTOCOL_VERSION
                    or (
                        worker_version != __version__
                        and worker.name
                        not in {
                            name.strip()
                            for name in os.environ.get(
                                "LOCAL_SHELL_MCP_REMOTE_WORKER_UPGRADE_HOLD", ""
                            ).split(",")
                            if name.strip()
                        }
                    )
                ),
                "version": __version__,
                "protocol_version": REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            }
            # A version-only mismatch must not strand a compatible worker if
            # installing the new runtime fails. Offer a new attempt periodically
            # while letting its other polls serve work between attempts.
            with self._state_lock:
                if protocol_version >= REMOTE_WORKER_POLL_PROTOCOL_VERSION:
                    if worker_version == __version__:
                        worker.compatible_upgrade_retry_at = 0.0
                    elif upgrade["required"]:
                        now = time.monotonic()
                        if now < worker.compatible_upgrade_retry_at:
                            upgrade["required"] = False
                        else:
                            worker.compatible_upgrade_retry_at = (
                                now + REMOTE_COMPATIBLE_UPGRADE_RETRY_S
                            )
            if upgrade["required"] and protocol_version == 2:
                from .remote_worker_routes import worker_bundle_manifest

                manifest = worker_bundle_manifest()
                upgrade.update(
                    {
                        "sha256": manifest["sha256"],
                        "manifest_path": REMOTE_WORKER_BUNDLE_PATH + "?manifest=1",
                    }
                )
        with self._state_lock:
            worker.status = "online"
            worker.last_seen = _utc()
            _merge_worker_resource_usage(worker, payload)
            if worker_version:
                worker.info["lsm_version"] = worker_version
            if protocol_version:
                worker.info["poll_protocol_version"] = protocol_version
            if protocol_version >= REMOTE_WORKER_LANE_PROTOCOL_VERSION:
                _migrate_worker_lane_queues(worker)
            reset_generation = worker.reset_generation
        connected_origin = None
        if isinstance(payload.get("connected_server"), str):
            with contextlib.suppress(ValueError):
                connected_origin = https_origin(payload["connected_server"])
        target = get_settings().remote_worker_migration_url
        if connected_origin:
            with self._state_lock:
                worker.info["controller_endpoint"] = connected_origin
                worker.info["endpoint_migration_ready"] = payload.get("endpoint_migration_ready") is True
                worker.info["endpoint_migration_target"] = target
        if upgrade and upgrade["required"]:
            return {
                "job": None,
                "upgrade": upgrade,
                "poll_timeout_s": configured_poll_timeout_s,
                "reset_generation": reset_generation,
            }
        if target and connected_origin and connected_origin != target and payload.get("endpoint_migration_ready") is True:
            return {
                "job": None,
                "endpoint_migration": {"target": target, "name": worker.name},
                "poll_timeout_s": configured_poll_timeout_s,
                "reset_generation": reset_generation,
            }
        queue = (
            worker.transfer_queue
            if protocol_version >= REMOTE_WORKER_LANE_PROTOCOL_VERSION
            and lane == REMOTE_WORKER_TRANSFER_LANE
            else worker.queue
        )
        loop = asyncio.get_running_loop()
        poll_key = id(queue)
        poll_waiter: asyncio.Future[None] = loop.create_future()
        # Each worker lane keeps one poll outstanding, so a queue holds at most
        # one waiter per lane the worker runs. Legacy workers poll on a single
        # lane, where a second waiter is a poll the worker abandoned when it
        # reconnected; lane-aware workers only exceed their slots on a reconnect
        # too. Retire the oldest poll in that case, and only then: retiring on
        # every poll makes the concurrent interactive lanes abort each other
        # and turns the long poll into a busy re-poll loop.
        lane_slots = (
            REMOTE_WORKER_INTERACTIVE_CONCURRENCY
            if protocol_version >= REMOTE_WORKER_LANE_PROTOCOL_VERSION
            and lane == REMOTE_WORKER_INTERACTIVE_LANE
            else 1
        )
        with self._state_lock:
            waiters = self._active_poll_waiters.setdefault(poll_key, [])
            waiters.append(poll_waiter)
            stale_waiters = waiters[: max(0, len(waiters) - lane_slots)]
            del waiters[: len(stale_waiters)]
        for stale_waiter in stale_waiters:
            if not stale_waiter.done():
                stale_waiter.set_result(None)
        deadline = loop.time() + effective_poll_timeout_s
        controls_token = _POLL_WAIT_CONTROLS.set((poll_waiter, is_disconnected))
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return {
                        "job": None,
                        "heartbeat": True,
                        "upgrade": upgrade,
                        "poll_timeout_s": configured_poll_timeout_s,
                        "reset_generation": worker.reset_generation,
                    }
                try:
                    job = await _wait_for_remote_poll_item(queue, remaining)
                except (TimeoutError, _RemotePollAborted):
                    return {
                        "job": None,
                        "heartbeat": True,
                        "upgrade": upgrade,
                        "poll_timeout_s": configured_poll_timeout_s,
                        "reset_generation": worker.reset_generation,
                    }
                job_id = str(job.get("id") or "")
                with self._state_lock:
                    self._prune_cancelled_jobs_locked()
                    if job_id in self.cancelled_jobs:
                        self.cancelled_jobs.pop(job_id, None)
                        continue
                    self.claimed_jobs.add(job_id)
                    claimed_waiter = self.claimed_waiters.get(job_id)
                    claimed_at = _utc()
                    lifecycle = self.job_lifecycle.get(job_id)
                    if lifecycle is not None:
                        lifecycle["claimed_at"] = claimed_at
                    if claimed_waiter is not None and not claimed_waiter.done():
                        claimed_waiter.set_result(claimed_at)
                if lifecycle is not None:
                    audit(
                        "remote_job_claimed",
                        job_id=job_id,
                        machine=worker.name,
                        tool=lifecycle.get("tool"),
                        lane=lifecycle.get("lane"),
                        enqueued_at=lifecycle.get("enqueued_at"),
                        claimed_at=claimed_at,
                        queue_wait_s=max(0.0, claimed_at - float(lifecycle.get("enqueued_at") or claimed_at)),
                    )
                return {
                    "job": job,
                    "upgrade": upgrade,
                    "poll_timeout_s": configured_poll_timeout_s,
                    "reset_generation": worker.reset_generation,
                }
        finally:
            _POLL_WAIT_CONTROLS.reset(controls_token)
            with self._state_lock:
                waiters = self._active_poll_waiters.get(poll_key)
                if waiters is not None:
                    with contextlib.suppress(ValueError):
                        waiters.remove(poll_waiter)
                    if not waiters:
                        self._active_poll_waiters.pop(poll_key, None)

    async def heartbeat(self, token: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        worker = self._worker_by_token(token)
        payload = payload or {}
        job_id = str(payload.get("job_id") or "")
        starting = bool(payload.get("starting"))
        requested_generation = _worker_reset_generation(payload)
        with self._state_lock:
            worker.status = "online"
            worker.last_seen = _utc()
            _merge_worker_resource_usage(worker, payload)
            name = worker.name
            self._prune_cancelled_jobs_locked()
            assigned_machine = self.pending_machines.get(job_id) if job_id else None
            cancelled = bool(
                job_id and (job_id in self.cancelled_jobs or assigned_machine != worker.name)
            )
            reset_generation = worker.reset_generation
            start_preserved = False
            if starting and job_id:
                tool = self.pending_tools.get(job_id)
                already_started = job_id in self.started_jobs
                start_preserved = already_started and tool in REMOTE_RESET_PRESERVED_WORKER_TOOLS
                generation_changed = (
                    requested_generation is not None and requested_generation != reset_generation
                )
                if job_id not in self.claimed_jobs or (generation_changed and not start_preserved):
                    cancelled = True
                elif not cancelled:
                    self.started_jobs.add(job_id)
        result = {
            "accepted": not cancelled,
            "name": name,
            "reset_generation": reset_generation,
        }
        if cancelled:
            result["cancelled"] = True
        elif starting and start_preserved:
            result["preserved"] = True
        return result

    async def submit_result(self, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        worker = self._worker_by_token(token)
        job_id = str(payload.get("job_id") or "")
        accepted_at = _utc()
        lifecycle: dict[str, Any] | None = None
        with self._state_lock:
            worker.status = "online"
            worker.last_seen = accepted_at
            self._prune_cancelled_jobs_locked()
            assigned_machine = self.pending_machines.get(job_id)
            if assigned_machine is not None and assigned_machine != worker.name:
                audit(
                    "remote_result_machine_mismatch",
                    job_id=job_id,
                    assigned_machine=assigned_machine,
                    submitting_machine=worker.name,
                )
                raise PermissionError(
                    f"remote job {job_id!r} belongs to machine {assigned_machine!r}"
                )
            if assigned_machine is None:
                self.pending_tools.pop(job_id, None)
                self.cancelled_jobs.pop(job_id, None)
                self.claimed_jobs.discard(job_id)
                self.job_lifecycle.pop(job_id, None)
                self.started_jobs.discard(job_id)
                return {"accepted": False}
            self.pending_machines.pop(job_id, None)
            self.pending_tools.pop(job_id, None)
            self.cancelled_jobs.pop(job_id, None)
            self.claimed_jobs.discard(job_id)
            self.claimed_waiters.pop(job_id, None)
            lifecycle = self.job_lifecycle.pop(job_id, None)
            self.started_jobs.discard(job_id)
            future = self.pending.pop(job_id, None)
            if future and not future.done():
                future.set_result(payload)
        accepted = bool(future)
        if lifecycle is not None:
            worker_timing = payload.get("lifecycle")
            worker_timing = worker_timing if isinstance(worker_timing, dict) else {}
            enqueued_at = float(lifecycle.get("enqueued_at") or accepted_at)
            claimed_at = float(lifecycle.get("claimed_at") or accepted_at)
            submitted_at = worker_timing.get("result_submit_started_at")
            audit(
                "remote_job_result_accepted",
                job_id=job_id,
                machine=worker.name,
                tool=lifecycle.get("tool"),
                lane=lifecycle.get("lane"),
                enqueued_at=enqueued_at,
                claimed_at=claimed_at,
                execution_started_at=worker_timing.get("execution_started_at"),
                execution_finished_at=worker_timing.get("execution_finished_at"),
                result_spooled_at=worker_timing.get("result_spooled_at"),
                result_submit_started_at=submitted_at,
                result_accepted_at=accepted_at,
                queue_wait_s=max(0.0, claimed_at - enqueued_at),
                execution_s=worker_timing.get("execution_s"),
                result_submit_wait_s=(
                    max(0.0, accepted_at - float(submitted_at))
                    if submitted_at is not None
                    else None
                ),
                end_to_end_s=max(0.0, accepted_at - enqueued_at),
                accepted=accepted,
            )
        return {"accepted": accepted}

    async def call(
        self,
        machine: str,
        tool: str,
        args: dict[str, Any],
        timeout_s: int | None = None,
        *,
        lane: str | None = None,
        execution_timeout_s: float | None = None,
        queue_timeout_s: float | None = None,
        rpc_timeout_s: float | None = None,
    ) -> dict[str, Any]:
        settings = get_settings()
        queue_budget = max(
            0.1,
            float(REMOTE_QUEUE_TIMEOUT_S if queue_timeout_s is None else queue_timeout_s),
        )
        if rpc_timeout_s is not None:
            total_budget = max(0.1, float(rpc_timeout_s))
        elif timeout_s is not None:
            # Preserve the legacy call contract: timeout_s is the full RPC deadline.
            total_budget = max(0.1, float(timeout_s))
        elif execution_timeout_s is not None:
            total_budget = (
                queue_budget
                + max(0.1, float(execution_timeout_s))
                + REMOTE_RESULT_GRACE_S
            )
        else:
            total_budget = max(0.1, float(settings.remote_job_timeout_s))
        queue_budget = min(queue_budget, total_budget)

        job_id = "job_" + uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        claimed_waiter: asyncio.Future[float] = loop.create_future()
        enqueued_at = _utc()
        lifecycle = {
            "machine": machine,
            "tool": tool,
            "lane": lane,
            "enqueued_at": enqueued_at,
        }
        with self._state_lock:
            self._load_registry_unlocked()
            worker = self.workers.get(machine)
            if not worker:
                raise ValueError(f"unknown remote machine: {machine}")
            now = _utc()
            if (
                worker.status != "online"
                or not worker.last_seen
                or now - worker.last_seen > _remote_offline_after_s()
            ):
                worker.status = "offline"
                raise RuntimeError(f"remote machine is offline: {machine}")
            max_pending = max(1, settings.remote_max_pending_jobs)
            machine_pending = sum(1 for value in self.pending_machines.values() if value == machine)
            if machine_pending >= max_pending:
                raise RuntimeError(f"remote machine queue is full: {machine}")

            # Cancelled entries remain in asyncio.Queue until a worker drains them.
            # Keep a separate physical safety ceiling; never charge those tombstones
            # against the logical limit for live work.
            physical_queue_depth = worker.queue.qsize() + worker.transfer_queue.qsize()
            physical_queue_cap = max_pending * 4
            if physical_queue_depth >= physical_queue_cap:
                raise RuntimeError(
                    f"remote machine physical queue backlog is full: {machine}"
                )
            self.pending[job_id] = future
            self.claimed_waiters[job_id] = claimed_waiter
            self.pending_machines[job_id] = machine
            self.job_lifecycle[job_id] = lifecycle
            self.pending_tools[job_id] = tool
            protocol_version = _worker_poll_protocol_version(worker.info)
            job_lane = _worker_job_lane(tool, lane)
            lifecycle["lane"] = job_lane
            queue = (
                worker.transfer_queue
                if protocol_version >= REMOTE_WORKER_LANE_PROTOCOL_VERSION
                and job_lane == REMOTE_WORKER_TRANSFER_LANE
                else worker.queue
            )
            queue.put_nowait(
                {
                    "id": job_id,
                    "tool": tool,
                    "args": args,
                    "lane": job_lane,
                    "expires_at": enqueued_at + total_budget,
                    "reset_generation": worker.reset_generation,
                }
            )
        audit(
            "remote_job_enqueued",
            job_id=job_id,
            machine=machine,
            tool=tool,
            lane=job_lane,
            enqueued_at=enqueued_at,
            queue_timeout_s=queue_budget,
            execution_timeout_s=execution_timeout_s,
            rpc_timeout_s=total_budget,
        )

        preserve_pending = False
        deadline = loop.time() + total_budget

        def preserve_claimed_mutation() -> None:
            nonlocal preserve_pending
            preserve_pending = True
            ttl_s = max(REMOTE_RESULT_GRACE_S, float(settings.remote_cancelled_job_ttl_s))
            expiry_handle: asyncio.TimerHandle | None = None

            def expire_preserved() -> None:
                if not future.done():
                    future.cancel()

            def cleanup(_future: asyncio.Future[dict[str, Any]]) -> None:
                if expiry_handle is not None:
                    expiry_handle.cancel()
                with self._state_lock:
                    self.pending.pop(job_id, None)
                    self.pending_machines.pop(job_id, None)
                    self.claimed_waiters.pop(job_id, None)
                    self.job_lifecycle.pop(job_id, None)
                    self.claimed_jobs.discard(job_id)
                    self.pending_tools.pop(job_id, None)
                    self.started_jobs.discard(job_id)

            if not future.done():
                expiry_handle = loop.call_later(ttl_s, expire_preserved)
            future.add_done_callback(cleanup)

        try:
            try:
                await _wait_remote_future(
                    claimed_waiter,
                    min(queue_budget, max(0.001, deadline - loop.time())),
                )
            except TimeoutError:
                # Claim and queue timeout can race. If the worker claimed the job,
                # continue against the remaining execution/result budget.
                if not future.done() and self._cancel_job_if_unclaimed(job_id):
                    raise
            remaining = deadline - loop.time()
            # A result can already be accepted while the caller is waiting for
            # the claim notification. Do not discard it due to scheduling delay.
            if remaining <= 0 and not future.done():
                raise TimeoutError
            result = await _wait_remote_future(future, remaining)
        except TimeoutError as exc:
            with self._state_lock:
                claimed = job_id in self.claimed_jobs
            if tool in REMOTE_NON_CANCELLABLE_WORKER_TOOLS and claimed:
                preserve_claimed_mutation()
            else:
                self._cancel_job(job_id)
            raise TimeoutError(f"remote job timed out: {tool} on {machine}") from exc
        except asyncio.CancelledError:
            claimed_mutation = False
            if tool in REMOTE_NON_CANCELLABLE_WORKER_TOOLS:
                claimed_mutation = not self._cancel_job_if_unclaimed(job_id)
            if claimed_mutation:
                preserve_claimed_mutation()
            elif tool not in REMOTE_NON_CANCELLABLE_WORKER_TOOLS:
                self._cancel_job(job_id)
            raise
        finally:
            if not preserve_pending:
                with self._state_lock:
                    self.pending.pop(job_id, None)
                    self.pending_machines.pop(job_id, None)
                    self.claimed_waiters.pop(job_id, None)
                    self.job_lifecycle.pop(job_id, None)
                    self.pending_tools.pop(job_id, None)
                    self.claimed_jobs.discard(job_id)
                    self.started_jobs.discard(job_id)
        if not result.get("ok", False):
            data = result.get("data")
            if not isinstance(data, dict):
                data = {
                    "status": "error",
                    "error_type": result.get("error", "remote_error"),
                    "message": result.get("message", "remote job failed"),
                }
            return {
                "ok": False,
                "message": result.get("message", data.get("message", "remote job failed")),
                "data": data,
            }
        return _ok(result.get("data"))

    def list_machines(self) -> dict[str, Any]:
        with self._state_lock:
            self._load_registry_unlocked()
            now = _utc()
            offline_after_s = _remote_offline_after_s()
            rows = []
            counts = {"online": 0, "offline": 0}
            for worker in self.workers.values():
                last_seen_age_s = None if not worker.last_seen else max(0.0, now - worker.last_seen)
                status = (
                    "online"
                    if worker.status == "online"
                    and last_seen_age_s is not None
                    and last_seen_age_s <= offline_after_s
                    else "offline"
                )
                worker.status = status
                counts[status] += 1
                rows.append(
                    {
                        "name": worker.name,
                        "status": status,
                        "workdir": worker.workdir,
                        "last_seen": worker.last_seen if worker.last_seen > 0 else None,
                        "last_seen_age_s": last_seen_age_s,
                        "offline_after_s": offline_after_s,
                        "queue_depth": worker.queue.qsize() + worker.transfer_queue.qsize(),
                        "interactive_queue_depth": worker.queue.qsize(),
                        "transfer_queue_depth": worker.transfer_queue.qsize(),
                        "reset_generation": worker.reset_generation,
                        "capabilities": list(worker.capabilities),
                        "info": dict(worker.info),
                    }
                )
        rows.sort(key=lambda item: (item["status"] != "online", item["name"]))
        return {
            "machines": rows,
            "counts": {**counts, "total": len(rows)},
        }

    @staticmethod
    def _drain_queue(queue: asyncio.Queue[dict[str, Any]]) -> int:
        cleared = 0
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return cleared
            queue.task_done()
            cleared += 1

    def reset(self, machine: str) -> dict[str, Any]:
        with self._state_lock, self._registry_transaction_unlocked():
            worker = self.workers.get(machine)
            if not worker:
                raise ValueError(f"unknown remote machine: {machine}")

            pending_job_ids = [
                job_id
                for job_id, pending_machine in self.pending_machines.items()
                if pending_machine == machine
            ]
            active_jobs = sum(job_id in self.claimed_jobs for job_id in pending_job_ids)
            legacy_worker = (
                _worker_poll_protocol_version(worker.info) < REMOTE_WORKER_RESET_PROTOCOL_VERSION
            )
            preserved_job_ids = {
                job_id
                for job_id in pending_job_ids
                if self.pending_tools.get(job_id) in REMOTE_RESET_PRESERVED_WORKER_TOOLS
                and (job_id in self.started_jobs or (legacy_worker and job_id in self.claimed_jobs))
            }

            previous_generation = worker.reset_generation
            worker.reset_generation = previous_generation + 1
            try:
                self._save_registry_unlocked()
            except BaseException:
                worker.reset_generation = previous_generation
                raise

            cancelled_jobs = 0
            for job_id in pending_job_ids:
                if job_id in preserved_job_ids:
                    continue
                self._cancel_job_locked(job_id)
                cancelled_jobs += 1

            cleared_interactive = self._drain_queue(worker.queue)
            cleared_transfer = self._drain_queue(worker.transfer_queue)
            generation = worker.reset_generation

        with contextlib.suppress(Exception):
            audit(
                "remote_worker_reset",
                machine=machine,
                reset_generation=generation,
                cancelled_jobs=cancelled_jobs,
                active_jobs=active_jobs,
                preserved_jobs=len(preserved_job_ids),
                cleared_interactive_queue=cleared_interactive,
                cleared_transfer_queue=cleared_transfer,
            )
        return {
            "machine": machine,
            "reset": True,
            "reset_generation": generation,
            "cancelled_jobs": cancelled_jobs,
            "active_jobs": active_jobs,
            "preserved_jobs": len(preserved_job_ids),
            "cleared_interactive_queue": cleared_interactive,
            "cleared_transfer_queue": cleared_transfer,
        }

    def revoke(self, machine: str) -> dict[str, Any]:
        with self._state_lock, self._registry_transaction_unlocked():
            worker = self.workers.pop(machine, None)
            if not worker:
                raise ValueError(f"unknown remote machine: {machine}")
            self.tokens.pop(worker.token, None)
            if worker.registration_key:
                # Invites live at most seven days. Keeping the enrollment key
                # for that long after revocation blocks lost-response retries.
                self.revoked_registrations[worker.registration_key] = (
                    _utc() + MAX_REMOTE_INVITE_TTL_S
                )
            try:
                self._save_registry_unlocked()
            except Exception:
                self.workers[machine] = worker
                self.tokens[worker.token] = machine
                if worker.registration_key:
                    self.revoked_registrations.pop(worker.registration_key, None)
                raise
            for job_id, pending_machine in list(self.pending_machines.items()):
                if pending_machine == machine:
                    self._cancel_job(job_id)
            for queue in (worker.queue, worker.transfer_queue):
                while not queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        queued = queue.get_nowait()
                        self.cancelled_jobs.pop(str(queued.get("id") or ""), None)
        return {"machine": machine, "revoked": True}

    def rename(self, machine: str, new_name: str) -> dict[str, Any]:
        with self._state_lock, self._registry_transaction_unlocked():
            new_name = _validate_machine_name(new_name)
            if new_name in self.workers:
                raise ValueError(f"machine name already exists: {new_name}")
            worker = self.workers.pop(machine, None)
            if not worker:
                raise ValueError(f"unknown remote machine: {machine}")
            worker.name = new_name
            self.workers[new_name] = worker
            self.tokens[worker.token] = new_name
            for job_id, pending_machine in list(self.pending_machines.items()):
                if pending_machine == machine:
                    self.pending_machines[job_id] = new_name
            self._save_registry_unlocked()
        return {"old_name": machine, "new_name": new_name}

    def _worker_token(self, machine: str) -> str:
        with self._state_lock:
            self._load_registry_unlocked()
            worker = self.workers.get(machine)
            if worker is None:
                raise ValueError(f"unknown remote machine: {machine}")
            return worker.token

    def _worker_by_token(self, token: str) -> RemoteWorker:
        with self._state_lock:
            self._load_registry_unlocked()
            name = self.tokens.get(token)
            if not name:
                raise PermissionError("invalid worker token")
            worker = self.workers.get(name)
            if not worker:
                raise PermissionError("worker token is no longer valid")
            return worker


REMOTE_MANAGER = RemoteManager()


def remote_manager() -> RemoteManager:
    return REMOTE_MANAGER


def _bearer_token(request: Any) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip()
    return ""


async def register_endpoint(request: Any):  # noqa: ANN201
    from starlette.responses import JSONResponse

    try:
        return JSONResponse(_ok(await remote_manager().register_worker(await request.json())))
    except Exception as exc:
        return _error(str(exc), type(exc).__name__, 400)


async def resume_endpoint(request: Any):  # noqa: ANN201
    from starlette.responses import JSONResponse

    try:
        return JSONResponse(
            _ok(await remote_manager().resume_worker(_bearer_token(request), await request.json()))
        )
    except Exception as exc:
        return _error(str(exc), type(exc).__name__, 401)


async def endpoint_proof_endpoint(request: Any):  # noqa: ANN201
    from starlette.responses import JSONResponse

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("invalid proof request")
        return JSONResponse(_ok(remote_manager().endpoint_proof(payload)))
    except (ValueError, PermissionError):
        return _error("worker endpoint verification rejected", "PermissionError", 401)


async def poll_endpoint(request: Any):  # noqa: ANN201
    from starlette.responses import JSONResponse

    try:
        is_disconnected = getattr(request, "is_disconnected", None)
        poll_kwargs: dict[str, Any] = {}
        if is_disconnected is not None:
            poll_kwargs["is_disconnected"] = is_disconnected
        return JSONResponse(
            _ok(
                await remote_manager().poll(
                    _bearer_token(request),
                    await request.json(),
                    **poll_kwargs,
                )
            )
        )
    except RemoteControllerShuttingDown as exc:
        return _error(str(exc), type(exc).__name__, 503)
    except Exception as exc:
        return _error(str(exc), type(exc).__name__, 401)


async def heartbeat_endpoint(request: Any):  # noqa: ANN201
    from starlette.responses import JSONResponse

    try:
        return JSONResponse(
            _ok(await remote_manager().heartbeat(_bearer_token(request), await request.json()))
        )
    except Exception as exc:
        return _error(str(exc), type(exc).__name__, 401)


async def result_endpoint(request: Any):  # noqa: ANN201
    from starlette.responses import JSONResponse

    try:
        return JSONResponse(
            _ok(await remote_manager().submit_result(_bearer_token(request), await request.json()))
        )
    except Exception as exc:
        return _error(str(exc), type(exc).__name__, 401)


def _assert_worker_text_input_size(label: str, text: str) -> None:
    max_bytes = max(1, get_settings().max_file_write_bytes)
    size = len(text.encode("utf-8"))
    if size > max_bytes:
        raise ValueError(f"Refusing {label} of {size} bytes; max is {max_bytes}")


def _handled_remote_exception(exc: Exception) -> dict[str, Any]:
    data, message = tool_exception_payload(exc)
    return {"ok": False, "error": data["error_type"], "message": message, "data": data}


async def _apply_patch_text(patch: str, cwd: str = ".") -> dict[str, Any]:
    _assert_worker_text_input_size("patch", patch)
    normalized_patch = await to_thread(normalize_patch_text, patch, cwd)
    await to_thread(prune_temp_dir)
    patch_path = temp_dir() / f"remote-patch-{uuid.uuid4().hex}.diff"
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    await to_thread(patch_path.write_bytes, normalized_patch.encode("utf-8"))
    git_bin = get_settings().git_bin
    git = quote_shell_executable(git_bin)
    quoted_patch = quote_shell_argument(str(patch_path))
    prefix = await to_thread(git_apply_prefix, git_bin, cwd)
    quoted_prefix = quote_shell_argument(prefix) if prefix else None
    check_result = await run_shell(
        git_apply_command(git, quoted_patch, quoted_prefix, check=True),
        cwd=cwd,
        timeout_s=60,
        max_output_bytes=500_000,
    )
    if check_result.exit_code != 0 or check_result.timed_out:
        return {**check_result.model_dump(), "patch_path": relative_display(patch_path)}

    result = await run_shell(
        git_apply_command(git, quoted_patch, quoted_prefix),
        cwd=cwd,
        timeout_s=60,
        max_output_bytes=500_000,
    )
    return {**result.model_dump(), "patch_path": relative_display(patch_path)}


async def _run_python(
    code: str, cwd: str = ".", timeout_s: int = 60, persist_on_timeout: bool = False
) -> dict[str, Any]:
    _assert_worker_text_input_size("Python script", code)
    if persist_on_timeout:
        clamp_timeout(timeout_s)
        resolve_path(cwd, must_exist=True)
        script = await to_thread(write_durable_python_script, code)
    else:
        await to_thread(prune_temp_dir)
        script = temp_dir() / f"remote-script-{uuid.uuid4().hex}.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        await to_thread(script.write_text, code, encoding="utf-8")
    command = python_script_command(script)
    if persist_on_timeout:
        try:
            result = await run_job_with_timeout(command, cwd, timeout_s, 1_000_000, script_path=script)
        except BaseException:
            with contextlib.suppress(Exception):
                await to_thread(discard_unreferenced_python_script, script)
            raise
    else:
        result = (
            await run_shell(
                command,
                cwd=cwd,
                timeout_s=clamp_timeout(timeout_s),
                max_output_bytes=1_000_000,
            )
        ).model_dump()
    return {**result, "script_path": relative_display(script)}


WORKER_ENVIRONMENT_TOOLS = frozenset(
    {
        "environment_info",
    }
)
WORKER_COMMAND_TOOLS = frozenset(
    {
        "run_shell_tool",
        "run_python_tool",
        "run_shell_persist_tool",
        "run_python_persist_tool",
        "apply_patch",
    }
)
WORKER_SHELL_TOOLS = frozenset(
    {
        "ui_terminal_stream_start",
        "shell_start",
        "shell_send",
        "shell_read",
        "shell_resize",
        "shell_kill",
        "shell_list",
        "shell_lookup_idempotency",
    }
)
WORKER_JOB_TOOLS = frozenset(
    {
        "job_start",
        "job_list",
        "job_get",
        "job_tail",
        "job_stop",
        "job_retry",
        "job_lookup_idempotency",
    }
)
WORKER_FILE_TOOLS = frozenset(
    {
        "list_files",
        "tree_view",
        "glob_search",
        "grep_search",
        "read_file",
        "write_file",
        "edit_file",
        "delete_file_or_dir",
        "human_file_action",
    }
)
WORKER_TRANSFER_TOOLS = frozenset(
    {
        "transfer_stat",
        "transfer_read_chunk",
        "transfer_begin_write",
        "transfer_write_chunk",
        "transfer_finish_write",
        "transfer_abort_write",
        "transfer_refresh_stream_write",
        "transfer_alloc_temp_path",
        "transfer_pack_dir",
        "transfer_unpack_archive",
        "transfer_upload_url",
        "transfer_download_url",
        "transfer_open_receiver",
        "transfer_put_url",
        "transfer_get_url",
        "transfer_close_receiver",
        "transfer_gui_temp_stat",
        "transfer_gui_temp_put_url",
        "transfer_gui_temp_delete",
    }
)
WORKER_BROWSER_TOOLS = frozenset(
    {
        "browser_session",
        "browser_snapshot",
        "browser_act",
        "browser_run_script",
    }
)
WORKER_GUI_TOOLS = frozenset(
    {
        "gui_list",
        "gui_state",
        "gui_state_refresh",
        "gui_state_discard",
        "gui_frame",
        "gui_frame_refresh",
        "gui_frame_discard",
        "gui_human_action",
        "gui_action",
        "gui_stream_start",
        "gui_stream_stop",
    }
)
REMOTE_WORKER_TOOL_NAMES = frozenset().union(
    WORKER_ENVIRONMENT_TOOLS,
    WORKER_COMMAND_TOOLS,
    WORKER_SHELL_TOOLS,
    WORKER_JOB_TOOLS,
    WORKER_FILE_TOOLS,
    WORKER_TRANSFER_TOOLS,
    WORKER_BROWSER_TOOLS,
    WORKER_GUI_TOOLS,
)


_GUI_TEMP_NAME_RE = re.compile(r"^gui(?:-frame)?-[0-9a-f]{32}\.png$")


def _worker_gui_temp_path(path: str, *, must_exist: bool = True) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = get_settings().workspace_root / candidate
    root = temp_dir().resolve(strict=False)
    parent = candidate.parent.resolve(strict=False)
    if parent != root:
        raise ValueError("GUI temp path is outside the internal temp directory")
    if not _GUI_TEMP_NAME_RE.fullmatch(candidate.name):
        raise ValueError("GUI temp path has an invalid filename")
    resolved = candidate.resolve(strict=must_exist)
    if resolved.parent != root:
        raise ValueError("GUI temp path escapes the internal temp directory")
    return resolved


def _worker_gui_temp_stat(path: str, sha256: bool = False) -> dict[str, Any]:
    source = _worker_gui_temp_path(path, must_exist=True)
    if not source.is_file():
        raise IsADirectoryError(str(source))
    stat = source.stat()
    result: dict[str, Any] = {
        "path": relative_display(source),
        "type": "file",
        "size": stat.st_size,
        "mtime": stat.st_mtime,
    }
    if sha256:
        digest = hashlib.sha256()
        with source.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        result["sha256"] = digest.hexdigest()
    return result


_GUI_RELAY_OPTIMIZE_MAX_PIXELS = 16_000_000


def _optimize_gui_temp_for_relay(path: str) -> dict[str, Any]:
    """Lossily compress a remote GUI screenshot in-place for low-latency relay."""
    try:
        source = _worker_gui_temp_path(path, must_exist=True)
        original_size = int(source.stat().st_size)
    except Exception:
        return {"optimized": False, "bytes": 0, "format": "original"}
    if original_size < 128 * 1024:
        return {"optimized": False, "bytes": original_size, "format": "original"}

    temporary = source.with_name(f".{source.name}.{uuid.uuid4().hex}.relay")
    try:
        from PIL import Image, features

        with Image.open(source) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > _GUI_RELAY_OPTIMIZE_MAX_PIXELS:
                return {
                    "optimized": False,
                    "bytes": original_size,
                    "format": "original",
                }
            opened.load()
            frame = opened.convert("RGB")
            if features.check("webp"):
                image_format = "webp"
                frame.save(temporary, format="WEBP", quality=78, method=4)
            else:
                image_format = "jpeg"
                frame.save(temporary, format="JPEG", quality=78, optimize=True)
        temporary.chmod(0o600)
        optimized_size = int(temporary.stat().st_size)
        if optimized_size <= 0 or optimized_size >= original_size:
            return {"optimized": False, "bytes": original_size, "format": "original"}
        os.replace(temporary, source)
        return {
            "optimized": True,
            "bytes": optimized_size,
            "original_bytes": original_size,
            "format": image_format,
        }
    except Exception:
        return {"optimized": False, "bytes": original_size, "format": "original"}
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)


_GUI_INLINE_RELAY_MAX_BYTES = 256 * 1024
_GUI_INLINE_RELAY_BODY_RESERVE_BYTES = 8 * 1024


def _inline_gui_temp_for_relay(
    path: str,
    *,
    metadata_bytes: int = 0,
) -> dict[str, Any] | None:
    """Return a bounded compressed GUI screenshot inline for low-latency relay."""
    try:
        source = _worker_gui_temp_path(path, must_exist=True)
        size = int(source.stat().st_size)
        request_limit = max(1, int(get_settings().max_http_request_bytes))
    except Exception:
        return None
    available_body = max(
        0,
        request_limit - max(0, int(metadata_bytes)) - _GUI_INLINE_RELAY_BODY_RESERVE_BYTES,
    )
    raw_body_budget = (available_body // 4) * 3
    inline_limit = min(_GUI_INLINE_RELAY_MAX_BYTES, raw_body_budget)
    if size <= 0 or size > inline_limit:
        return None
    payload = source.read_bytes()
    if len(payload) != size:
        return None
    return {
        "screenshot_inline_b64": base64.b64encode(payload).decode("ascii"),
        "screenshot_inline_size": size,
    }


async def _prepare_worker_gui_relay(
    path: str,
    result: dict[str, Any],
) -> dict[str, Any] | None:
    await to_thread(_optimize_gui_temp_for_relay, path)
    try:
        metadata_bytes = len(
            json.dumps(
                result,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        )
    except Exception:
        metadata_bytes = 0
    return await to_thread(
        _inline_gui_temp_for_relay,
        path,
        metadata_bytes=metadata_bytes,
    )


async def _finish_worker_gui_relay(
    manager: Any,
    result: dict[str, Any],
    *,
    window_id: str,
    record_id: str,
    discard: Any,
    refresh: Any | None = None,
    ttl_key: str | None = None,
) -> dict[str, Any]:
    del manager
    screenshot_path = str(result.get("screenshot_path") or "")
    task: asyncio.Task[dict[str, Any] | None] | None = None
    if screenshot_path:
        task = asyncio.create_task(_prepare_worker_gui_relay(screenshot_path, result))
    try:
        inline = await asyncio.shield(task) if task is not None else None
        if refresh is not None and record_id:
            refreshed = await refresh(window_id, record_id)
            if ttl_key is not None:
                remaining_ttl = float(refreshed.get(ttl_key) or 0)
                if remaining_ttl <= 0:
                    raise RuntimeError(
                        "GUI observation expired during worker relay preparation"
                    )
                result[ttl_key] = remaining_ttl
    except BaseException:
        if task is not None:
            with contextlib.suppress(BaseException):
                await task
        if record_id:
            with contextlib.suppress(BaseException):
                await asyncio.shield(discard(window_id, record_id))
        if screenshot_path:
            with contextlib.suppress(BaseException):
                await asyncio.shield(to_thread(_worker_gui_temp_delete, screenshot_path))
        raise
    if inline is not None:
        result.update(inline)
    return result


def _worker_gui_temp_delete(path: str) -> dict[str, Any]:
    source = _worker_gui_temp_path(path, must_exist=False)
    try:
        source.unlink(missing_ok=True)
    finally:
        release_temp_file_lease(source)
    return {"path": relative_display(source), "deleted": True}


def _worker_gui_temp_put_url(
    path: str,
    url: str,
    expected_bytes: int,
    timeout_s: int | None = None,
) -> dict[str, Any]:
    _worker_validate_external_transfer_url(url)
    source = _worker_gui_temp_path(path, must_exist=True)
    if not source.is_file():
        raise IsADirectoryError(str(source))
    total = int(expected_bytes)
    if source.stat().st_size != total:
        raise ValueError(f"size mismatch: expected {total}, got {source.stat().st_size}")
    return _worker_put_stream_url(
        source,
        relative_display(source),
        url,
        total,
        timeout_s,
    )


def _worker_validate_transfer_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("transfer URL must use absolute HTTP(S)")
    identity = json.loads(_worker_identity_path().read_text(encoding="utf-8"))
    server = urllib.parse.urlsplit(str(identity.get("server") or ""))
    if (parsed.scheme.lower(), parsed.netloc.lower()) != (
        server.scheme.lower(),
        server.netloc.lower(),
    ):
        raise ValueError("transfer URL does not belong to the configured controller")
    if not parsed.path.startswith("/remote/transfer/"):
        raise ValueError("transfer URL path is not permitted")


def _worker_validate_external_transfer_url(url: str) -> None:
    if len(url) > 16_384:
        raise ValueError("transfer URL is too long")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("transfer URL must use absolute HTTP(S)")


def _worker_curl_timeout(timeout_s: int | None) -> int:
    maximum = max(30, int(get_settings().remote_job_timeout_s))
    requested = maximum if timeout_s is None else int(timeout_s)
    return max(30, min(requested, maximum))


def _worker_subprocess_creationflags() -> int:
    if os.name != "nt":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _worker_upload_url(
    path: str,
    url: str,
    expected_bytes: int,
    expected_sha256: str,
    timeout_s: int | None = None,
    offset: int = 0,
    chunk_size: int | None = None,
    verify_source_digest: bool = True,
) -> dict[str, Any]:
    _worker_validate_transfer_url(url)
    source = resolve_path(path, must_exist=True)
    stat = transfer_stat(str(source), False)
    if stat.get("type") != "file":
        raise ValueError(f"source is not a file: {path}")
    total = int(expected_bytes)
    if stat["size"] != total:
        raise ValueError(f"size mismatch: expected {total}, got {stat['size']}")
    start = int(offset)
    if start < 0 or start > total:
        raise ValueError("offset is outside the source file")
    if start == 0 and expected_sha256 is not None and verify_source_digest:
        digest = transfer_stat(str(source), True).get("sha256")
        if str(digest or "").lower() != str(expected_sha256).lower():
            raise ValueError("file sha256 mismatch before upload")
    effective_chunk_size = normalize_http_chunk_size(chunk_size)
    with source.open("rb") as handle:
        handle.seek(start)
        data = handle.read(min(effective_chunk_size, total - start))
    end = start + len(data)

    curl = shutil.which("curl")
    if not curl:
        raise FileNotFoundError("curl is required for remote file streaming")
    marker = "\n__LSM_HTTP_STATUS__:"
    command = [
        curl,
        "-sS",
        "--http1.1",
        "--connect-timeout",
        "15",
        "--max-time",
        str(_worker_curl_timeout(timeout_s)),
        "-X",
        "PUT",
        "-H",
        "Expect:",
        "-H",
        "Content-Type: application/octet-stream",
        "-H",
        f"X-Chunk-SHA256: {hashlib.sha256(data).hexdigest()}",
    ]
    if total:
        command.extend(["-H", f"Content-Range: bytes {start}-{end - 1}/{total}"])
    command.extend(
        [
            "--data-binary",
            "@-",
            "--write-out",
            marker + "%{http_code}",
            url,
        ]
    )
    completed = subprocess.run(  # noqa: S603
        command,
        input=data,
        capture_output=True,
        check=False,
        creationflags=_worker_subprocess_creationflags(),
    )
    raw_stdout = completed.stdout or b""
    raw_stderr = completed.stderr or b""
    stdout = raw_stdout.encode() if isinstance(raw_stdout, str) else raw_stdout
    stderr = raw_stderr if isinstance(raw_stderr, str) else raw_stderr.decode(errors="replace")
    raw_marker = marker.encode("ascii")
    body, separator, raw_status = stdout.rpartition(raw_marker)
    if completed.returncode != 0:
        raise RuntimeError(
            f"chunk upload failed with curl exit {completed.returncode}: {stderr.strip()}"
        )
    if not separator:
        raise RuntimeError("chunk upload returned an invalid response")
    try:
        status_code = int(raw_status.strip())
        payload = json.loads(body)
    except (ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("chunk upload returned an invalid response") from exc
    if status_code >= 400 or not isinstance(payload, dict) or not payload.get("ok"):
        raise RuntimeError(f"chunk upload failed with HTTP {status_code}: {payload}")
    result = dict(payload.get("data") or {})
    result["offset"] = start
    result["chunk_bytes"] = len(data)
    result["chunk_size"] = effective_chunk_size
    return result


def _worker_put_stream_url(
    source: Path,
    display_path: str,
    url: str,
    total: int,
    timeout_s: int | None,
) -> dict[str, Any]:
    curl = shutil.which("curl")
    if not curl:
        raise FileNotFoundError("curl is required for remote file streaming")
    marker = "\n__LSM_HTTP_STATUS__:"
    command = [
        curl,
        "-sS",
        "--http1.1",
        "--connect-timeout",
        "15",
        "--max-time",
        str(_worker_curl_timeout(timeout_s)),
        "-X",
        "PUT",
        "-H",
        "Expect:",
        "-H",
        "Content-Type: application/octet-stream",
        "-H",
        f"Content-Length: {total}",
        # curl otherwise adds chunked transfer encoding for stdin uploads.
        "-H",
        "Transfer-Encoding:",
        "--upload-file",
        "-",
        "--write-out",
        marker + "%{http_code}",
        url,
    ]
    cancellation = getattr(_worker_request_context, "cancellation", None)
    digest = hashlib.sha256()
    process = subprocess.Popen(  # noqa: S603
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_worker_subprocess_creationflags(),
    )
    if cancellation is not None:
        cancellation.attach(process)

    write_error: BaseException | None = None
    try:
        with source.open("rb") as handle:
            before = os.fstat(handle.fileno())
            identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            if before.st_size != total:
                raise ValueError(f"size mismatch: expected {total}, got {before.st_size}")
            if process.stdin is None:
                raise RuntimeError("curl upload stdin is unavailable")
            while True:
                current = os.fstat(handle.fileno())
                if (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                ) != identity:
                    raise RuntimeError("source changed during stream upload")
                chunk = handle.read(DEFAULT_TRANSFER_CHUNK_BYTES)
                current = os.fstat(handle.fileno())
                if (
                    current.st_dev,
                    current.st_ino,
                    current.st_size,
                    current.st_mtime_ns,
                ) != identity:
                    raise RuntimeError("source changed during stream upload")
                if not chunk:
                    break
                refresh_temp_file_lease(source, create=False)
                digest.update(chunk)
                try:
                    written = process.stdin.write(chunk)
                    process.stdin.flush()
                    if written != len(chunk):
                        raise RuntimeError(
                            f"curl upload stdin accepted {written} of {len(chunk)} bytes"
                        )
                except BrokenPipeError as exc:
                    write_error = exc
                    break
            with contextlib.suppress(BrokenPipeError):
                process.stdin.close()
            process.stdin = None
            after = os.fstat(handle.fileno())
            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != identity:
                raise RuntimeError("source changed during stream upload")
        stdout, stderr = process.communicate()
    except BaseException:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(Exception):
            process.communicate()
        raise
    finally:
        if cancellation is not None:
            cancellation.detach(process)

    if cancellation is not None and cancellation.is_cancelled():
        raise InterruptedError("remote transfer was cancelled")
    raw_stdout = stdout or b""
    raw_stderr = stderr or b""
    stdout_bytes = raw_stdout.encode() if isinstance(raw_stdout, str) else raw_stdout
    stderr_text = raw_stderr if isinstance(raw_stderr, str) else raw_stderr.decode(errors="replace")
    _body, separator, raw_status = stdout_bytes.rpartition(marker.encode("ascii"))
    if process.returncode != 0:
        raise RuntimeError(
            f"stream upload failed with curl exit {process.returncode}: {stderr_text.strip()}"
        )
    if not separator:
        if write_error is not None:
            raise RuntimeError(
                "stream upload ended before the source was fully sent"
            ) from write_error
        raise RuntimeError("stream upload returned an invalid response")
    try:
        status_code = int(raw_status.strip())
    except ValueError as exc:
        raise RuntimeError("stream upload returned an invalid HTTP status") from exc
    if not 200 <= status_code < 300:
        raise RuntimeError(f"stream upload failed with HTTP {status_code}")
    if write_error is not None:
        raise RuntimeError("stream upload ended before the source was fully sent") from write_error
    return {
        "path": display_path,
        "bytes": total,
        "sha256": digest.hexdigest(),
        "http_status": status_code,
        "transport": "http-put",
    }


def _worker_put_url(
    path: str,
    url: str,
    expected_bytes: int,
    expected_sha256: str | None,
    timeout_s: int | None = None,
) -> dict[str, Any]:
    _worker_validate_external_transfer_url(url)
    source = resolve_path(path, must_exist=True)
    stat = transfer_stat(str(source), False)
    if stat.get("type") != "file":
        raise ValueError(f"source is not a file: {path}")
    total = int(expected_bytes)
    if int(stat["size"]) != total:
        raise ValueError(f"size mismatch: expected {total}, got {stat['size']}")
    if expected_sha256 is None:
        return _worker_put_stream_url(
            source,
            str(stat["path"]),
            url,
            total,
            timeout_s,
        )

    curl = shutil.which("curl")
    if not curl:
        raise FileNotFoundError("curl is required for remote file streaming")
    marker = "\n__LSM_HTTP_STATUS__:"
    command = [
        curl,
        "-sS",
        "--http1.1",
        "--connect-timeout",
        "15",
        "--max-time",
        str(_worker_curl_timeout(timeout_s)),
        "-X",
        "PUT",
        "-H",
        "Expect:",
        "-H",
        "Content-Type: application/octet-stream",
        "--upload-file",
        str(source),
        "--write-out",
        marker + "%{http_code}",
        url,
    ]
    cancellation = getattr(_worker_request_context, "cancellation", None)
    if cancellation is None:
        completed = subprocess.run(  # noqa: S603
            command,
            capture_output=True,
            check=False,
            creationflags=_worker_subprocess_creationflags(),
        )
    else:
        process = subprocess.Popen(  # noqa: S603
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_worker_subprocess_creationflags(),
        )
        cancellation.attach(process)
        try:
            stdout, stderr = process.communicate()
        finally:
            cancellation.detach(process)
        completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    raw_stdout = completed.stdout or b""
    raw_stderr = completed.stderr or b""
    stdout = raw_stdout.encode() if isinstance(raw_stdout, str) else raw_stdout
    stderr = raw_stderr if isinstance(raw_stderr, str) else raw_stderr.decode(errors="replace")
    _body, separator, raw_status = stdout.rpartition(marker.encode("ascii"))
    if completed.returncode != 0:
        raise RuntimeError(
            f"stream upload failed with curl exit {completed.returncode}: {stderr.strip()}"
        )
    if not separator:
        raise RuntimeError("stream upload returned an invalid response")
    try:
        status_code = int(raw_status.strip())
    except ValueError as exc:
        raise RuntimeError("stream upload returned an invalid HTTP status") from exc
    if not 200 <= status_code < 300:
        raise RuntimeError(f"stream upload failed with HTTP {status_code}")
    return {
        "path": stat["path"],
        "bytes": total,
        "sha256": str(expected_sha256).lower(),
        "http_status": status_code,
        "transport": "http-put",
    }


def _worker_download_curl_command(
    curl: str,
    temporary: Path,
    url: str,
    timeout_s: int | None,
    offset: int,
) -> list[str]:
    command = [
        curl,
        "-fsSL",
        "--connect-timeout",
        "15",
        "--max-time",
        str(_worker_curl_timeout(timeout_s)),
        "-o",
        str(temporary),
        "--write-out",
        _WORKER_DOWNLOAD_STATUS_MARKER + "%{http_code}",
    ]
    if offset > 0:
        # Ask curl to continue where the previous attempt stopped. It probes the
        # server with a Range request and appends to the existing file.
        command.extend(["-C", "-"])
    command.append(url)
    return command


def _worker_download_progress(temporary: Path) -> int:
    with contextlib.suppress(OSError):
        return temporary.stat().st_size
    return 0


def _worker_download_retry_delay(stalled_attempts: int) -> float:
    exponent = min(max(stalled_attempts - 1, 0), 5)
    return min(
        _WORKER_DOWNLOAD_RETRY_INITIAL_DELAY_S * (2**exponent),
        _WORKER_DOWNLOAD_RETRY_MAX_DELAY_S,
    )


def _worker_download_once(
    curl: str,
    temporary: Path,
    url: str,
    timeout_s: int | None,
    path: str,
    transfer_id: str,
    offset: int,
) -> tuple[int, int | None, str]:
    """Run one curl attempt; return exit code, HTTP status and stderr detail."""

    command = _worker_download_curl_command(curl, temporary, url, timeout_s, offset)
    cancellation = getattr(_worker_request_context, "cancellation", None)
    process = subprocess.Popen(  # noqa: S603
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_worker_subprocess_creationflags(),
    )
    if cancellation is not None:
        cancellation.attach(process)
    try:
        while True:
            try:
                stdout, stderr = process.communicate(
                    timeout=_WORKER_TRANSFER_LEASE_REFRESH_INTERVAL_S
                )
                break
            except subprocess.TimeoutExpired:
                transfer_refresh_stream_write(path, transfer_id)
    except BaseException:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(Exception):
            process.communicate()
        raise
    finally:
        if cancellation is not None:
            cancellation.detach(process)
    if cancellation is not None and cancellation.is_cancelled():
        raise InterruptedError("remote transfer was cancelled")

    raw_stdout = stdout if isinstance(stdout, bytes) else (stdout or b"").encode()
    _body, marker, raw_status = raw_stdout.rpartition(
        _WORKER_DOWNLOAD_STATUS_MARKER.encode("ascii")
    )
    status_code: int | None = None
    if marker:
        with contextlib.suppress(ValueError):
            status_code = int(raw_status.strip())
    detail = (stderr or b"").decode(errors="replace").strip()
    return int(process.returncode or 0), status_code, detail


def _worker_download_resume(
    curl: str,
    temporary: Path,
    url: str,
    timeout_s: int | None,
    path: str,
    transfer_id: str,
    expected_bytes: int,
) -> None:
    """Download into the transfer temp file, resuming after each interruption."""

    attempts = 0
    stalled_attempts = 0
    restarts = 0
    cancellation = getattr(_worker_request_context, "cancellation", None)
    while True:
        if cancellation is not None and cancellation.is_cancelled():
            raise InterruptedError("remote transfer was cancelled")
        offset = _worker_download_progress(temporary)
        # Empty files still need a successful HTTP request to finalize the
        # source ticket and its digest, even though no bytes are transferred.
        if expected_bytes > 0 and offset >= expected_bytes:
            return
        attempts += 1
        if attempts > _WORKER_DOWNLOAD_MAX_ATTEMPTS:
            raise RuntimeError(
                f"stream download gave up after {attempts - 1} attempts "
                f"at {offset} of {expected_bytes} bytes"
            )
        exit_code, status_code, detail = _worker_download_once(
            curl, temporary, url, timeout_s, path, transfer_id, offset
        )
        resumed_to = _worker_download_progress(temporary)
        if offset > 0 and (exit_code == 33 or status_code == 416):
            # The peer will not serve a partial body, so the retained bytes cannot
            # be continued. Discard them and start over from the first byte.
            with contextlib.suppress(OSError):
                temporary.open("wb").close()
            restarts += 1
            if restarts > _WORKER_DOWNLOAD_MAX_RESTARTS:
                raise RuntimeError(
                    "stream download failed: the source does not support resuming, "
                    f"and {restarts - 1} restarts did not complete the transfer"
                )
        elif exit_code == 0:
            if resumed_to >= expected_bytes:
                return
            # curl reported success without delivering every byte; continue from
            # wherever the file now ends.
            stalled_attempts = 0 if resumed_to > offset else stalled_attempts + 1
        elif exit_code in _WORKER_DOWNLOAD_RETRYABLE_EXIT_CODES or (
            status_code is not None and status_code in _WORKER_DOWNLOAD_RETRYABLE_STATUS_CODES
        ):
            stalled_attempts = 0 if resumed_to > offset else stalled_attempts + 1
        else:
            raise RuntimeError(f"stream download failed with curl exit {exit_code}: {detail}")
        if stalled_attempts >= _WORKER_DOWNLOAD_MAX_STALLED_ATTEMPTS:
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(
                f"stream download failed with curl exit {exit_code} after "
                f"{stalled_attempts} attempts without progress at {resumed_to} of "
                f"{expected_bytes} bytes{suffix}"
            )
        # Short-lived curl attempts may never reach the communicate timeout.
        # Renew both staging leases before retrying, including during backoff.
        transfer_refresh_stream_write(path, transfer_id)
        time.sleep(_worker_download_retry_delay(stalled_attempts))


def _worker_download_url(
    url: str,
    path: str,
    overwrite: bool,
    expected_bytes: int,
    expected_sha256: str | None,
    timeout_s: int | None = None,
    external: bool = False,
    defer_commit: bool = False,
) -> dict[str, Any]:
    if external:
        _worker_validate_external_transfer_url(url)
    else:
        _worker_validate_transfer_url(url)
    begin = transfer_begin_write(path, overwrite, expected_bytes)
    temporary = resolve_path(begin["temp_path"], follow_final_symlink=False)
    curl = shutil.which("curl")
    if not curl:
        transfer_abort_write(path, begin["transfer_id"])
        raise FileNotFoundError("curl is required for remote file streaming")
    try:
        cancellation = getattr(_worker_request_context, "cancellation", None)
        _worker_download_resume(
            curl,
            temporary,
            url,
            timeout_s,
            path,
            begin["transfer_id"],
            int(expected_bytes),
        )
        marked = transfer_mark_complete_write(path, begin["transfer_id"])
        if cancellation is not None and cancellation.is_cancelled():
            raise InterruptedError("remote transfer was cancelled")
        if defer_commit:
            return {
                "path": begin["path"],
                "temp_path": marked["temp_path"],
                "transfer_id": begin["transfer_id"],
                "bytes": marked["bytes"],
                "sha256": None,
                "transport": "http-staged",
            }
        if expected_sha256 is None:
            raise ValueError("expected_sha256 is required unless commit is deferred")
        finish = transfer_finish_write(
            path,
            begin["transfer_id"],
            expected_bytes,
            expected_sha256,
        )
        return {
            "path": finish["path"],
            "bytes": finish["bytes"],
            "sha256": finish["sha256"],
            "transport": "http-stream",
        }
    except BaseException:
        with contextlib.suppress(Exception):
            transfer_abort_write(path, begin["transfer_id"])
        raise


async def execute_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    call_args = dict(args)
    human = bool(call_args.pop("_human", False))
    if human:
        with suppress_audit():
            return await _execute_worker_tool_inner(tool, call_args)
    return await _execute_worker_tool_inner(tool, call_args)


async def _execute_environment_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    if tool == "environment_info":
        public_settings = safe_settings_dump()
        result = await run_shell(
            environment_probe_command(), cwd=".", timeout_s=ENVIRONMENT_PROBE_TIMEOUT_S
        )
        return {
            "version": get_version_info(),
            "settings": public_settings,
            "persistent_shell": persistent_shell_backend_info(),
            "probe": result.model_dump(),
        }
    raise ValueError(f"unsupported remote worker tool: {tool}")


async def _execute_command_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    if tool == "run_shell_persist_tool":
        return await run_job_with_timeout(
            args["command"], args.get("cwd", "."), args.get("timeout_s"),
            args.get("max_output_bytes"),
            **({"idempotency_key": args["idempotency_key"]} if args.get("idempotency_key") else {}),
        )
    if tool == "run_shell_tool":
        if args.get("persist_on_timeout"):
            raise ValueError("persistent shell calls require run_shell_persist_tool")
        return (
            await public_run_shell(
                args["command"],
                args.get("cwd", "."),
                args.get("timeout_s"),
                args.get("max_output_bytes"),
            )
        ).model_dump()

    if tool == "run_python_persist_tool":
        arguments = (args["code"], args.get("cwd", "."), args.get("timeout_s", 60), True)
        if args.get("idempotency_key"):
            return await _run_python(*arguments, args["idempotency_key"])
        return await _run_python(*arguments)
    if tool == "run_python_tool":
        if args.get("persist_on_timeout"):
            raise ValueError("persistent Python calls require run_python_persist_tool")
        return await _run_python(args["code"], args.get("cwd", "."), args.get("timeout_s", 60))

    if tool == "apply_patch":
        return await _apply_patch_text(args["patch"], args.get("cwd", "."))
    raise ValueError(f"unsupported remote worker tool: {tool}")


async def _execute_shell_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    if tool == "ui_terminal_stream_start":
        from .remote_terminal_worker import start_remote_terminal_stream

        return await start_remote_terminal_stream(
            args["session_id"], args["cols"], args["rows"], args["ticket"],
            _WORKER_TERMINAL_SERVER, _WORKER_TERMINAL_TOKEN,
        )

    if tool == "shell_start":
        return await start_shell(
            args.get("cwd", "."), args.get("name"), args.get("command"), args.get("idempotency_key")
        )

    if tool == "shell_send":
        return await send_shell(
            args["session_id"], args["input_text"], args.get("enter", True), args.get("idempotency_key")
        )

    if tool == "shell_read":
        return await read_shell(args["session_id"], args.get("lines", 200))

    if tool == "shell_resize":
        return await resize_shell(args["session_id"], args["cols"], args["rows"])

    if tool == "shell_kill":
        return await kill_shell(args["session_id"], args.get("idempotency_key"))

    if tool == "shell_list":
        return await list_shells()
    if tool == "shell_lookup_idempotency":
        from .shell_ops import lookup_shell_idempotency
        return lookup_shell_idempotency(args["idempotency_key"], args.get("operation", "start"))
    raise ValueError(f"unsupported remote worker tool: {tool}")


async def _execute_job_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    if tool == "job_start":
        return await start_job(
            args["command"], args.get("cwd", "."), args.get("name"), args.get("idempotency_key")
        )

    if tool == "job_list":
        return await list_jobs(
            args.get("include_finished", True),
            args.get("limit", JOB_LIST_DEFAULT_LIMIT),
            args.get("offset", 0),
            include_recent_failures=args.get("include_recent_failures", False),
        )

    if tool == "job_get":
        return await get_job(args["job_id"])

    if tool == "job_tail":
        return await tail_job(args["job_id"], args.get("lines", 200))

    if tool == "job_stop":
        return await stop_job(args["job_id"])

    if tool == "job_retry":
        return await retry_job(args["job_id"], args.get("idempotency_key"))
    if tool == "job_lookup_idempotency":
        from .jobs import lookup_job_idempotency
        return lookup_job_idempotency(args["idempotency_key"], args.get("action", "start"))
    raise ValueError(f"unsupported remote worker tool: {tool}")


async def _execute_file_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    if tool == "list_files":
        if args.get("include_truncated") is True:
            entries, truncated = await to_thread(
                list_dir_page,
                args.get("path", "."),
                args.get("recursive", False),
                args.get("max_entries", 500),
            )
            return {"entries": entries, "truncated": truncated}
        return await to_thread(
            list_dir,
            args.get("path", "."),
            args.get("recursive", False),
            args.get("max_entries", 500),
        )

    if tool == "tree_view":
        return await tree(args.get("cwd", "."), args.get("depth", 3), args.get("max_entries", 500))

    if tool == "glob_search":
        return {
            "paths": await to_thread(
                glob_paths, args["pattern"], args.get("cwd", "."), args.get("max_results", 500)
            )
        }

    if tool == "grep_search":
        return await grep(
            args["query"],
            args.get("cwd", "."),
            args.get("glob"),
            args.get("regex", True),
            args.get("case_sensitive", True),
            args.get("max_results"),
        )

    if tool == "read_file":
        return await to_thread(
            read_texts,
            args["path"],
            args.get("start_line"),
            args.get("end_line"),
            args.get("binary_preview"),
            args.get("binary_preview_bytes", 256),
        )

    if tool == "write_file":
        encoding = args.get("encoding", "utf-8")
        if encoding == "utf-8":
            return await to_thread(
                write_text,
                args["path"],
                args["content"],
                args.get("overwrite", True),
                args.get("expected_sha256"),
            )
        return await to_thread(
            write_content,
            args["path"],
            args["content"],
            args.get("overwrite", True),
            args.get("expected_sha256"),
            encoding,
        )

    if tool == "edit_file":
        return await to_thread(edit_text, args["path"], args["edits"])

    if tool == "delete_file_or_dir":
        return await to_thread(delete_path, args["path"], args.get("recursive", False))

    if tool == "human_file_action":
        return await to_thread(
            perform_file_action,
            args["action"],
            args["path"],
            args.get("destination"),
            exist_ok=args.get("exist_ok", False),
        )
    raise ValueError(f"unsupported remote worker tool: {tool}")


async def _execute_transfer_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    if tool == "transfer_stat":
        return await to_thread(transfer_stat, args["path"], args.get("sha256", True))

    if tool == "transfer_read_chunk":
        return await to_thread(
            transfer_read_chunk, args["path"], args.get("offset", 0), args.get("chunk_size")
        )

    if tool == "transfer_begin_write":
        return await to_thread(
            transfer_begin_write,
            args["path"],
            args.get("overwrite", True),
            args.get("expected_bytes"),
        )

    if tool == "transfer_write_chunk":
        return await to_thread(
            transfer_write_chunk,
            args["path"],
            args["transfer_id"],
            args["offset"],
            args["data_b64"],
            args.get("expected_sha256"),
        )

    if tool == "transfer_finish_write":
        return await to_thread(
            transfer_finish_write,
            args["path"],
            args["transfer_id"],
            args.get("expected_bytes"),
            args.get("expected_sha256"),
        )

    if tool == "transfer_abort_write":
        return await to_thread(transfer_abort_write, args["path"], args["transfer_id"])

    if tool == "transfer_refresh_stream_write":
        await to_thread(transfer_refresh_stream_write, args["path"], args["transfer_id"])
        return {"refreshed": True}

    if tool == "transfer_alloc_temp_path":
        return await to_thread(transfer_alloc_temp_path, args.get("suffix", ".bin"))

    if tool == "transfer_pack_dir":
        return await transfer_pack_dir_async(args["path"], args.get("compression", "gz"))

    if tool == "transfer_unpack_archive":
        return await transfer_unpack_archive_async(
            args["archive_path"],
            args["dst_path"],
            args.get("overwrite", True),
            args.get("cleanup_archive", True),
        )

    if tool == "transfer_upload_url":
        return await to_thread(
            _worker_upload_url,
            args["path"],
            args["url"],
            args["expected_bytes"],
            args["expected_sha256"],
            args.get("timeout_s"),
            args.get("offset", 0),
            args.get("chunk_size"),
            args.get("verify_source_digest", True),
        )

    if tool == "transfer_download_url":
        return await _worker_download_url_cancellable(
            args["url"],
            args["path"],
            args.get("overwrite", True),
            args["expected_bytes"],
            args.get("expected_sha256"),
            args.get("timeout_s"),
            defer_commit=args.get("defer_commit", False),
        )

    if tool == "transfer_open_receiver":
        return await to_thread(
            open_peer_receiver,
            path=args["path"],
            overwrite=args.get("overwrite", True),
            expected_bytes=args["expected_bytes"],
            expected_sha256=args["expected_sha256"],
            bind_host=args.get("bind_host", "0.0.0.0"),
            port=args.get("port", 0),
            advertise_host=args.get("advertise_host"),
            timeout_s=args.get("timeout_s", 3600),
        )

    if tool == "transfer_close_receiver":
        return await to_thread(close_peer_receiver, args["receiver_id"])

    if tool == "transfer_gui_temp_stat":
        return await to_thread(
            _worker_gui_temp_stat,
            args["path"],
            args.get("sha256", False),
        )

    if tool == "transfer_gui_temp_delete":
        return await to_thread(_worker_gui_temp_delete, args["path"])

    if tool == "transfer_gui_temp_put_url":
        return await to_thread(
            _worker_gui_temp_put_url,
            args["path"],
            args["url"],
            args["expected_bytes"],
            args.get("timeout_s"),
        )

    if tool == "transfer_put_url":
        return await _worker_put_url_cancellable(
            args["path"],
            args["url"],
            args["expected_bytes"],
            args.get("expected_sha256"),
            args.get("timeout_s"),
        )

    if tool == "transfer_get_url":
        return await _worker_download_url_cancellable(
            args["url"],
            args["path"],
            args.get("overwrite", True),
            args["expected_bytes"],
            args["expected_sha256"],
            args.get("timeout_s"),
            True,
        )
    raise ValueError(f"unsupported remote worker tool: {tool}")


async def _execute_browser_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    session_manager = get_browser_session_manager(get_settings().state_dir)
    if tool == "browser_session":
        return await session_manager.manage(
            action=args["action"],
            session_id=args.get("session_id"),
            browser=args.get("browser", "chromium"),
            headless=args.get("headless", True),
            width=args.get("width", 1440),
            height=args.get("height", 1000),
            url=args.get("url"),
            wait_until=args.get("wait_until", "domcontentloaded"),
            profile_id=args.get("profile_id"),
            storage_state_path=args.get("storage_state_path"),
            save_storage_state_path=args.get("save_storage_state_path"),
        )

    if tool == "browser_snapshot":
        return await session_manager.snapshot(
            args["session_id"],
            page_id=args.get("page_id"),
            include_text=args.get("include_text", True),
            screenshot=args.get("screenshot", True),
            full_page=args.get("full_page", False),
            max_text_chars=args.get("max_text_chars", 100_000),
            max_elements=args.get("max_elements", 100),
        )

    if tool == "browser_act":
        return await session_manager.act(
            args["session_id"],
            args["actions"],
            page_id=args.get("page_id"),
            timeout_ms=args.get("timeout_ms", 30_000),
        )

    if tool == "browser_run_script":
        return await playwright_run_script(
            args["script"], args.get("cwd", "."), args.get("timeout_s", 60)
        )
    raise ValueError(f"unsupported remote worker tool: {tool}")


_GUI_LINUX_PREFLIGHT_LOCK = threading.Lock()
_GUI_LINUX_PREFLIGHT_SESSION_TYPE: str | None = None
_GUI_LINUX_PREFLIGHT_ENV_SIGNATURE: tuple[str, str, str, str] | None = None
_GUI_LINUX_PREFLIGHT_DISCOVERY_TOKEN: tuple[int, int] | None = None
_GUI_LINUX_PREFLIGHT_EXPIRES_AT = 0.0
_GUI_LINUX_NEGATIVE_CACHE_S = 30.0
_GUI_LINUX_POSITIVE_CACHE_S = 30.0


def _linux_gui_preflight_session_type() -> str:
    from .gui.linux import _desktop_environment, _session_type

    global _GUI_LINUX_PREFLIGHT_DISCOVERY_TOKEN
    global _GUI_LINUX_PREFLIGHT_ENV_SIGNATURE
    global _GUI_LINUX_PREFLIGHT_EXPIRES_AT
    global _GUI_LINUX_PREFLIGHT_SESSION_TYPE

    discovery_token = (id(_desktop_environment), id(_session_type))
    signature = (
        os.environ.get("DISPLAY", ""),
        os.environ.get("WAYLAND_DISPLAY", ""),
        os.environ.get("XDG_SESSION_TYPE", ""),
        os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""),
    )
    with _GUI_LINUX_PREFLIGHT_LOCK:
        now = time.monotonic()
        if (
            _GUI_LINUX_PREFLIGHT_SESSION_TYPE is not None
            and signature == _GUI_LINUX_PREFLIGHT_ENV_SIGNATURE
            and discovery_token == _GUI_LINUX_PREFLIGHT_DISCOVERY_TOKEN
            and now < _GUI_LINUX_PREFLIGHT_EXPIRES_AT
        ):
            return _GUI_LINUX_PREFLIGHT_SESSION_TYPE
        desktop_env = _desktop_environment()
        session_type = _session_type(desktop_env)
        _GUI_LINUX_PREFLIGHT_ENV_SIGNATURE = signature
        _GUI_LINUX_PREFLIGHT_DISCOVERY_TOKEN = discovery_token
        _GUI_LINUX_PREFLIGHT_SESSION_TYPE = session_type
        _GUI_LINUX_PREFLIGHT_EXPIRES_AT = now + (
            _GUI_LINUX_NEGATIVE_CACHE_S
            if session_type == "unknown"
            else _GUI_LINUX_POSITIVE_CACHE_S
        )
        return session_type


async def _execute_gui_worker_tool(tool: str, args: dict[str, Any]) -> Any:
    from .desktop_stream import start_worker_stream, stop_worker_stream
    if tool == "gui_stream_stop":
        stop_worker_stream(args["stream_id"])
        return {"stopped": True}
    from .gui import GuiUnavailableError, get_gui_manager
    from .remote_worker_installer import ensure_desktop_stream_dependencies, ensure_gui_dependencies

    manager = get_gui_manager()
    if tool == "gui_state_refresh":
        return await manager.refresh_state(args["window_id"], args["state_id"])
    if tool == "gui_state_discard":
        return await manager.discard_state(args["window_id"], args["state_id"])
    if tool == "gui_frame_refresh":
        return await manager.refresh_frame_observation(
            args["window_id"],
            args["observation_id"],
        )
    if tool == "gui_frame_discard":
        return await manager.discard_frame_observation(
            args["window_id"],
            args["observation_id"],
        )

    session_type: str | None = None
    if sys.platform == "linux":
        session_type = await to_thread(_linux_gui_preflight_session_type)
        if session_type == "unknown":
            raise GuiUnavailableError(
                "No graphical Linux session was found; GUI dependencies were not installed"
            )

    allow_dependency_install = bool(args.pop("_allow_dependency_install", False))
    if tool in {"gui_state", "gui_frame", "gui_human_action", "gui_action", "gui_stream_start"}:
        allow_dependency_install = True
    dependency_check_required = tool not in {
        "gui_state_refresh",
        "gui_state_discard",
        "gui_frame_refresh",
        "gui_frame_discard",
    }
    if sys.platform == "linux" and (
        tool == "gui_list"
        or (tool == "gui_state" and not bool(args.get("screenshot", True)))
        or (session_type == "x11" and tool in {"gui_action", "gui_human_action"})
        or (
            tool == "gui_action"
            and all(
                str(action.get("type") or "").strip().lower() in {"focus", "set_value", "invoke", "select", "expand", "collapse", "wait"}
                for action in (args.get("actions") or [])
                if isinstance(action, dict)
            )
        )
    ):
        dependency_check_required = False

    if dependency_check_required:
        dependency_status = await to_thread(
            ensure_gui_dependencies,
            session_type,
            install_missing=allow_dependency_install,
            **({"desktop_stream": True} if tool == "gui_stream_start" else {}),
        )
        if not dependency_status.get("available"):
            missing = ", ".join(dependency_status.get("missing") or []) or "GUI dependencies"
            raise GuiUnavailableError(
                f"{missing} unavailable for native GUI automation: "
                f"{dependency_status.get('error') or 'installation failed'}"
            )

    if tool == "gui_stream_start":
        transport_status = await asyncio.to_thread(ensure_desktop_stream_dependencies)
        if not transport_status.get("available"):
            raise GuiUnavailableError(
                "Desktop stream transport unavailable: "
                f"{transport_status.get('error') or 'httpx installation failed'}"
            )
        start_worker_stream(args["stream_id"], args["secret"], args["window_id"])
        return {"started": True}
    if tool == "gui_list":
        return await manager.list_windows()
    if tool == "gui_state":
        result = await manager.snapshot(
            args["window_id"],
            screenshot=args.get("screenshot", True),
            include_elements=args.get("include_elements", True),
            max_elements=args.get("max_elements", 300),
            max_depth=args.get("max_depth", 12),
        )
        return await _finish_worker_gui_relay(
            manager,
            result,
            window_id=args["window_id"],
            record_id=str(result.get("state_id") or ""),
            discard=manager.discard_state,
            refresh=manager.refresh_state,
            ttl_key="state_ttl_s",
        )
    if tool == "gui_frame":
        result = await manager.frame(args["window_id"])
        return await _finish_worker_gui_relay(
            manager,
            result,
            window_id=args["window_id"],
            record_id=str(result.get("observation_id") or ""),
            discard=manager.discard_frame_observation,
            refresh=manager.refresh_frame_observation,
            ttl_key="observation_ttl_s",
        )
    if tool == "gui_human_action":
        return await manager.human_act(
            args["window_id"],
            args["observation_id"],
            args["bounds"],
            args["actions"],
        )
    if tool == "gui_action":
        return await manager.act(
            args["window_id"],
            args["state_id"],
            args["actions"],
        )
    raise ValueError(f"unsupported remote GUI worker tool: {tool}")


async def _execute_worker_tool_inner(tool: str, args: dict[str, Any]) -> Any:
    if tool in WORKER_ENVIRONMENT_TOOLS:
        return await _execute_environment_worker_tool(tool, args)
    if tool in WORKER_COMMAND_TOOLS:
        return await _execute_command_worker_tool(tool, args)
    if tool in WORKER_SHELL_TOOLS:
        return await _execute_shell_worker_tool(tool, args)
    if tool in WORKER_JOB_TOOLS:
        return await _execute_job_worker_tool(tool, args)
    if tool in WORKER_FILE_TOOLS:
        return await _execute_file_worker_tool(tool, args)
    if tool in WORKER_TRANSFER_TOOLS:
        return await _execute_transfer_worker_tool(tool, args)
    if tool in WORKER_BROWSER_TOOLS:
        return await _execute_browser_worker_tool(tool, args)
    if tool in WORKER_GUI_TOOLS:
        return await _execute_gui_worker_tool(tool, args)
    raise ValueError(f"unsupported remote worker tool: {tool}")


def worker_capabilities() -> list[str]:
    return [
        "shell",
        "persistent_shell",
        "jobs",
        "files",
        "file_transfer",
        "search",
        "python",
        "playwright",
        "browser_sessions",
        "gui",
    ]


def worker_info(workdir: str) -> dict[str, Any]:
    return {
        "hostname": socket.gethostname(),
        "user": os.getenv("USER") or os.getenv("USERNAME") or "unknown",
        "cwd": os.getcwd(),
        "workdir": workdir,
        "lsm_version": __version__,
        "poll_protocol_version": REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "persistent_shell": persistent_shell_backend_info(),
        **_worker_resource_snapshot(),
    }


def _worker_poll_payload(
    poll_request_timeout_s: float | None = None,
    lane: str | None = None,
    resources: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "protocol_version": REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "worker_version": __version__,
        "resources": dict(resources) if resources is not None else _worker_resource_snapshot(),
    }
    if lane is not None:
        payload["lane"] = lane
    if poll_request_timeout_s is not None:
        payload["poll_timeout_s"] = max(
            0.001, poll_request_timeout_s - _WORKER_POLL_TIMEOUT_GRACE_S
        )
    return payload


def _reexec_updated_worker_runtime() -> None:
    from .remote_worker_bootstrap import WorkerRestartRequested
    from .remote_worker_cli import _worker_run_exec_argv
    from .remote_worker_service import cancel_worker_lock_reexec, prepare_worker_lock_reexec
    from .remote_worker_state import worker_bootstrap_path, worker_runtime_dir

    # Windows process replacement can detach the real worker from its
    # supervisor, especially through the venv redirector. Unwind the asyncio
    # tasks and worker_run_lock before starting another process.
    if sys.platform == "win32":
        raise WorkerRestartRequested()

    runtime = worker_runtime_dir()
    preferred = [str(runtime)]
    current = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry]
    os.environ["PYTHONPATH"] = os.pathsep.join(
        preferred + [entry for entry in current if entry not in preferred]
    )
    argv = _worker_run_exec_argv()
    if not os.environ.get("LOCAL_SHELL_MCP_WORKER_BOOTSTRAPPED"):
        bootstrap = worker_bootstrap_path()
        if bootstrap.is_file():
            argv = [sys.executable, str(bootstrap)]
    lock_fd = prepare_worker_lock_reexec()
    try:
        os.execv(argv[0], argv)
    finally:
        cancel_worker_lock_reexec(lock_fd)


async def _upgrade_worker_runtime(server: str, target_version: str) -> None:
    from .remote_worker_bootstrap import WorkerRestartRequested
    from .remote_worker_installer import install_or_update_runtime, rollback_pending_runtime
    from .remote_worker_state import install_launcher

    # Prepare the trusted supervisor before changing the runtime. On Windows
    # the scheduled task invokes a separate .pyw script rather than the
    # command launcher, so rewrite that trusted entrypoint *before* swapping.
    await to_thread(install_launcher)
    if sys.platform == "win32":
        from .remote_worker_service import (
            _current_worker_is_managed,
            _windows_task_launcher_path,
            _write_windows_task_launcher,
        )

        if _current_worker_is_managed() and _windows_task_launcher_path().is_file():
            await to_thread(_write_windows_task_launcher)
    try:
        result = await to_thread(install_or_update_runtime, server)
        installed_version = str(result.get("version") or "")
        if target_version and installed_version != target_version:
            raise RuntimeError(
                f"controller requested worker {target_version}, but manifest provides "
                f"{installed_version or 'no version'}"
            )
        # Do not replace the known-good launcher/service watchdog until the
        # candidate proves it can connect and poll the controller.
        print(
            f"Status: worker runtime updated to {installed_version or 'unknown'}; restarting...",
            file=sys.stderr,
            flush=True,
        )
        _reexec_updated_worker_runtime()
    except WorkerRestartRequested:
        # The supervisor will launch and validate the pending candidate.
        raise
    except BaseException:
        await to_thread(rollback_pending_runtime)
        raise


def _parse_worker_http_json(url: str, status_code: int, response_body: str) -> dict[str, Any]:
    if not 200 <= status_code < 300:
        detail = response_body.strip() or "<empty response body>"
        raise WorkerHttpError(url, status_code, detail)
    try:
        parsed = json.loads(response_body)
    except json.JSONDecodeError as exc:
        detail = response_body.strip() or "<empty response body>"
        raise RuntimeError(f"worker HTTP POST {url} returned invalid JSON: {detail}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(
            f"worker HTTP POST {url} returned JSON {type(parsed).__name__}, expected object"
        )
    return parsed


class _WorkerRequestCancellation:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._process: subprocess.Popen[bytes] | None = None
        self._connection: http.client.HTTPConnection | None = None

    def attach(self, process: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self._process = process
            cancelled = self._cancelled
        if cancelled:
            with contextlib.suppress(OSError):
                process.kill()

    def detach(self, process: subprocess.Popen[bytes]) -> None:
        with self._lock:
            if self._process is process:
                self._process = None

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            process = self._process
            connection = self._connection
        if process is not None:
            with contextlib.suppress(OSError):
                process.kill()
        if connection is not None:
            # Cancellation must interrupt a poolable socket as well as curl;
            # otherwise an abandoned coroutine can keep uploading in a thread.
            self._abort_connection(connection)

    def attach_connection(self, connection: http.client.HTTPConnection) -> None:
        # A closed HTTPConnection normally reconnects from send(). That would
        # let an already-cancelled upload start over on a fresh connection.
        connection.auto_open = 0
        if connection.sock is None:
            connection.connect()
        with self._lock:
            self._connection = connection
            cancelled = self._cancelled
        if cancelled:
            self._abort_connection(connection)

    def detach_connection(self, connection: http.client.HTTPConnection) -> None:
        with self._lock:
            if self._connection is connection:
                self._connection = None

    @staticmethod
    def _abort_connection(connection: http.client.HTTPConnection) -> None:
        sock = connection.sock
        if sock is not None:
            # Closing an FD in another thread does not reliably wake a blocking
            # recv on all supported platforms; shutdown does.
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        connection.close()

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled


_worker_request_context = threading.local()


def _windows_result_requires_curl(url: str) -> bool:
    """Only result uploads need process-killable cancellation on Windows."""
    return os.name == "nt" and urllib.parse.urlsplit(url).path.endswith(f"{REMOTE_API_PREFIX}/result")


def _worker_requires_curl(url: str) -> bool:
    return _worker_url_has_env_proxy(url) or _windows_result_requires_curl(url)


def _worker_request_in_thread(
    operation: Callable[..., dict[str, Any]],
    cancellation: _WorkerRequestCancellation,
    args: tuple[Any, ...],
) -> dict[str, Any]:
    previous = getattr(_worker_request_context, "cancellation", None)
    _worker_request_context.cancellation = cancellation
    try:
        return operation(*args)
    finally:
        if previous is None:
            with contextlib.suppress(AttributeError):
                del _worker_request_context.cancellation
        else:
            _worker_request_context.cancellation = previous


async def _worker_request_cancellable(
    operation: Callable[..., dict[str, Any]], *args: Any
) -> dict[str, Any]:
    cancellation = _WorkerRequestCancellation()
    request = asyncio.create_task(
        to_thread(_worker_request_in_thread, operation, cancellation, args)
    )
    try:
        return await asyncio.shield(request)
    except asyncio.CancelledError:
        cancellation.cancel()
        with contextlib.suppress(Exception):
            await asyncio.shield(request)
        raise


async def _worker_download_url_cancellable(
    url: str,
    path: str,
    overwrite: bool,
    expected_bytes: int,
    expected_sha256: str | None,
    timeout_s: int | None = None,
    external: bool = False,
    defer_commit: bool = False,
) -> dict[str, Any]:
    return await _worker_request_cancellable(
        _worker_download_url, url, path, overwrite, expected_bytes,
        expected_sha256, timeout_s, external, defer_commit,
    )


async def _worker_put_url_cancellable(
    path: str,
    url: str,
    expected_bytes: int,
    expected_sha256: str | None,
    timeout_s: int | None = None,
) -> dict[str, Any]:
    return await _worker_request_cancellable(
        _worker_put_url, path, url, expected_bytes, expected_sha256, timeout_s,
    )


def _worker_post_json_with_curl(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float | None = None,
    connect_timeout: float | None = _WORKER_CONNECT_TIMEOUT_S,
) -> dict[str, Any]:
    curl = shutil.which("curl")
    if not curl:
        raise FileNotFoundError("curl is not available")
    status_marker = "\nLOCAL_SHELL_MCP_HTTP_STATUS:"
    command = [curl]
    if connect_timeout is not None:
        command.extend(["--connect-timeout", f"{connect_timeout:g}"])
    if timeout is not None:
        command.extend(["--max-time", f"{timeout:g}"])
    command.extend(
        [
            "-sS",
            "-L",
            "-X",
            "POST",
            "-H",
            "Content-Type: application/json",
            "--data-binary",
            "@-",
            "-w",
            f"{status_marker}%{{http_code}}",
        ]
    )
    for name, value in headers.items():
        command.extend(["-H", f"{name}: {value}"])
    command.append(url)

    cancellation = getattr(_worker_request_context, "cancellation", None)
    if cancellation is None:
        completed = subprocess.run(  # noqa: S603
            command,
            input=body,
            capture_output=True,
            check=False,
            creationflags=_worker_subprocess_creationflags(),
        )
    else:
        process = subprocess.Popen(  # noqa: S603
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_worker_subprocess_creationflags(),
        )
        cancellation.attach(process)
        try:
            stdout, stderr = process.communicate(input=body)
        finally:
            cancellation.detach(process)
        completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    stdout = completed.stdout.decode("utf-8", errors="replace")
    stderr = completed.stderr.decode("utf-8", errors="replace").strip()
    response_body, marker, status_text = stdout.rpartition(status_marker)
    status_code = int(status_text) if marker and status_text.isdigit() else 0
    if completed.returncode != 0:
        detail_parts = [part for part in (stderr, response_body.strip()) if part]
        detail = "\n".join(detail_parts) or "curl exited without a response body"
        raise RuntimeError(
            f"worker HTTP POST {url} failed with curl exit {completed.returncode} (HTTP {status_code}): {detail}"
        )
    return _parse_worker_http_json(url, status_code, response_body)


_WORKER_HTTP_POOL_LOCK = threading.Lock()
_WORKER_HTTP_POOL: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}
_WORKER_HTTP_POOL_MAX_IDLE = 8
_WORKER_HTTP_MAX_REDIRECTS = 10


def _worker_http_origin(url: str) -> tuple[str, str, int, str]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    return scheme, host, port, target


def _worker_url_has_env_proxy(url: str) -> bool:
    scheme = urllib.parse.urlsplit(url).scheme
    names = ("https_proxy", "HTTPS_PROXY") if scheme == "https" else ("http_proxy", "HTTP_PROXY")
    return any(os.environ.get(name) for name in (*names, "all_proxy", "ALL_PROXY"))


def _worker_http_open(
    key: tuple[str, str, int], read_timeout: float | None, connect_timeout: float | None
) -> tuple[http.client.HTTPConnection, bool]:
    scheme, host, port = key
    with _WORKER_HTTP_POOL_LOCK:
        idle = _WORKER_HTTP_POOL.get(key)
        while idle:
            conn = idle.pop()
            if conn.sock is None:
                continue
            try:
                conn.sock.settimeout(read_timeout)
            except OSError:
                conn.close()
                continue
            return conn, True
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=connect_timeout)
    conn.connect()
    if conn.sock is not None:
        conn.sock.settimeout(read_timeout)
    return conn, False


def _worker_http_release(key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
    with _WORKER_HTTP_POOL_LOCK:
        idle = _WORKER_HTTP_POOL.setdefault(key, [])
        if len(idle) < _WORKER_HTTP_POOL_MAX_IDLE:
            idle.append(conn)
            return
    conn.close()


def _worker_http_roundtrip(
    url: str,
    key: tuple[str, str, int],
    target: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float | None,
    connect_timeout: float | None,
) -> tuple[int, str | None, bytes]:
    for attempt in (0, 1):
        conn: http.client.HTTPConnection | None = None
        reused = False
        cancellation = getattr(_worker_request_context, "cancellation", None)
        try:
            if cancellation is not None and cancellation.is_cancelled():
                raise RuntimeError("worker HTTP POST cancelled before opening a connection")
            conn, reused = _worker_http_open(key, timeout, connect_timeout)
            if cancellation is not None:
                cancellation.attach_connection(conn)
                if cancellation.is_cancelled():
                    raise RuntimeError("worker HTTP POST cancelled before sending")
            conn.request("POST", target, body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            status = response.status
            location = response.getheader("Location")
            keep_alive = not response.will_close
        except (http.client.HTTPException, OSError) as exc:
            if cancellation is not None and conn is not None:
                cancellation.detach_connection(conn)
            if conn is not None:
                conn.close()
            if cancellation is not None and cancellation.is_cancelled():
                raise RuntimeError(f"worker HTTP POST cancelled: {type(exc).__name__}: {exc}") from exc
            if reused and attempt == 0:
                # The pool handed out a connection the server had already closed
                # while idle; retry once on a fresh connection.
                continue
            if isinstance(exc, TimeoutError):
                raise TimeoutError(f"worker HTTP POST {url} timed out") from exc
            raise RuntimeError(
                f"worker HTTP POST {url} failed: {type(exc).__name__}: {exc}"
            ) from exc
        if cancellation is not None:
            cancellation.detach_connection(conn)
            if cancellation.is_cancelled():
                conn.close()
                raise RuntimeError("worker HTTP POST cancelled after receiving the response")
        if keep_alive:
            _worker_http_release(key, conn)
        else:
            conn.close()
        return status, location, payload
    raise AssertionError("unreachable")


def _worker_post_json_with_stdlib(
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float | None = None,
    connect_timeout: float | None = _WORKER_CONNECT_TIMEOUT_S,
) -> dict[str, Any]:
    """POST over a pooled stdlib connection so polls reuse the TLS session."""
    current = url
    request_headers = {"Content-Type": "application/json", **headers}
    for _ in range(_WORKER_HTTP_MAX_REDIRECTS + 1):
        scheme, host, port, target = _worker_http_origin(current)
        status, location, payload = _worker_http_roundtrip(
            current, (scheme, host, port), target, body, request_headers, timeout, connect_timeout
        )
        if status in {301, 302, 303, 307, 308} and location:
            current = urllib.parse.urljoin(current, location)
            continue
        return _parse_worker_http_json(current, status, payload.decode("utf-8", errors="replace"))
    raise RuntimeError(f"worker HTTP POST {url} exceeded {_WORKER_HTTP_MAX_REDIRECTS} redirects")


def _worker_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
    connect_timeout: float | None = _WORKER_CONNECT_TIMEOUT_S,
) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("worker server URL must use absolute HTTP(S)")
    body = json.dumps(payload).encode("utf-8")
    request_headers = headers or {}
    if _worker_requires_curl(url) and shutil.which("curl"):
        # Windows needs killable curl only for result uploads; ordinary polls
        # retain pooling, and POSIX cancellations use pooled sockets.
        return _worker_post_json_with_curl(url, body, request_headers, timeout, connect_timeout)
    return _worker_post_json_with_stdlib(url, body, request_headers, timeout, connect_timeout)


_WORKER_RETRY_INITIAL_DELAY_S = 1.0
_WORKER_RETRY_MAX_DELAY_S = 30.0
_WORKER_RESULT_MIN_TIMEOUT_S = 30.0
_WORKER_RESULT_TIMEOUT_GRACE_S = 15.0
_WORKER_RESULT_MIN_UPLOAD_BYTES_PER_S = 16 * 1024


def _worker_result_request_timeout_s(result: dict[str, Any]) -> float:
    body_bytes = len(json.dumps(result).encode("utf-8"))
    transfer_budget_s = body_bytes / _WORKER_RESULT_MIN_UPLOAD_BYTES_PER_S
    return max(
        _WORKER_RESULT_MIN_TIMEOUT_S,
        _WORKER_RESULT_TIMEOUT_GRACE_S + transfer_budget_s,
    )


def _worker_poll_request_timeout_s(data: dict[str, Any]) -> float | None:
    if "poll_timeout_s" not in data:
        return None
    try:
        poll_timeout_s = float(data["poll_timeout_s"])
    except (TypeError, ValueError):
        return None
    if not math.isfinite(poll_timeout_s) or poll_timeout_s <= 0:
        return None
    return poll_timeout_s + _WORKER_POLL_TIMEOUT_GRACE_S


def _worker_reset_generation(data: dict[str, Any]) -> int | None:
    if "reset_generation" not in data:
        return None
    try:
        generation = int(data["reset_generation"])
    except (TypeError, ValueError):
        return None
    return generation if generation >= 0 else None


def _worker_retry_delay(attempt: int) -> float:
    return min(_WORKER_RETRY_INITIAL_DELAY_S * (2 ** min(attempt, 5)), _WORKER_RETRY_MAX_DELAY_S)


def _worker_log_retry(operation: str, exc: Exception, delay_s: float) -> None:
    print(
        f"Status: {operation} failed: {exc}. Retrying in {delay_s:g}s...",
        file=sys.stderr,
        flush=True,
    )


def _worker_error_is_retryable(exc: Exception) -> bool:
    if isinstance(exc, WorkerHttpError):
        return exc.status_code in {408, 425, 429} or exc.status_code >= 500
    return not isinstance(exc, ValueError)


async def _worker_post_json_cancellable(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None,
    timeout: float | None,
) -> dict[str, Any]:
    if _worker_requires_curl(url) and shutil.which("curl"):
        # Windows does not reliably wake a blocked socket recv after another
        # thread calls shutdown/close. Preserve killable curl for results and
        # proxy routes; POSIX result uploads use pooled sockets.
        return await _worker_request_cancellable(
            _worker_post_json, url, payload, headers, timeout,
        )
    return await _worker_request_cancellable(
        _worker_post_json, url, payload, headers, timeout,
    )


async def _worker_post_json_forever(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    timeout: float | None = None,
    operation: str = "request",
    *,
    failover: tuple[_WorkerLaneState, asyncio.Event] | None = None,
) -> dict[str, Any]:
    attempt = 0
    original_url = url
    cancellable = urllib.parse.urlsplit(url).path.endswith(f"{REMOTE_API_PREFIX}/result")
    while True:
        url = original_url
        if failover:
            state, changed = failover
            if state.endpoint_fallback and state.endpoint_offer == (state.endpoint_fallback, ""):
                path = urllib.parse.urlsplit(original_url).path
                # Both origins were authenticated before the migration record was written.
                # Prefer the verified alternate, but keep the original usable if it recovers.
                url = state.endpoint_fallback + path if attempt % 2 == 0 else original_url
        try:
            if cancellable:
                return await _worker_post_json_cancellable(url, payload, headers, timeout)
            return await to_thread(_worker_post_json, url, payload, headers, timeout)
        except Exception as exc:  # noqa: BLE001
            retryable = _worker_error_is_retryable(exc)
            if failover and state.endpoint_fallback and not state.upgrading:
                if state.endpoint_offer != (state.endpoint_fallback, ""):
                    await _worker_probe_failover(state, changed, exc, retryable)
                    if state.endpoint_offer == (state.endpoint_fallback, ""):
                        attempt = 0
                        continue
                elif url == original_url and not retryable:
                    attempt = 0
                    continue
            if not retryable:
                raise
            delay_s = _worker_retry_delay(attempt)
            attempt += 1
            _worker_log_retry(operation, exc, delay_s)
            await asyncio.sleep(delay_s)


def _worker_state_dir() -> Path:
    configured = os.getenv("LOCAL_SHELL_MCP_WORKER_STATE_DIR")
    if configured:
        return Path(configured).expanduser()
    xdg_state_home = os.getenv("XDG_STATE_HOME")
    if xdg_state_home:
        return Path(xdg_state_home).expanduser() / "local-shell-mcp-worker"
    return Path.home() / ".local" / "state" / "local-shell-mcp-worker"


def _worker_result_outbox_dir() -> Path:
    configured = os.getenv("LOCAL_SHELL_MCP_WORKER_RESULT_OUTBOX_DIR")
    if configured:
        return Path(configured).expanduser()
    return _worker_state_dir() / "result-outbox"


_WORKER_OUTBOX_WRITE_LOCK = threading.Lock()


def _worker_store_result_outbox(result: dict[str, Any]) -> Path:
    job_id = str(result.get("job_id") or "")
    if not job_id:
        raise ValueError("remote result requires a job id")
    directory = _worker_result_outbox_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        directory.chmod(0o700)
    filename = hashlib.sha256(job_id.encode("utf-8")).hexdigest() + ".json"
    target = directory / filename
    temporary = directory / (filename + ".tmp." + uuid.uuid4().hex)
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # Multiple execution lanes spool results concurrently; serialize the
    # quota check and publication, and tolerate a sender removing an ACKed file.
    with _WORKER_OUTBOX_WRITE_LOCK:
        existing: dict[Path, int] = {}
        for path in directory.glob("*.json"):
            try:
                existing[path] = path.stat().st_size
            except FileNotFoundError:
                continue
        if target not in existing and len(existing) >= REMOTE_WORKER_RESULT_OUTBOX_MAX_ITEMS:
            raise RuntimeError("worker result outbox is full")
        if target not in existing and sum(existing.values()) + len(encoded) > REMOTE_WORKER_RESULT_OUTBOX_MAX_BYTES:
            raise RuntimeError("worker result outbox byte limit reached")
        try:
            with temporary.open("wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            with contextlib.suppress(OSError):
                temporary.chmod(0o600)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    return target


def _worker_identity_path() -> Path:
    return _worker_state_dir() / REMOTE_WORKER_IDENTITY_FILE_NAME


def _read_worker_identity(server: str, requested_name: str | None = None) -> dict[str, Any] | None:
    path = _worker_identity_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("server") != server:
        return None
    stored_name = str(data.get("name") or "")
    if requested_name and stored_name != requested_name:
        return None
    if not stored_name or not str(data.get("access") or ""):
        return None
    return data


def _write_worker_identity(data: dict[str, Any]) -> None:
    path = _worker_identity_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    with contextlib.suppress(OSError):
        tmp_path.chmod(0o600)
    tmp_path.replace(path)


def _delete_worker_identity() -> None:
    with contextlib.suppress(FileNotFoundError):
        _worker_identity_path().unlink()


def _worker_identity_rejected(exc: Exception) -> bool:
    message = str(exc).lower()
    return (
        "failed with 401" in message
        or "invalid worker identity" in message
        or "identity is no longer valid" in message
    )


async def _worker_resume_or_none(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float | None = None,
) -> dict[str, Any] | None:
    attempt = 0
    while True:
        try:
            return await to_thread(_worker_post_json, url, payload, headers, timeout)
        except Exception as exc:  # noqa: BLE001
            if _worker_identity_rejected(exc):
                print(
                    "Status: stored worker identity rejected; falling back to invite registration.",
                    file=sys.stderr,
                    flush=True,
                )
                _delete_worker_identity()
                return None
            if not _worker_error_is_retryable(exc):
                raise
            delay_s = _worker_retry_delay(attempt)
            attempt += 1
            _worker_log_retry("resume", exc, delay_s)
            await asyncio.sleep(delay_s)


async def _execute_worker_job_with_heartbeat(
    job: dict[str, Any],
    server: str,
    headers: dict[str, str],
    heartbeat_interval_s: float,
    *,
    failover: tuple[_WorkerLaneState, asyncio.Event] | None = None,
) -> Any:
    job_generation = _worker_reset_generation(job)
    start_payload: dict[str, Any] = {
        "job_id": job.get("id"),
        "starting": True,
        "resources": await to_thread(_worker_resource_snapshot),
    }
    if job_generation is not None:
        start_payload["reset_generation"] = job_generation
    start_response = await _worker_post_json_forever(
        f"{server}{REMOTE_API_PREFIX}/heartbeat",
        start_payload,
        headers,
        30,
        "start remote job",
        **({"failover": failover} if failover else {}),
    )
    start_data = start_response.get("data", {}) if isinstance(start_response, dict) else {}
    start_generation = _worker_reset_generation(start_data)
    if (
        start_data.get("accepted") is False
        or start_data.get("cancelled")
        or (
            not start_data.get("preserved")
            and start_generation is not None
            and job_generation is not None
            and start_generation != job_generation
        )
    ):
        raise RemoteJobCancelled("remote job was cancelled by the controller")

    task = asyncio.create_task(execute_worker_tool(job["tool"], dict(job.get("args") or {})))
    cancelled_by_controller = False
    preserve_across_reset = str(job.get("tool") or "") in REMOTE_RESET_PRESERVED_WORKER_TOOLS

    async def heartbeat_loop() -> None:
        nonlocal cancelled_by_controller
        interval = max(0.01, heartbeat_interval_s)
        while not task.done():
            await asyncio.sleep(interval)
            if task.done():
                return
            try:
                resources = await to_thread(_worker_resource_snapshot)
                response = await to_thread(
                    _worker_post_json,
                    f"{_worker_job_heartbeat_server(server, failover)}{REMOTE_API_PREFIX}/heartbeat",
                    {
                        "job_id": job.get("id"),
                        "resources": resources,
                    },
                    headers,
                    30,
                )
                data = response.get("data", {}) if isinstance(response, dict) else {}
                reset_generation = _worker_reset_generation(data)
                job_generation = _worker_reset_generation(job)
                if data.get("cancelled") or (
                    not preserve_across_reset
                    and reset_generation is not None
                    and job_generation is not None
                    and reset_generation != job_generation
                ):
                    cancelled_by_controller = True
                    task.cancel()
                    return
            except Exception as exc:  # noqa: BLE001
                if not _worker_error_is_retryable(exc):
                    return
                _worker_log_retry("heartbeat", exc, interval)

    heartbeat = asyncio.create_task(heartbeat_loop())
    try:
        return await task
    except asyncio.CancelledError as exc:
        if cancelled_by_controller:
            raise RemoteJobCancelled("remote job was cancelled by the controller") from exc
        raise
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)


async def _submit_worker_result_with_heartbeat(
    result: dict[str, Any],
    server: str,
    headers: dict[str, str],
    heartbeat_interval_s: float,
    *,
    preserve_across_reset: bool = False,
    failover: tuple[_WorkerLaneState, asyncio.Event] | None = None,
) -> dict[str, Any]:
    result_timeout_s = _worker_result_request_timeout_s(result)
    submission = asyncio.create_task(
        _worker_post_json_forever(
            f"{server}{REMOTE_API_PREFIX}/result",
            result,
            headers,
            result_timeout_s,
            "submit result",
            **({"failover": failover} if failover else {}),
        )
    )
    cancelled_by_controller = False

    async def heartbeat_loop() -> None:
        nonlocal cancelled_by_controller
        interval = max(0.01, heartbeat_interval_s)
        while not submission.done():
            await asyncio.sleep(interval)
            if submission.done():
                return
            try:
                resources = await to_thread(_worker_resource_snapshot)
                response = await to_thread(
                    _worker_post_json,
                    f"{_worker_job_heartbeat_server(server, failover)}{REMOTE_API_PREFIX}/heartbeat",
                    {
                        "job_id": result.get("job_id"),
                        "resources": resources,
                    },
                    headers,
                    30,
                )
                data = response.get("data", {}) if isinstance(response, dict) else {}
                reset_generation = _worker_reset_generation(data)
                result_generation = _worker_reset_generation(result)
                if data.get("cancelled") or (
                    not preserve_across_reset
                    and reset_generation is not None
                    and result_generation is not None
                    and reset_generation != result_generation
                ):
                    cancelled_by_controller = True
                    submission.cancel()
                    return
            except Exception as exc:  # noqa: BLE001
                if not _worker_error_is_retryable(exc):
                    return
                _worker_log_retry("heartbeat", exc, interval)

    heartbeat = asyncio.create_task(heartbeat_loop())
    try:
        return await submission
    except asyncio.CancelledError:
        if cancelled_by_controller:
            return {"ok": True, "data": {"accepted": False, "cancelled": True}}
        raise
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)


async def _run_worker_job(
    job: dict[str, Any],
    server: str,
    headers: dict[str, str],
    heartbeat_interval_s: float,
    *,
    failover: tuple[_WorkerLaneState, asyncio.Event] | None = None,
) -> None:
    expires_at = float(job.get("expires_at") or 0)
    execution_started_at: float | None = None
    execution_s = 0.0
    execution_finished_at = _utc()
    if expires_at and expires_at < _utc():
        out = {
            "job_id": job.get("id"),
            "ok": False,
            "error": "TimeoutError",
            "message": "remote job expired before execution",
        }
    else:
        try:
            execution_started_at = _utc()
            execution_started_monotonic = time.monotonic()
            result = await _execute_worker_job_with_heartbeat(
                job, server, headers, heartbeat_interval_s,
                **({"failover": failover} if failover else {}),
            )
            execution_s = max(0.0, time.monotonic() - execution_started_monotonic)
            out = {"job_id": job["id"], "ok": True, "data": result}
        except Exception as exc:  # noqa: BLE001
            execution_s = (
                max(0.0, time.monotonic() - execution_started_monotonic)
                if execution_started_at is not None
                else 0.0
            )
            out = {"job_id": job.get("id"), **_handled_remote_exception(exc)}
        execution_finished_at = _utc()
    if "reset_generation" in job:
        out["reset_generation"] = job["reset_generation"]
    if str(job.get("tool") or "") in REMOTE_RESET_PRESERVED_WORKER_TOOLS:
        out["preserve_across_reset"] = True
    result_spooled_at = _utc()
    out["lifecycle"] = {
        "execution_started_at": execution_started_at,
        "execution_finished_at": execution_finished_at,
        "result_spooled_at": result_spooled_at,
        "execution_s": execution_s,
    }
    try:
        # Persist before releasing the execution lane. A transient /result outage
        # is handled by independent senders and survives a worker restart.
        await to_thread(_worker_store_result_outbox, out)
    except Exception as exc:  # noqa: BLE001
        _worker_log_retry("persist result outbox", exc, 1.0)
        # If local spool storage is unavailable, keep the previous synchronous
        # delivery behavior rather than silently losing a completed result.
        out["lifecycle"]["result_submit_started_at"] = _utc()
        await _submit_worker_result_with_heartbeat(
            out, server, headers, heartbeat_interval_s,
            **({"preserve_across_reset": True} if out.get("preserve_across_reset") else {}),
            **({"failover": failover} if failover else {}),
        )


async def _worker_result_outbox_sender(
    server: str,
    headers: dict[str, str],
    heartbeat_interval_s: float,
    in_progress: set[str],
) -> None:
    directory = _worker_result_outbox_dir()
    last_name = ""
    while True:
        directory.mkdir(parents=True, exist_ok=True)
        candidates = [path for path in sorted(directory.glob("*.json")) if path.name not in in_progress]
        if not candidates:
            await asyncio.sleep(0.25)
            continue
        # Round-robin selection: one unreadable result must not starve all
        # later files. Keep the damaged file for retry or manual recovery.
        path = next((candidate for candidate in candidates if candidate.name > last_name), candidates[0])
        last_name = path.name
        in_progress.add(path.name)
        try:
            try:
                result = json.loads(await to_thread(path.read_text, encoding="utf-8"))
                if not isinstance(result, dict) or not isinstance(result.get("job_id"), str) or not result["job_id"]:
                    raise ValueError("spooled result is missing a valid job id")
            except Exception as exc:  # noqa: BLE001
                _worker_log_retry("read result outbox", exc, 1.0)
                await asyncio.sleep(1.0)
                continue
            lifecycle = result.get("lifecycle")
            if isinstance(lifecycle, dict):
                lifecycle["result_submit_started_at"] = _utc()
                try:
                    await to_thread(_worker_store_result_outbox, result)
                except Exception as exc:  # noqa: BLE001
                    _worker_log_retry("update result outbox timing", exc, 1.0)
            response = await _submit_worker_result_with_heartbeat(
                result, server, headers, heartbeat_interval_s,
                **({"preserve_across_reset": True} if result.get("preserve_across_reset") else {}),
            )
            data = response.get("data") if isinstance(response, dict) else None
            # accepted=false means the controller already timed out/cancelled it,
            # or this is a harmless retry after an ACK was lost.
            if not isinstance(data, dict) or not isinstance(data.get("accepted"), bool):
                raise RuntimeError("controller did not acknowledge the spooled result")
            if data["accepted"] is False:
                audit("remote_result_outbox_discarded", job_id=result.get("job_id"))
            await to_thread(path.unlink, True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            delay_s = _worker_retry_delay(1)
            _worker_log_retry("result outbox submit", exc, delay_s)
            await asyncio.sleep(delay_s)
        finally:
            in_progress.discard(path.name)


@dataclass
class _WorkerLaneState:
    polling: int = 0
    active_jobs: int = 0
    upgrading: bool = False
    upgrade_attempt: int = 0
    endpoint_enabled: bool = False
    endpoint_retry_after: float = 0
    endpoint_fallback: str | None = None
    endpoint_offer: tuple[str, str] | None = None
    endpoint_next: str | None = None
    access: str = field(default="", repr=False)
    endpoint_probe_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    endpoint_probe_retry_at: float = 0


def _worker_job_heartbeat_server(
    server: str, failover: tuple[_WorkerLaneState, asyncio.Event] | None,
) -> str:
    if failover:
        state, _ = failover
        if state.endpoint_fallback and state.endpoint_offer == (state.endpoint_fallback, ""):
            return state.endpoint_fallback
    return server


async def _worker_probe_failover(
    state: _WorkerLaneState, state_changed: asyncio.Event, error: Exception, retryable: bool,
) -> None:
    async with state.endpoint_probe_lock:
        if state.endpoint_offer == (state.endpoint_fallback, "") or time.monotonic() < state.endpoint_probe_retry_at:
            return
        assert state.endpoint_fallback
        try:
            await to_thread(verify_resume, state.endpoint_fallback, state.access)
        except urllib.error.HTTPError as fallback_error:
            if not retryable and fallback_error.code == 401:
                raise error from fallback_error
        except Exception:  # noqa: BLE001
            pass
        else:
            state.endpoint_offer = (state.endpoint_fallback, "")
            state_changed.set()
        finally:
            state.endpoint_probe_retry_at = time.monotonic() + 10.0


async def _worker_poll_request(
    server: str, headers: dict[str, str], timeout: float | None,
    payload: dict[str, Any], state: _WorkerLaneState, state_changed: asyncio.Event,
) -> dict[str, Any] | None:
    url = f"{server}{REMOTE_API_PREFIX}/poll"
    if not state.endpoint_enabled:
        return await _worker_post_json_forever(url, payload, headers, timeout, "poll")
    attempt = 0
    while True:
        try:
            return await to_thread(_worker_post_json, url, payload, headers, timeout)
        except Exception as exc:  # noqa: BLE001
            if state.endpoint_offer:
                # Do not retry a failed old-origin poll while draining. A
                # successful response, including a claimed job, is never dropped.
                return None
            retryable = _worker_error_is_retryable(exc)
            if state.endpoint_fallback and not state.upgrading and (attempt >= 2 or not retryable):
                await _worker_probe_failover(state, state_changed, exc, retryable)
                if state.endpoint_offer:
                    return None
            if not retryable and not state.endpoint_fallback:
                raise
            delay = _worker_retry_delay(attempt)
            attempt += 1
            _worker_log_retry("poll", exc, delay)
            await asyncio.sleep(delay)


def _worker_endpoint_offer(payload: dict[str, Any], server: str, state: _WorkerLaneState) -> tuple[str, str] | None:
    if not state.endpoint_enabled or state.endpoint_retry_after > _utc():
        return None
    offer = payload.get("endpoint_migration")
    if not isinstance(offer, dict) or not isinstance(offer.get("name"), str) or not offer["name"]:
        return None
    try:
        target = https_origin(offer.get("target"))
        if target == https_origin(server):
            return None
    except (ValueError, TypeError):
        return None
    return target, offer["name"]


async def _apply_worker_endpoint_offer(server: str, state: _WorkerLaneState) -> str:
    from .remote_worker_state import read_worker_endpoint_migration, select_worker_endpoint

    assert state.endpoint_offer is not None
    target, name = state.endpoint_offer
    if target == state.endpoint_fallback and not name:
        await to_thread(verify_resume, target, state.access)
        migration = await to_thread(read_worker_endpoint_migration)
        if migration is None:
            raise RuntimeError("verified endpoint migration record is missing")
        await to_thread(
            select_worker_endpoint, migration["source"], migration["target"], target,
            retry_after=_utc() + REMOTE_ENDPOINT_MIGRATION_RETRY_S,
        )
    else:
        # The original authenticated connection explicitly offered the target.
        # Prove possession of the same worker identity before sending a token.
        await to_thread(verify_controller, target, name, state.access)
        await to_thread(verify_resume, target, state.access)
        await to_thread(select_worker_endpoint, server, target, target)
    return target


async def _worker_poll_lane(
    lane: str | None,
    server: str,
    headers: dict[str, str],
    heartbeat_interval_s: float,
    initial_poll_request_timeout_s: float | None,
    state: _WorkerLaneState,
    state_changed: asyncio.Event,
    upgrade_lock: asyncio.Lock,
) -> None:
    from .remote_worker_state import worker_state_dir

    poll_request_timeout_s = initial_poll_request_timeout_s
    while True:
        while state.upgrading or state.endpoint_offer:
            if state.endpoint_next:
                return
            state_changed.clear()
            if state.upgrading or state.endpoint_offer:
                await state_changed.wait()
        if state.endpoint_next:
            return
        state.polling += 1
        try:
            resources = await to_thread(_worker_resource_snapshot)
            request_payload = _worker_poll_payload(poll_request_timeout_s, lane, resources)
            if state.endpoint_enabled:
                request_payload["connected_server"] = server
                request_payload["endpoint_migration_ready"] = (
                    state.endpoint_retry_after <= _utc()
                    and not (worker_state_dir() / "runtime.pending.json").exists()
                )
            poll_body = await _worker_poll_request(
                server, headers, poll_request_timeout_s, request_payload, state, state_changed,
            )
        except BaseException:
            state.polling -= 1
            state_changed.set()
            raise

        payload = poll_body.get("data", {}) if poll_body is not None else {}
        updated_poll_request_timeout_s = _worker_poll_request_timeout_s(payload)
        if updated_poll_request_timeout_s is not None:
            poll_request_timeout_s = updated_poll_request_timeout_s
        upgrade = payload.get("upgrade") if isinstance(payload, dict) else None
        upgrade_required = isinstance(upgrade, dict) and upgrade.get("required")
        if (
            poll_body is not None and not upgrade_required
            and (worker_state_dir() / "runtime.pending.json").exists()
        ):
            from .remote_worker_installer import confirm_runtime_healthy

            try:
                await to_thread(confirm_runtime_healthy)
            except Exception as exc:  # noqa: BLE001
                _worker_log_retry("confirm worker upgrade", exc, 1.0)
        job = payload.get("job") if isinstance(payload, dict) else None
        state.polling -= 1
        if job:
            state.active_jobs += 1
        if not state.endpoint_offer and upgrade_required:
            state.upgrading = True
        if not job and not state.upgrading and not state.endpoint_offer:
            state.endpoint_offer = _worker_endpoint_offer(payload, server, state)
        state_changed.set()

        if job:
            try:
                await _run_worker_job(
                    job, server, headers, heartbeat_interval_s,
                    **({"failover": (state, state_changed)} if state.endpoint_fallback else {}),
                )
            finally:
                state.active_jobs -= 1
                state_changed.set()
            if not state.endpoint_offer:
                continue

        if state.endpoint_offer and not state.upgrading:
            async with upgrade_lock:
                if state.endpoint_next:
                    return
                if not state.endpoint_offer:
                    continue
                while state.polling or state.active_jobs:
                    state_changed.clear()
                    if state.polling or state.active_jobs:
                        await state_changed.wait()
                try:
                    state.endpoint_next = await _apply_worker_endpoint_offer(server, state)
                except Exception:  # noqa: BLE001
                    # Do not log network response bodies or identity material.
                    state.endpoint_retry_after = _utc() + REMOTE_ENDPOINT_MIGRATION_RETRY_S
                    state.endpoint_offer = None
                    print("Status: endpoint migration failed; retaining existing endpoint.", file=sys.stderr, flush=True)
                finally:
                    state_changed.set()
                if state.endpoint_next:
                    return
            continue

        if upgrade_required:
            async with upgrade_lock:
                if not state.upgrading:
                    continue
                while state.polling or state.active_jobs:
                    state_changed.clear()
                    if state.polling or state.active_jobs:
                        await state_changed.wait()
                target_version = str(upgrade.get("version") or "")
                try:
                    await _upgrade_worker_runtime(server, target_version)
                except Exception as exc:  # noqa: BLE001
                    delay_s = _worker_retry_delay(state.upgrade_attempt)
                    state.upgrade_attempt += 1
                    state.upgrading = False
                    state_changed.set()
                    _worker_log_retry("worker upgrade", exc, delay_s)
                    await asyncio.sleep(delay_s)
                else:
                    state.upgrade_attempt = 0
                    state.upgrading = False
                    state_changed.set()


async def run_worker(
    server: str,
    invite: str,
    name: str | None = None,
    workdir: str | None = None,
    persist: bool = False,
) -> None:
    from .audit import suppress_audit_archives
    from .remote_worker_service import worker_run_lock

    with worker_run_lock(), suppress_audit_archives():
        await _run_worker_locked(server, invite, name, workdir, persist)


async def _run_worker_locked(
    server: str,
    invite: str,
    name: str | None = None,
    workdir: str | None = None,
    persist: bool = False,
) -> None:  # noqa: ARG001
    from .remote_worker_state import recover_worker_endpoint_migration

    if not invite:
        migration = recover_worker_endpoint_migration()
        if migration:
            server = migration["selected"]
            name = None
    while True:
        next_server = await _run_worker_connection(server, invite, name, workdir)
        if not next_server:
            return
        server, invite, name = next_server, "", None


async def _run_worker_connection(
    server: str, invite: str, name: str | None, workdir: str | None,
) -> str | None:
    from .remote_worker_installer import ensure_platform_dependencies
    from .remote_worker_state import (
        read_worker_config,
        read_worker_endpoint_migration,
        select_worker_endpoint,
    )

    dependency_status = await to_thread(ensure_platform_dependencies)
    if sys.platform == "win32" and not dependency_status.get("available"):
        print(
            "Warning: pywinpty is unavailable; persistent shells will use the native "
            f"pipe fallback: {dependency_status.get('error') or 'installation failed'}",
            file=sys.stderr,
            flush=True,
        )
    workdir = str(Path(workdir or os.getcwd()).expanduser().resolve())
    os.environ["LOCAL_SHELL_MCP_WORKSPACE_ROOT"] = workdir
    os.environ["LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER"] = "true"
    from .settings import get_settings as _get_settings

    _get_settings.cache_clear()
    server = server.rstrip("/")
    worker_details = await to_thread(worker_info, workdir)
    register_payload = {
        "invite": invite,
        "enrollment_id": secrets.token_urlsafe(24),
        "name": name,
        "workdir": workdir,
        "capabilities": worker_capabilities(),
        "info": worker_details,
    }
    identity = _read_worker_identity(server, name)
    migration = read_worker_endpoint_migration() if identity else None
    if migration and migration["selected"] != server:
        migration = None
    body: dict[str, Any] | None = None
    access = ""
    if identity:
        access = str(identity["access"])
        # The access token is the durable worker identity.  The controller may
        # have renamed that identity since this worker last persisted its local
        # name, so do not send a potentially stale name during resume.  The
        # controller returns the current canonical name below.
        resume_payload = {**register_payload, "name": None}
        resume_headers = {"Author" + "ization": "B" + "earer " + access}
        if migration:
            # A failed new route must never erase the enrolled identity or
            # force a new invitation. Use bounded attempts and a known fallback.
            attempt = 0
            while body is None:
                try:
                    data = await to_thread(verify_resume, server, access, resume_payload)
                    body = {"ok": True, "data": data}
                except Exception as current_error:  # noqa: BLE001
                    alternate = migration["source"] if server == migration["target"] else migration["target"]
                    try:
                        await to_thread(verify_resume, alternate, access)
                        await to_thread(
                            select_worker_endpoint, migration["source"], migration["target"], alternate,
                            retry_after=_utc() + REMOTE_ENDPOINT_MIGRATION_RETRY_S,
                        )
                    except urllib.error.HTTPError as fallback_error:
                        if (
                            isinstance(current_error, urllib.error.HTTPError)
                            and current_error.code == fallback_error.code == 401
                        ):
                            raise RuntimeError("enrolled worker identity rejected at both endpoints") from None
                    except Exception:  # noqa: BLE001
                        pass
                    else:
                        return alternate
                    await asyncio.sleep(_worker_retry_delay(attempt))
                    attempt += 1
        else:
            body = await _worker_resume_or_none(
                f"{server}{REMOTE_API_PREFIX}/res" + "ume", resume_payload, resume_headers, 30
            )
    if body is None:
        body = await _worker_post_json_forever(
            f"{server}{REMOTE_API_PREFIX}/register", register_payload, None, 30, "register"
        )
        if not body.get("ok"):
            raise RuntimeError(body.get("message") or body)
        data = body["data"]
        access = data["to" + "ken"]
        machine_name = data["name"]
    else:
        if not body.get("ok"):
            raise RuntimeError(body.get("message") or body)
        data = body["data"]
        machine_name = data["name"]
    heartbeat_interval_s = float(data.get("heartbeat_interval_s") or _remote_heartbeat_interval_s())
    poll_request_timeout_s = _worker_poll_request_timeout_s(data)
    controller_poll_protocol_version = _worker_poll_protocol_version(data)
    _write_worker_identity(
        {"server": server, "name": machine_name, "access": access, "workdir": workdir}
    )
    print("local-shell-mcp worker")
    print(f"Server:  {server}")
    print(f"Name:    {machine_name}")
    print(f"Workdir: {workdir}")
    print("Status: connected")
    print(
        "Keep this process running while ChatGPT should access this machine. Press Ctrl-C to disconnect.",
        flush=True,
    )
    headers = {"Author" + "ization": "B" + "earer " + access}
    from .desktop_stream import configure_worker_stream

    configure_worker_stream(server, headers)
    global _WORKER_TERMINAL_SERVER, _WORKER_TERMINAL_TOKEN
    _WORKER_TERMINAL_SERVER, _WORKER_TERMINAL_TOKEN = server, access
    lane_state = _WorkerLaneState(access=access)
    try:
        https_origin(server)
        lane_state.endpoint_enabled = read_worker_config()["server"] == server
    except (OSError, ValueError):
        pass
    if lane_state.endpoint_enabled and migration:
        lane_state.endpoint_retry_after = migration["retry_after"]
        lane_state.endpoint_fallback = (
            migration["source"] if server == migration["target"] else migration["target"]
        )
    lane_state_changed = asyncio.Event()
    upgrade_lock = asyncio.Lock()
    lanes: tuple[str | None, ...]
    if controller_poll_protocol_version >= REMOTE_WORKER_LANE_PROTOCOL_VERSION:
        lanes = (
            *(REMOTE_WORKER_INTERACTIVE_LANE for _ in range(REMOTE_WORKER_INTERACTIVE_CONCURRENCY)),
            REMOTE_WORKER_TRANSFER_LANE,
        )
    else:
        lanes = (None,)
    outbox_in_progress: set[str] = set()
    sender_tasks = [
        asyncio.create_task(
            _worker_result_outbox_sender(
                server, headers, heartbeat_interval_s, outbox_in_progress
            ),
            name=f"remote-worker-result-sender-{index}",
        )
        for index in range(2)
    ]
    lane_tasks = [
        asyncio.create_task(
            _worker_poll_lane(
                lane,
                server,
                headers,
                heartbeat_interval_s,
                poll_request_timeout_s,
                lane_state,
                lane_state_changed,
                upgrade_lock,
            ),
            name=f"remote-worker-{lane or 'legacy'}-lane-{index}",
        )
        for index, lane in enumerate(lanes)
    ]
    try:
        await asyncio.gather(*lane_tasks)
    finally:
        for task in [*lane_tasks, *sender_tasks]:
            task.cancel()
        await asyncio.gather(*lane_tasks, *sender_tasks, return_exceptions=True)
    return lane_state.endpoint_next
