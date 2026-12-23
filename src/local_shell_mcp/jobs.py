from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import errno
import hashlib
import itertools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import typing
import uuid
from collections.abc import Awaitable  # noqa: F401 - referenced by the runtime alias
from pathlib import Path
from typing import Any, BinaryIO

from .audit import audit
from .fs_ops import resolve_path
from .job_runner_entry import runner_error_path
from .process_utils import managed_process_kwargs, windows_cmd_command_line
from .settings import get_settings
from .shell_environment import filtered_subprocess_env, powershell_single_quoted
from .shell_ops import (
    _effective_output_limit,
    check_command_policy,
    clamp_timeout,
    kill_shell,
    list_shells,
    read_shell,
    start_shell,
    start_windows_job_runner,
)
from .state_store import get_state_store, state_lock
from .worker_compat import remove_prefix, to_thread

JOB_STORE_FILE_NAME = "jobs.json"
JOB_STORE_BACKUP_FILE_NAME = "jobs.json.bak"
JOB_STORE_VERSION = 2
JOB_STORE_LEGACY_VERSIONS = {1}
JOB_STORE_LOCK_TIMEOUT_S = 2.0
JOB_STORE_LOCK_RETRY_INTERVAL_S = 0.05
JOB_LIST_DEFAULT_LIMIT = 25
JOB_LIST_MAX_LIMIT = 1_000
JOB_LIST_MAX_RESPONSE_BYTES = 32_768
MANAGED_JOB_STORE_RETRY_ATTEMPTS = 2
MANAGED_DEFERRED_UPDATE_VERSION = 1
MANAGED_DEFERRED_APPLIED_KEY = "managed_deferred_update_ids"
TERMINAL_STATUSES = {"succeeded", "failed", "exited", "stopped", "lost"}
_REFRESHABLE_JOB_STATUSES = frozenset({"starting", "running", "stopping", "retrying"})
# Tmux can briefly stop listing a finished session while its runner is
# publishing the atomic completion receipt. Do not permanently classify
# that short handoff as a lost job.
_COMPLETION_RECEIPT_GRACE_S = 2.0
_JOB_STORE_THREAD_LOCK = threading.RLock()
_ACTIVE_JOB_OPERATIONS: set[str] = set()
_MANAGED_DEFERRED_SEQUENCE = itertools.count()
ManagedJobHandler = typing.Callable[
    ["ManagedJobContext", "dict[str, Any]"], "Awaitable[dict[str, Any] | None]"
]
_MANAGED_JOB_HANDLERS: dict[str, ManagedJobHandler] = {}
_MANAGED_JOB_TASKS: dict[str, asyncio.Task[None]] = {}
_IDEMPOTENCY_KEY_MAX_LENGTH = 256


def _utc() -> float:
    return time.time()


def _job_store_path() -> Path:
    return get_settings().state_dir / JOB_STORE_FILE_NAME


def _job_store_backup_path() -> Path:
    return get_settings().state_dir / JOB_STORE_BACKUP_FILE_NAME


def _empty_store() -> dict[str, Any]:
    return {"version": JOB_STORE_VERSION, "jobs": []}


def _job_runtime_dir() -> Path:
    path = get_settings().state_dir / "jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_durable_python_script(code: str, idempotency_key: str | None = None) -> Path:
    """Store code beside tracked jobs for later job_retry calls."""
    if idempotency_key is None:
        script = _job_runtime_dir() / "scripts" / f"script-{uuid.uuid4().hex}.py"
        _private_write_text(script, code)
        return script

    digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
    directory = _job_runtime_dir() / "scripts"
    script = directory / f"agent-script-{digest}.py"
    # Publish fully-written scripts atomically. Replaying the same key in two
    # concurrent Agent invocations must not truncate a script being executed.
    staging = directory / f".staging-{uuid.uuid4().hex}.py"
    _private_write_text(staging, code)
    try:
        try:
            os.link(staging, script)
        except FileExistsError as exc:
            if script.read_text(encoding="utf-8") != code:
                raise ValueError("idempotency_key was already used for different Python code") from exc
    finally:
        staging.unlink(missing_ok=True)
    return script


def discard_unreferenced_python_script(script: Path) -> None:
    """Clean up a script when startup failed before recording its job."""
    if script.parent.resolve(strict=False) != (_job_runtime_dir() / "scripts").resolve(strict=False):
        return
    with _store_transaction() as store:
        referenced = any(job.get("script_path") == str(script) for job in store.get("jobs", []))
    if not referenced:
        script.unlink(missing_ok=True)


def _managed_deferred_update_dir() -> Path:
    return get_settings().state_dir / "jobs" / "deferred"


def _job_store_lock_path() -> Path:
    path = get_settings().state_dir / "jobs.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _try_lock_store_file(handle: BinaryIO) -> bool:
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            return False
        raise
    return True


def _lock_store_file(handle: BinaryIO, timeout_s: float | None = None) -> None:
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()

    timeout_s = (
        JOB_STORE_LOCK_TIMEOUT_S
        if timeout_s is None
        else max(0.0, float(timeout_s))
    )
    deadline = time.monotonic() + timeout_s
    while not _try_lock_store_file(handle):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"timed out after {timeout_s:g}s acquiring the job store lock"
            )
        time.sleep(min(JOB_STORE_LOCK_RETRY_INTERVAL_S, remaining))


def _unlock_store_file(handle: BinaryIO) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _load_store_file(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"unsupported or invalid job store: {path}")
    version = data.get("version")
    if version != JOB_STORE_VERSION and version not in JOB_STORE_LEGACY_VERSIONS:
        raise ValueError(f"unsupported or invalid job store: {path}")
    rows = data.get("jobs")
    if not isinstance(rows, list):
        raise ValueError(f"job store jobs field is invalid: {path}")
    jobs = [job for job in rows if isinstance(job, dict)]
    if version != JOB_STORE_VERSION:
        audit(
            "job_store_migrated",
            path=str(path),
            from_version=version,
            to_version=JOB_STORE_VERSION,
            jobs=len(jobs),
        )
    return {
        "version": JOB_STORE_VERSION,
        "jobs": jobs,
    }


def _parse_store_payload(payload: bytes, source: str) -> tuple[dict[str, Any], bool]:
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"unsupported or invalid job store: {source}")
    version = data.get("version")
    if version != JOB_STORE_VERSION and version not in JOB_STORE_LEGACY_VERSIONS:
        raise ValueError(f"unsupported or invalid job store: {source}")
    rows = data.get("jobs")
    if not isinstance(rows, list):
        raise ValueError(f"job store jobs field is invalid: {source}")
    return (
        {
            "version": JOB_STORE_VERSION,
            "jobs": [job for job in rows if isinstance(job, dict)],
        },
        version != JOB_STORE_VERSION,
    )


def _load_store() -> dict[str, Any]:
    store, _rewrite_required = _load_store_with_rewrite_flag()
    return store


def _load_store_with_rewrite_flag() -> tuple[dict[str, Any], bool]:
    if get_settings().state_backend != "file":
        store = get_state_store()
        raw = store.read_bytes(JOB_STORE_FILE_NAME)
        backup_raw = store.read_bytes(JOB_STORE_BACKUP_FILE_NAME)
        if raw is None and backup_raw is None:
            return _empty_store(), False
        for source, payload in (
            (JOB_STORE_FILE_NAME, raw),
            (JOB_STORE_BACKUP_FILE_NAME, backup_raw),
        ):
            if payload is None:
                continue
            try:
                loaded, migrated = _parse_store_payload(payload, source)
            except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
                audit("job_store_unreadable", path=source, error=repr(exc))
                continue
            recovered = source != JOB_STORE_FILE_NAME
            backup_stale = backup_raw != raw
            return loaded, recovered or migrated or backup_stale
        raise RuntimeError("Job store is unreadable and no valid backup is available")

    path = _job_store_path()
    backup_path = _job_store_backup_path()
    if not path.exists() and not backup_path.exists():
        return _empty_store(), False

    main_error: Exception | None = None
    if path.exists():
        try:
            loaded = _load_store_file(path)
            migrated = json.loads(path.read_text(encoding="utf-8")).get("version") != JOB_STORE_VERSION
            backup_stale = (
                not backup_path.exists()
                or backup_path.read_bytes() != path.read_bytes()
            )
            return loaded, migrated or backup_stale
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            main_error = exc
            audit("job_store_unreadable", path=str(path), error=repr(exc))

    if backup_path.exists():
        try:
            store = _load_store_file(backup_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            audit("job_store_backup_unreadable", path=str(backup_path), error=repr(exc))
        else:
            audit("job_store_recovered", path=str(path), backup_path=str(backup_path))
            return store, True

    if main_error is not None or path.exists() or backup_path.exists():
        raise RuntimeError(
            "Job store is unreadable and no valid backup is available; refusing to reset it"
        ) from main_error
    return _empty_store(), False


def _remove_attempt_paths(paths: dict[str, Path] | None) -> None:
    if not paths:
        return
    status = paths.get("status")
    for path in (*paths.values(), *([runner_error_path(status)] if status else [])):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _remove_attempt_files(job_id: str, keep_attempt: int | None = None) -> None:
    if not job_id:
        return
    if get_settings().stateless_controller:
        prefix = f"job-logs/{job_id}/"
        keep_key = f"{prefix}{keep_attempt}.log" if keep_attempt is not None else None
        store = get_state_store()
        for key in store.list_keys(prefix):
            if key == keep_key:
                continue
            store.delete(key)
        return
    keep_stem = f"{job_id}-attempt-{keep_attempt}." if keep_attempt is not None else None
    for path in _job_runtime_dir().glob(f"{job_id}-attempt-*"):
        if keep_stem is not None and path.name.startswith(keep_stem):
            continue
        with contextlib.suppress(OSError):
            path.unlink()


def _prune_store(store: dict[str, Any]) -> None:
    jobs = [job for job in store.get("jobs", []) if isinstance(job, dict)]
    max_jobs = max(0, int(get_settings().max_jobs))
    now = _utc()
    active = [
        job
        for job in jobs
        if job.get("status") not in TERMINAL_STATUSES
        or float(job.get("initial_call_lease_until") or 0) > now
    ]
    finished = sorted(
        (
            job
            for job in jobs
            if job.get("status") in TERMINAL_STATUSES
            and float(job.get("initial_call_lease_until") or 0) <= now
        ),
        key=lambda job: float(job.get("created_at") or 0),
        reverse=True,
    )
    keep_finished = finished[: max(0, max_jobs - len(active))]
    keep_ids = {id(job) for job in [*active, *keep_finished]}
    removed = [job for job in jobs if id(job) not in keep_ids]
    store["jobs"] = [job for job in jobs if id(job) in keep_ids]
    for job in removed:
        _remove_attempt_files(str(job.get("job_id") or ""))
        script_path = job.get("script_path")
        if script_path:
            script = Path(str(script_path))
            if script.parent.resolve(strict=False) == (_job_runtime_dir() / "scripts").resolve(
                strict=False
            ):
                with contextlib.suppress(OSError):
                    script.unlink(missing_ok=True)


def _job_store_fingerprint(store: dict[str, Any]) -> str:
    return json.dumps(store, separators=(",", ":"), sort_keys=True)


def _commit_store_transaction(
    store: dict[str, Any],
    before: str,
    deferred_paths: list[Path],
    *,
    rewrite_required: bool = False,
) -> None:
    _prune_store(store)
    if rewrite_required or deferred_paths or _job_store_fingerprint(store) != before:
        _save_store(store)
    _remove_managed_deferred_updates(deferred_paths)


def _save_store(store: dict[str, Any]) -> None:
    _prune_store(store)
    store["version"] = JOB_STORE_VERSION
    if get_settings().state_backend != "file":
        payload = json.dumps(store, separators=(",", ":"), sort_keys=True).encode("utf-8")
        backend = get_state_store()
        backend.write_bytes(JOB_STORE_FILE_NAME, payload)
        backend.write_bytes(JOB_STORE_BACKUP_FILE_NAME, payload)
        return
    path = _job_store_path()
    backup_path = _job_store_backup_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(store, indent=2, sort_keys=True)
    tmp_path = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    backup_tmp_path = backup_path.with_name(backup_path.name + f".{uuid.uuid4().hex}.tmp")
    try:
        for temporary in (tmp_path, backup_tmp_path):
            temporary.write_text(payload, encoding="utf-8")
            with contextlib.suppress(OSError):
                temporary.chmod(0o600)
        os.replace(tmp_path, path)
        os.replace(backup_tmp_path, backup_path)
    finally:
        tmp_path.unlink(missing_ok=True)
        backup_tmp_path.unlink(missing_ok=True)


def _write_managed_deferred_update(job_id: str, operation: str, payload: dict[str, Any]) -> Path:
    update_id = (
        f"{next(_MANAGED_DEFERRED_SEQUENCE):020d}-{time.time_ns():020d}-{uuid.uuid4().hex}"
    )
    directory = _managed_deferred_update_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{update_id}.json"
    temporary = path.with_suffix(".tmp")
    record = {
        "version": MANAGED_DEFERRED_UPDATE_VERSION,
        "update_id": update_id,
        "job_id": job_id,
        "operation": operation,
        "payload": payload,
    }
    try:
        temporary.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        with contextlib.suppress(OSError):
            temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    audit(
        "managed_job_store_update_deferred",
        job_id=job_id,
        operation=operation,
        update_id=update_id,
        path=str(path),
    )
    return path


def _read_managed_deferred_updates() -> list[tuple[Path, dict[str, Any] | None, bool]]:
    rows: list[tuple[Path, dict[str, Any] | None, bool]] = []
    for path in sorted(_managed_deferred_update_dir().glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict):
                raise ValueError("record is not an object")
            if record.get("version") != MANAGED_DEFERRED_UPDATE_VERSION:
                raise ValueError("unsupported deferred update version")
            if not str(record.get("update_id") or ""):
                raise ValueError("missing update id")
            if str(record["update_id"]) != path.stem:
                raise ValueError("update id does not match filename")
            if not str(record.get("job_id") or ""):
                raise ValueError("missing job id")
            if record.get("operation") not in {
                "append_log",
                "update_progress",
                "finish",
            }:
                raise ValueError("unsupported operation")
            if not isinstance(record.get("payload"), dict):
                raise ValueError("payload is not an object")
        except OSError as exc:
            audit("managed_job_deferred_update_unreadable", path=str(path), error=repr(exc))
            rows.append((path, None, False))
            continue
        except (ValueError, json.JSONDecodeError) as exc:
            audit("managed_job_deferred_update_invalid", path=str(path), error=repr(exc))
            rows.append((path, None, True))
            continue
        rows.append((path, record, True))
    return rows


def _apply_managed_update(job: dict[str, Any], operation: str, payload: dict[str, Any]) -> None:
    if operation == "append_log":
        job["output_bytes"] = int(job.get("output_bytes") or 0) + max(
            0, int(payload.get("bytes") or 0)
        )
        job["log_truncated"] = bool(job.get("log_truncated")) or bool(payload.get("truncated"))
        return
    if operation == "update_progress":
        if job.get("status") in {"starting", "running", "stopping", "retrying"}:
            job["progress"] = dict(payload.get("progress") or {})
            job["updated_at"] = float(payload.get("updated_at") or _utc())
        return
    if operation == "finish":
        if job.get("status") not in {"starting", "running", "stopping", "retrying"}:
            return
        completed_at = float(payload.get("completed_at") or _utc())
        job.update(
            {
                "status": str(payload.get("status") or "failed"),
                "updated_at": completed_at,
                "completed_at": completed_at,
                "exit_code": payload.get("exit_code"),
                "error": payload.get("error"),
            }
        )
        if payload.get("has_result"):
            job["result"] = payload.get("result")
        return
    raise ValueError(f"unsupported managed update operation: {operation}")


def _reconcile_managed_deferred_updates(store: dict[str, Any]) -> list[Path]:
    rows = _read_managed_deferred_updates()
    active_ids = {path.stem for path, _record, _removable in rows}
    for job in store.get("jobs", []):
        applied = [
            str(update_id)
            for update_id in job.get(MANAGED_DEFERRED_APPLIED_KEY, [])
            if str(update_id) in active_ids
        ]
        if applied:
            job[MANAGED_DEFERRED_APPLIED_KEY] = applied
        else:
            job.pop(MANAGED_DEFERRED_APPLIED_KEY, None)

    removable: list[Path] = []
    for path, record, should_remove in rows:
        if should_remove:
            removable.append(path)
        if record is None:
            continue
        job_id = str(record["job_id"])
        try:
            job = _find_job(store, job_id)
        except KeyError:
            continue
        update_id = str(record["update_id"])
        applied = [str(item) for item in job.get(MANAGED_DEFERRED_APPLIED_KEY, [])]
        if update_id in applied:
            continue
        try:
            _apply_managed_update(
                job,
                str(record["operation"]),
                dict(record["payload"]),
            )
        except (TypeError, ValueError) as exc:
            audit(
                "managed_job_deferred_update_invalid",
                path=str(path),
                job_id=job_id,
                error=repr(exc),
            )
            continue
        applied.append(update_id)
        job[MANAGED_DEFERRED_APPLIED_KEY] = applied
    return removable


def _remove_managed_deferred_updates(paths: list[Path]) -> None:
    for path in paths:
        with contextlib.suppress(OSError):
            path.unlink()


def _job_store_busy_error(lock_path: Path, *, lock_kind: str) -> TimeoutError:
    audit(
        "job_store_lock_timeout",
        path=str(lock_path),
        timeout_s=JOB_STORE_LOCK_TIMEOUT_S,
        lock_kind=lock_kind,
    )
    return TimeoutError(
        f"job store is busy: {lock_path}; another local-shell-mcp operation or process "
        "may be using the same state directory"
    )


@contextlib.contextmanager
def _store_transaction():  # noqa: ANN201
    if get_settings().state_backend != "file":
        if not _JOB_STORE_THREAD_LOCK.acquire(timeout=JOB_STORE_LOCK_TIMEOUT_S):
            raise TimeoutError("timed out acquiring the in-process job store lock")
        try:
            with state_lock("jobs"):
                store, rewrite_required = _load_store_with_rewrite_flag()
                before = _job_store_fingerprint(store)
                deferred_paths = _reconcile_managed_deferred_updates(store)
                yield store
                _commit_store_transaction(
                    store,
                    before,
                    deferred_paths,
                    rewrite_required=rewrite_required,
                )
        finally:
            _JOB_STORE_THREAD_LOCK.release()
        return

    lock_path = _job_store_lock_path()
    started = time.monotonic()
    if not _JOB_STORE_THREAD_LOCK.acquire(timeout=JOB_STORE_LOCK_TIMEOUT_S):
        raise _job_store_busy_error(lock_path, lock_kind="thread")
    try:
        with lock_path.open("a+b") as handle:
            with contextlib.suppress(OSError):
                lock_path.chmod(0o600)
            remaining = max(
                0.0, JOB_STORE_LOCK_TIMEOUT_S - (time.monotonic() - started)
            )
            try:
                _lock_store_file(handle, timeout_s=remaining)
            except TimeoutError as exc:
                raise _job_store_busy_error(lock_path, lock_kind="file") from exc
            try:
                store, rewrite_required = _load_store_with_rewrite_flag()
                before = _job_store_fingerprint(store)
                deferred_paths = _reconcile_managed_deferred_updates(store)
                yield store
                _commit_store_transaction(
                    store,
                    before,
                    deferred_paths,
                    rewrite_required=rewrite_required,
                )
            finally:
                _unlock_store_file(handle)
    finally:
        _JOB_STORE_THREAD_LOCK.release()


def _new_job_id() -> str:
    return "job_" + uuid.uuid4().hex[:12]


def _shell_safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "-", value.strip())[:48].strip(".-")
    return cleaned or "job"


def _active_session_ids(shells: dict[str, Any]) -> set[str]:
    return {
        str(item.get("session_id")) for item in shells.get("sessions", []) if item.get("session_id")
    }


def active_job_session_ids() -> set[str]:
    """Session ids owned by tracked jobs that have not reached a terminal state."""
    with contextlib.suppress(Exception):
        store = _load_store()
        return {
            str(job.get("session_id"))
            for job in store.get("jobs", [])
            if isinstance(job, dict)
            and job.get("session_id")
            and str(job.get("status") or "") not in TERMINAL_STATUSES
        }
    return set()


def _private_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def _attempt_paths(job_id: str, attempt: int) -> dict[str, Path]:
    root = _job_runtime_dir()
    stem = f"{job_id}-attempt-{attempt}"
    return {
        "command": root / f"{stem}.command",
        "log": root / f"{stem}.log",
        "status": root / f"{stem}.status.json",
    }


def _runner_argv(paths: dict[str, Path], cwd: Path) -> list[str]:
    settings = get_settings()
    arguments = [
        "job-runner",
        "--command-file",
        str(paths["command"]),
        "--log-file",
        str(paths["log"]),
        "--status-file",
        str(paths["status"]),
        "--cwd",
        str(cwd),
        "--shell",
        settings.shell_executable,
        "--max-log-bytes",
        str(max(1, settings.max_job_log_bytes)),
        "--env-blocklist-b64",
        _encode_runner_env_policy(settings.shell_env_blocklist),
        "--env-blocked-prefixes-b64",
        _encode_runner_env_policy(settings.shell_env_blocked_prefixes),
    ]
    if getattr(sys, "frozen", False):
        return [sys.executable, *arguments]
    return [sys.executable, "-m", "local_shell_mcp.remote_worker", *arguments]


def _runner_command(argv: list[str], shell: str) -> str:
    name = Path(shell).name.lower()
    powershell = "power" + "shell"
    if name in {powershell + ".exe", powershell, "pwsh.exe", "pwsh"}:
        return "& " + " ".join(powershell_single_quoted(value) for value in argv)
    if name in {"cmd.exe", "cmd"}:
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _prepare_attempt(
    job_id: str, attempt: int, command: str, cwd: str
) -> tuple[dict[str, Path], str]:
    check_command_policy(command)
    resolved_cwd = resolve_path(cwd, must_exist=True)
    paths = _attempt_paths(job_id, attempt)
    _private_write_text(paths["command"], command)
    paths["log"].unlink(missing_ok=True)
    paths["status"].unlink(missing_ok=True)
    runner_error_path(paths["status"]).unlink(missing_ok=True)
    argv = _runner_argv(paths, resolved_cwd)
    return paths, _runner_command(argv, get_settings().shell_executable)


async def _launch_attempt(cwd: str, name: str, command: str, *, paths: dict[str, Path]) -> dict:
    if sys.platform == "win32":
        argv = _runner_argv(paths, resolve_path(cwd, must_exist=True))
        return await start_windows_job_runner(cwd, name, command, argv)
    return await start_shell(cwd, name, command)


def _read_status_path(raw_path: Any) -> dict[str, Any] | None:
    if not raw_path:
        return None
    try:
        payload = json.loads(Path(str(raw_path)).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _completion_receipt_state(raw_path: Any) -> str:
    """Classify an absent completion receipt without reading its content into audit."""
    if not raw_path:
        return "no_path"
    try:
        raw = Path(str(raw_path)).read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing"
    except UnicodeError:
        return "invalid_encoding"
    except OSError:
        return "unreadable"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return "invalid_json"
    return "valid" if isinstance(payload, dict) else "invalid_shape"


def _audit_missing_completion_receipt(job: dict[str, Any]) -> None:
    # A failed audit write must never prevent status reconciliation.
    with contextlib.suppress(Exception):
        audit(
            "job_completion_receipt_unavailable",
            job_id=job.get("job_id"),
            session=job.get("session_id"),
            attempt=job.get("attempts"),
            receipt_state=_completion_receipt_state(job.get("status_path")),
        )


def _read_status(job: dict[str, Any]) -> dict[str, Any] | None:
    return _read_status_path(job.get("status_path"))


def _apply_status_payload(
    job: dict[str, Any], status_payload: dict[str, Any], updated: float
) -> dict[str, Any]:
    exit_code = status_payload.get("exit_code")
    job.update(
        {
            "status": "succeeded" if exit_code == 0 else "failed",
            "updated_at": float(status_payload.get("completed_at") or updated),
            "completed_at": float(status_payload.get("completed_at") or updated),
            "exit_code": exit_code,
            "error": status_payload.get("error"),
            "log_truncated": bool(status_payload.get("log_truncated", False)),
            "output_bytes": int(status_payload.get("output_bytes") or 0),
        }
    )
    return job


def _clear_pending_retry(job: dict[str, Any]) -> None:
    for key in (
        "pending_attempt",
        "pending_session_name",
        "pending_command_path",
        "pending_log_path",
        "pending_status_path",
    ):
        job.pop(key, None)


def _adopt_pending_retry(job: dict[str, Any]) -> None:
    attempt = job.get("pending_attempt")
    if attempt is not None:
        job["attempts"] = int(attempt)
    for pending_key, active_key in (
        ("pending_session_name", "session_id"),
        ("pending_command_path", "command_path"),
        ("pending_log_path", "log_path"),
        ("pending_status_path", "status_path"),
    ):
        value = job.get(pending_key)
        if value:
            job[active_key] = value


def _begin_job_operation(job: dict[str, Any], kind: str) -> str:
    operation_id = f"{kind}_{uuid.uuid4().hex}"
    _ACTIVE_JOB_OPERATIONS.add(operation_id)
    job["operation_id"] = operation_id
    job["operation_kind"] = kind
    job["operation_started_at"] = _utc()
    return operation_id


def _job_operation_matches(job: dict[str, Any], operation_id: str) -> bool:
    return str(job.get("operation_id") or "") == operation_id


def _job_operation_is_active(job: dict[str, Any], kind: str) -> bool:
    operation_id = str(job.get("operation_id") or "")
    return (
        bool(operation_id)
        and str(job.get("operation_kind") or "") == kind
        and operation_id in _ACTIVE_JOB_OPERATIONS
    )


def _clear_job_operation(job: dict[str, Any]) -> None:
    for key in ("operation_id", "operation_kind", "operation_started_at"):
        job.pop(key, None)


def _normalize_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    normalized = key.strip()
    if not normalized:
        raise ValueError("idempotency_key must not be empty")
    if len(normalized) > _IDEMPOTENCY_KEY_MAX_LENGTH:
        raise ValueError(
            f"idempotency_key must be <= {_IDEMPOTENCY_KEY_MAX_LENGTH} characters"
        )
    return normalized


def _idempotency_fingerprint(action: str, payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        {"action": action, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _idempotency_key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _find_idempotent_job(
    store: dict[str, Any],
    *,
    action: str,
    key: str | None,
    fingerprint: str,
) -> dict[str, Any] | None:
    if key is None:
        return None
    key_hash = _idempotency_key_hash(key)
    for job in store.get("jobs", []):
        records = job.get("idempotency_requests")
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            if record.get("action") != action or record.get("key_hash") != key_hash:
                continue
            if record.get("fingerprint") != fingerprint:
                raise ValueError(
                    "idempotency_key was already used for a different request"
                )
            return job
    return None


def _record_idempotency_request(
    job: dict[str, Any], *, action: str, key: str | None, fingerprint: str
) -> None:
    if key is None:
        return
    records = job.setdefault("idempotency_requests", [])
    records.append(
        {
            "action": action,
            "key_hash": _idempotency_key_hash(key),
            "fingerprint": fingerprint,
        }
    )


async def _settle_task_after_cancellation(task: asyncio.Task[Any]) -> Any:
    """Wait for an already-started side effect to settle despite caller cancellation."""

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if task.cancelled():
        return None
    try:
        return task.result()
    except Exception:
        return None


async def _reconcile_cancelled_shell_start(
    job_id: str,
    operation_id: str,
    session_id: str,
    *,
    action: str,
    shell: dict[str, Any] | None = None,
    paths: dict[str, Path] | None = None,
) -> None:
    """Stop a shell created by a cancelled start/retry and commit its final state."""

    with contextlib.suppress(Exception):
        await kill_shell(session_id)
    try:
        active = session_id in _active_session_ids(await list_shells())
        inspect_error = None
    except Exception as exc:
        # Keep a possibly live shell visible as running when its state cannot be read.
        active = True
        inspect_error = f"; session check failed: {type(exc).__name__}: {exc}"

    now = _utc()
    with _store_transaction() as store:
        job = _find_job(store, job_id)
        if _job_operation_matches(job, operation_id):
            if action == "retry":
                _adopt_pending_retry(job)
                _clear_pending_retry(job)
            _clear_job_operation(job)
            if active:
                job.update(
                    {
                        "status": "running",
                        "session_id": session_id,
                        "backend": (shell or {}).get("backend") or job.get("backend"),
                        "updated_at": now,
                        "completed_at": None,
                        "error": (
                            f"{action} was cancelled; shell may still be running"
                            f"{inspect_error or ''}"
                        ),
                    }
                )
            else:
                job.update(
                    {
                        "status": "failed",
                        "updated_at": now,
                        "completed_at": now,
                        "exit_code": None,
                        "error": f"{action} was cancelled before the shell was committed",
                    }
                )

    if not active:
        if action == "start":
            _remove_attempt_files(job_id)
        else:
            _remove_attempt_paths(paths)


async def _reconcile_cancelled_shell_stop(
    job_id: str, operation_id: str, session_id: str
) -> None:
    try:
        active = session_id in _active_session_ids(await list_shells())
        inspect_error = None
    except Exception as exc:
        active = True
        inspect_error = f"stop outcome is uncertain: {type(exc).__name__}: {exc}"
    now = _utc()
    with _store_transaction() as store:
        job = _find_job(store, job_id)
        if (
            job.get("status") == "stopping"
            and str(job.get("session_id") or "") == session_id
            and _job_operation_matches(job, operation_id)
        ):
            job.update(
                {
                    "status": "running" if active else "stopped",
                    "updated_at": now,
                    "completed_at": None if active else now,
                    "exit_code": None,
                    "error": inspect_error,
                }
            )
            _clear_job_operation(job)


def _job_needs_shell_refresh(job: dict[str, Any]) -> bool:
    return str(job.get("status") or "") in _REFRESHABLE_JOB_STATUSES


def _jobs_need_shell_refresh(store: dict[str, Any]) -> bool:
    return any(
        isinstance(job, dict) and _job_needs_shell_refresh(job)
        for job in store.get("jobs", [])
    )


async def _active_sessions_for_job_id(job_id: str) -> tuple[set[str], bool]:
    if get_settings().disable_local:
        return set(), True
    try:
        preview = _find_job(_load_store(), job_id)
    except KeyError:
        return set(), False
    if not _job_needs_shell_refresh(preview):
        return set(), False
    return _active_session_ids(await list_shells()), True


def _refresh_job_status(
    job: dict[str, Any], active_sessions: set[str], now: float | None = None
) -> dict[str, Any]:
    status = str(job.get("status") or "unknown")
    if status not in _REFRESHABLE_JOB_STATUSES:
        return job

    updated = now or _utc()
    if job.get("kind") == "managed":
        task = _MANAGED_JOB_TASKS.get(str(job.get("job_id") or ""))
        if task is not None and not task.done():
            return job
        job.update(
            {
                "status": "stopped" if status == "stopping" else "lost",
                "updated_at": updated,
                "completed_at": updated,
                "exit_code": None,
                "error": (
                    None
                    if status == "stopping"
                    else "managed job is no longer running; retry it to resume the operation"
                ),
            }
        )
        return job

    if status == "starting" and _job_operation_is_active(job, "start"):
        return job
    if status == "retrying" and _job_operation_is_active(job, "retry"):
        return job
    if status == "stopping" and _job_operation_is_active(job, "stop"):
        return job
    if status == "starting":
        status_payload = _read_status(job)
        session_id = str(job.get("session_id") or "")
        _clear_job_operation(job)
        if status_payload is not None:
            return _apply_status_payload(job, status_payload, updated)
        if session_id and session_id in active_sessions:
            job.update(
                {
                    "status": "running",
                    "updated_at": updated,
                    "completed_at": None,
                    "exit_code": None,
                    "error": "recovered job start after an interrupted state commit",
                }
            )
            return job
        job.update(
            {
                "status": "failed",
                "updated_at": updated,
                "completed_at": updated,
                "exit_code": None,
                "error": "job start was interrupted before a recoverable shell session was created",
            }
        )
        return job
    if status == "retrying":
        pending_session = str(job.get("pending_session_name") or "")
        status_payload = _read_status_path(job.get("pending_status_path"))
        if status_payload is not None:
            _adopt_pending_retry(job)
            _clear_pending_retry(job)
            return _apply_status_payload(job, status_payload, updated)
        if pending_session and pending_session in active_sessions:
            _adopt_pending_retry(job)
            _clear_pending_retry(job)
            job.update(
                {
                    "status": "running",
                    "updated_at": updated,
                    "completed_at": None,
                    "exit_code": None,
                    "error": "recovered retry attempt after an interrupted state commit",
                }
            )
            return job
        if job.get("pending_attempt") is not None:
            _adopt_pending_retry(job)
        _clear_pending_retry(job)
        job.update(
            {
                "status": "failed",
                "updated_at": updated,
                "completed_at": updated,
                "exit_code": None,
                "error": "retry was interrupted before a recoverable shell session was committed",
            }
        )
        return job

    status_payload = _read_status(job)
    session_id = str(job.get("session_id") or "")
    if status_payload is not None:
        return _apply_status_payload(job, status_payload, updated)

    if status == "stopping":
        if session_id in active_sessions:
            job.update(
                {
                    "status": "running",
                    "updated_at": updated,
                    "error": "recovered an interrupted stop request; the shell is still active",
                }
            )
        else:
            job.update(
                {
                    "status": "stopped",
                    "updated_at": updated,
                    "completed_at": updated,
                    "exit_code": None,
                    "error": None,
                }
            )
        return job

    if session_id in active_sessions:
        return job
    # A runner may be exiting just as tmux removes its session; the atomic
    # status-file rename can become observable slightly later. Poll briefly
    # before declaring a genuine missing receipt. Only real native/tmux starts
    # receive the grace period; fabricated or legacy jobs stay fail-closed.
    started = job.get("last_started_at")
    backend = str(job.get("backend") or "")
    if (
        backend == "native" or backend.startswith("tmux-")
    ) and type(started) in (int, float) and 0 <= updated - started < _COMPLETION_RECEIPT_GRACE_S:
        return job
    _audit_missing_completion_receipt(job)
    job.update(
        {
            "status": "lost",
            "updated_at": updated,
            "completed_at": updated,
            "exit_code": None,
            "error": "job session exited without a completion record",
        }
    )
    return job


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job.get("job_id"),
        "kind": job.get("kind", "shell"),
        "name": job.get("name"),
        "status": job.get("status"),
        "command": job.get("command"),
        "cwd": job.get("cwd"),
        "session_id": job.get("session_id"),
        "backend": job.get("backend"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "last_started_at": job.get("last_started_at"),
        "completed_at": job.get("completed_at"),
        "exit_code": job.get("exit_code"),
        "error": job.get("error"),
        "log_truncated": bool(job.get("log_truncated", False)),
        "output_bytes": int(job.get("output_bytes") or 0),
        "attempts": job.get("attempts", 1),
        "progress": job.get("progress"),
        "result": job.get("result"),
    }


def _job_list_text(value: Any, max_bytes: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    # Store paths can contain surrogate-escaped filesystem bytes. Replace them
    # before truncating so list responses remain valid UTF-8.
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return encoded.decode("utf-8")
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "…"


def _job_list_summary(job: dict[str, Any]) -> dict[str, Any]:
    command = str(job.get("command") or "")
    summary = {
        "job_id": _job_list_text(job.get("job_id"), 128),
        "kind": _job_list_text(job.get("kind", "shell"), 32),
        "name": _job_list_text(job.get("name"), 160),
        "status": _job_list_text(job.get("status"), 32),
        "command": _job_list_text(command, 192),
        "command_truncated": len(command.encode("utf-8", errors="replace")) > 192,
        "cwd": _job_list_text(job.get("cwd"), 256),
        "session_id": _job_list_text(job.get("session_id"), 128),
        "backend": _job_list_text(job.get("backend"), 64),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "completed_at": job.get("completed_at"),
        "exit_code": job.get("exit_code"),
        "attempts": job.get("attempts", 1),
        "log_truncated": bool(job.get("log_truncated", False)),
        "output_bytes": int(job.get("output_bytes") or 0),
    }
    if job.get("status") in {"failed", "lost"}:
        summary["error"] = _job_list_text(job.get("error"), 256)
    return summary


def _find_job(store: dict[str, Any], job_id: str) -> dict[str, Any]:
    for job in store.get("jobs", []):
        if job.get("job_id") == job_id:
            return job
    raise KeyError(f"job not found: {job_id}")


def _read_log_bytes(path: str | None) -> bytes:
    if not path:
        return b""
    max_bytes = max(1, get_settings().max_job_log_bytes)
    if path.startswith("state://"):
        return (get_state_store().read_bytes(remove_prefix(path, "state://")) or b"")[-max_bytes:]
    target = Path(path)
    if not target.is_file():
        return b""
    with target.open("rb") as handle:
        size = target.stat().st_size
        if size > max_bytes:
            handle.seek(size - max_bytes)
        return handle.read(max_bytes)


def _read_log_tail(path: str | None, lines: int) -> str:
    data = _read_log_bytes(path)
    text = data.decode("utf-8", errors="replace")
    if lines > 0:
        split = text.splitlines()
        text = "\n".join(split[-max(1, lines) :])
        if data.endswith((b"\n", b"\r")) and text:
            text += "\n"
    return text


def register_managed_job_handler(kind: str, handler: ManagedJobHandler) -> None:
    normalized = kind.strip()
    if not normalized:
        raise ValueError("managed job kind must not be empty")
    existing = _MANAGED_JOB_HANDLERS.get(normalized)
    if existing is not None and existing is not handler:
        raise ValueError(f"managed job handler already registered: {normalized}")
    _MANAGED_JOB_HANDLERS[normalized] = handler


def _append_managed_log(path: str, message: str) -> None:
    if path.startswith("state://"):
        payload = message if message.endswith("\n") else message + "\n"
        encoded = payload.encode("utf-8", errors="replace")
        max_bytes = max(1, int(get_settings().max_job_log_bytes))
        key = remove_prefix(path, "state://")
        with state_lock(key):
            log = (get_state_store().read_bytes(key) or b"") + encoded
            truncated = len(log) > max_bytes
            if truncated:
                log = log[-max_bytes:]
            get_state_store().write_bytes(key, log)
        job_id = remove_prefix(key, "job-logs/").split("/", 1)[0]
        _managed_store_update(
            "append_log",
            job_id,
            {"bytes": len(encoded), "truncated": truncated},
        )
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = message if message.endswith("\n") else message + "\n"
    max_bytes = max(1, int(get_settings().max_job_log_bytes))
    encoded = payload.encode("utf-8", errors="replace")
    with target.open("a+b") as handle:
        with contextlib.suppress(OSError):
            target.chmod(0o600)
        handle.write(encoded)
        handle.flush()
        truncated = _compact_log(handle, max_bytes)
    job_id = target.name.split("-attempt-", 1)[0]
    _managed_store_update(
        "append_log",
        job_id,
        {"bytes": len(encoded), "truncated": truncated},
    )


def _update_managed_progress(job_id: str, progress: dict[str, Any]) -> None:
    _managed_store_update(
        "update_progress",
        job_id,
        {"progress": dict(progress), "updated_at": _utc()},
    )


def _managed_store_update(
    operation: str,
    job_id: str,
    payload: dict[str, Any],
) -> None:
    for attempt in range(1, MANAGED_JOB_STORE_RETRY_ATTEMPTS + 1):
        try:
            with _store_transaction() as store:
                try:
                    job = _find_job(store, job_id)
                except KeyError:
                    if operation == "append_log":
                        return
                    raise
                _apply_managed_update(job, operation, payload)
            return
        except TimeoutError:
            if attempt == MANAGED_JOB_STORE_RETRY_ATTEMPTS:
                break
            audit(
                "managed_job_store_update_retry",
                job_id=job_id,
                operation=operation,
                attempt=attempt,
            )
            time.sleep(JOB_STORE_LOCK_RETRY_INTERVAL_S)
    if get_settings().state_backend != "file":
        raise TimeoutError(f"unable to update managed job state: {job_id}")
    _write_managed_deferred_update(job_id, operation, payload)


class ManagedJobContext:
    def __init__(self, job_id: str, log_path: str):
        self.job_id = job_id
        self.log_path = log_path

    async def log(self, message: str) -> None:
        await to_thread(_append_managed_log, self.log_path, message)

    async def update_progress(self, **progress: Any) -> None:
        await to_thread(_update_managed_progress, self.job_id, progress)


def _finish_managed_job(
    job_id: str,
    *,
    status: str,
    exit_code: int | None,
    error: str | None,
    result: dict[str, Any] | None = None,
) -> None:
    _managed_store_update(
        "finish",
        job_id,
        {
            "status": status,
            "completed_at": _utc(),
            "exit_code": exit_code,
            "error": error,
            "has_result": result is not None,
            "result": result,
        },
    )


async def _run_managed_job(
    job_id: str,
    kind: str,
    payload: dict[str, Any],
    log_path: str,
) -> None:
    context = ManagedJobContext(job_id, log_path)
    handler = _MANAGED_JOB_HANDLERS[kind]
    try:
        result = await handler(context, dict(payload))
    except asyncio.CancelledError:
        await to_thread(_append_managed_log, log_path, "job cancelled")
        await to_thread(
            _finish_managed_job,
            job_id,
            status="stopped",
            exit_code=None,
            error=None,
        )
        raise
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        await to_thread(_append_managed_log, log_path, error)
        await to_thread(
            _finish_managed_job,
            job_id,
            status="failed",
            exit_code=1,
            error=error,
        )
    else:
        await to_thread(
            _finish_managed_job,
            job_id,
            status="succeeded",
            exit_code=0,
            error=None,
            result=result,
        )
    finally:
        _MANAGED_JOB_TASKS.pop(job_id, None)


def _launch_managed_job(
    job_id: str,
    kind: str,
    payload: dict[str, Any],
    log_path: str,
) -> None:
    task = asyncio.create_task(
        _run_managed_job(job_id, kind, payload, log_path),
        name=f"managed-job-{job_id}",
    )
    _MANAGED_JOB_TASKS[job_id] = task


def lookup_job_idempotency(idempotency_key: str, action: str = "start") -> dict[str, Any]:
    """Read-only reconciliation by a native dedup record, never by name/ID guess."""
    if action not in {"start", "retry"}:
        raise ValueError("Unknown native job idempotency action")
    key_hash = _idempotency_key_hash(_normalize_idempotency_key(idempotency_key))
    with _store_transaction() as store:
        for job in store.get("jobs", []):
            if any(record.get("action") == action and record.get("key_hash") == key_hash
                   for record in job.get("idempotency_requests", []) if isinstance(record, dict)):
                return {"job_id": job["job_id"], "status": job.get("status")}
    return {"job_id": None, "status": "not_found"}


async def start_managed_job(
    kind: str,
    payload: dict[str, Any],
    *,
    name: str | None = None,
    command: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    normalized = kind.strip()
    if normalized not in _MANAGED_JOB_HANDLERS:
        raise ValueError(f"unknown managed job kind: {normalized}")
    idempotency_key = _normalize_idempotency_key(idempotency_key)
    fingerprint = _idempotency_fingerprint("start", {"kind": normalized, "payload": payload})
    if idempotency_key is not None:
        with _store_transaction() as store:
            existing = _find_idempotent_job(store, action="start", key=idempotency_key,
                                            fingerprint=fingerprint)
            if existing is not None:
                return _public_job(existing)
    job_id = _new_job_id()
    display_name = name or f"{normalized}-{job_id}"
    if get_settings().stateless_controller:
        log_path = f"state://job-logs/{job_id}/1.log"
        get_state_store().write_bytes(remove_prefix(log_path, "state://"), b"")
    else:
        paths = _attempt_paths(job_id, 1)
        _private_write_text(paths["log"], "")
        log_path = str(paths["log"])
    now = _utc()
    job = {
        "job_id": job_id,
        "kind": "managed",
        "managed_kind": normalized,
        "managed_payload": dict(payload),
        "name": display_name,
        "status": "running",
        "command": command or normalized,
        "cwd": ".",
        "session_id": None,
        "backend": "managed",
        "command_path": None,
        "log_path": log_path,
        "status_path": None,
        "created_at": now,
        "updated_at": now,
        "last_started_at": now,
        "completed_at": None,
        "exit_code": None,
        "error": None,
        "log_truncated": False,
        "output_bytes": 0,
        "attempts": 1,
    }
    try:
        with _store_transaction() as store:
            existing = _find_idempotent_job(store, action="start", key=idempotency_key,
                                            fingerprint=fingerprint)
            if existing is None:
                _record_idempotency_request(job, action="start", key=idempotency_key,
                                            fingerprint=fingerprint)
                store["jobs"].append(job)
        if existing is not None:
            _remove_attempt_files(job_id)
            return _public_job(existing)
        _launch_managed_job(job_id, normalized, payload, log_path)
    except BaseException:
        _remove_attempt_files(job_id)
        with contextlib.suppress(Exception), _store_transaction() as store:
            store["jobs"] = [row for row in store.get("jobs", []) if row.get("job_id") != job_id]
        raise
    audit("job_start", job_id=job_id, backend="managed", kind=normalized)
    return _public_job(job)


async def start_job(
    command: str,
    cwd: str = ".",
    name: str | None = None,
    idempotency_key: str | None = None,
    script_path: str | None = None,
    initial_call_lease_s: float | None = None,
) -> dict[str, Any]:
    idempotency_key = _normalize_idempotency_key(idempotency_key)
    request_fingerprint = _idempotency_fingerprint(
        "start", {"command": command, "cwd": cwd, "name": name}
    )
    if idempotency_key is not None:
        with _store_transaction() as store:
            existing = _find_idempotent_job(
                store,
                action="start",
                key=idempotency_key,
                fingerprint=request_fingerprint,
            )
            if existing is not None:
                return _public_job(existing)

    job_id = _new_job_id()
    display_name = name or job_id
    paths, runner_command = _prepare_attempt(job_id, 1, command, cwd)
    shell_name = _shell_safe_name(f"{display_name}-{job_id}")
    now = _utc()
    job = {
        "job_id": job_id,
        "name": display_name,
        "status": "starting",
        "command": command,
        "script_path": script_path,
        "cwd": cwd,
        "session_id": shell_name,
        "backend": None,
        "command_path": str(paths["command"]),
        "log_path": str(paths["log"]),
        "status_path": str(paths["status"]),
        "created_at": now,
        "updated_at": now,
        "last_started_at": None,
        "completed_at": None,
        "exit_code": None,
        "attempts": 1,
    }
    if initial_call_lease_s is not None:
        job["initial_call_lease_until"] = now + initial_call_lease_s
    operation_id = _begin_job_operation(job, "start")
    existing_job = None
    try:
        with _store_transaction() as store:
            existing_job = _find_idempotent_job(
                store,
                action="start",
                key=idempotency_key,
                fingerprint=request_fingerprint,
            )
            if existing_job is None:
                _record_idempotency_request(
                    job,
                    action="start",
                    key=idempotency_key,
                    fingerprint=request_fingerprint,
                )
                store["jobs"].append(job)
    except BaseException:
        _ACTIVE_JOB_OPERATIONS.discard(operation_id)
        _remove_attempt_files(job_id)
        raise
    if existing_job is not None:
        _ACTIVE_JOB_OPERATIONS.discard(operation_id)
        _remove_attempt_files(job_id)
        return _public_job(existing_job)

    try:
        try:
            start_task = asyncio.create_task(_launch_attempt(cwd, shell_name, runner_command, paths=paths))
            shell = await asyncio.shield(start_task)
        except asyncio.CancelledError:
            shell = await _settle_task_after_cancellation(start_task)
            cleanup = asyncio.create_task(
                _reconcile_cancelled_shell_start(
                    job_id,
                    operation_id,
                    str((shell or {}).get("session_id") or shell_name),
                    action="start",
                    shell=shell if isinstance(shell, dict) else None,
                )
            )
            await _settle_task_after_cancellation(cleanup)
            raise
        except Exception as exc:
            _remove_attempt_files(job_id)
            with _store_transaction() as store:
                current = _find_job(store, job_id)
                if (
                    current.get("status") == "starting"
                    and _job_operation_matches(current, operation_id)
                ):
                    _clear_job_operation(current)
                    current.pop("initial_call_lease_until", None)
                    current["status"] = "failed"
                    current["updated_at"] = _utc()
                    current["completed_at"] = current["updated_at"]
                    current["error"] = f"start failed: {type(exc).__name__}: {exc}"
            raise

        changed_while_starting = False
        try:
            with _store_transaction() as store:
                current = _find_job(store, job_id)
                if (
                    current.get("status") != "starting"
                    or not _job_operation_matches(current, operation_id)
                ):
                    changed_while_starting = True
                else:
                    started_at = _utc()
                    _clear_job_operation(current)
                    current.update(
                        {
                            "status": "running",
                            "session_id": shell["session_id"],
                            "backend": shell.get("backend"),
                            "updated_at": started_at,
                            "last_started_at": started_at,
                            "error": None,
                        }
                    )
                public_job = _public_job(current)
        except Exception:
            with contextlib.suppress(Exception):
                await kill_shell(str(shell["session_id"]))
            _remove_attempt_files(job_id)
            raise
        if changed_while_starting:
            with contextlib.suppress(Exception):
                await kill_shell(str(shell["session_id"]))
            _remove_attempt_files(job_id)
            raise RuntimeError(f"job changed while starting: {job_id}")
        audit("job_start", job_id=job_id, session=shell["session_id"], cwd=cwd)
        return public_job
    finally:
        _ACTIVE_JOB_OPERATIONS.discard(operation_id)


async def run_job_with_timeout(
    command: str,
    cwd: str = ".",
    timeout_s: int | None = None,
    max_output_bytes: int | None = None,
    *,
    script_path: Path | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Wait for a tracked command, leaving the *same* job running on timeout.

    The job must be persistent from the outset. Starting a fresh job after a
    conventional run_shell timeout could execute a mutation twice.
    """
    timeout = clamp_timeout(timeout_s)
    output_limit = _effective_output_limit(max_output_bytes)
    started = time.monotonic()
    job = await start_job(
        command,
        cwd,
        script_path=str(script_path) if script_path is not None else None,
        initial_call_lease_s=300,
        idempotency_key=idempotency_key,
    )
    job_id = str(job["job_id"])
    status_path = _attempt_paths(job_id, 1)["status"]
    deadline = started + timeout
    next_check = time.monotonic() + 0.5
    active_sessions: set[str] | None = None
    try:
        while _read_status_path(status_path) is None:
            now = time.monotonic()
            if now >= deadline:
                break
            if now >= next_check and job.get("session_id"):
                next_check = now + 0.5
                try:
                    active_sessions = _active_session_ids(await list_shells())
                except Exception:
                    active_sessions = None
                else:
                    if str(job["session_id"]) not in active_sessions:
                        break
            await asyncio.sleep(min(0.2, deadline - now))

        log_path = _attempt_paths(job_id, 1)["log"]
        with _store_transaction() as store:
            stored_job = _find_job(store, job_id)
            status_payload = _read_status(stored_job)
            if status_payload is not None:
                _apply_status_payload(stored_job, status_payload, _utc())
            elif (
                active_sessions is not None
                and str(job.get("session_id") or "") not in active_sessions
            ):
                _refresh_job_status(stored_job, active_sessions)
            current = _public_job(stored_job)
            output_bytes = _read_log_bytes(str(log_path))
            try:
                log_at_cap = log_path.stat().st_size >= max(1, get_settings().max_job_log_bytes)
            except OSError:
                log_at_cap = False
    finally:
        # Also release on an interrupted response; the runner itself remains durable.
        with _store_transaction() as store:
            for row in store.get("jobs", []):
                if row.get("job_id") == job_id:
                    row.pop("initial_call_lease_until", None)
                    break

    finished = current.get("status") in TERMINAL_STATUSES
    truncated = (
        bool(current.get("log_truncated"))
        or (not finished and log_at_cap)
        or len(output_bytes) > output_limit
    )
    output = output_bytes[-output_limit:].decode("utf-8", errors="replace")
    # Invalid source bytes may expand into multibyte replacement characters.
    encoded = output.encode("utf-8")
    if len(encoded) > output_limit:
        output = encoded[-output_limit:].decode("utf-8", errors="ignore")
    # The job runner combines both streams into its persistent log.
    return {
        "ok": finished and current.get("exit_code") == 0,
        "exit_code": current.get("exit_code") if finished else None,
        "timed_out": not finished,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "cwd": cwd,
        "command": command,
        "stdout": output,
        "stderr": "",
        "truncated": truncated,
        "job_id": job_id,
        "job_status": current.get("status"),
        "persisted": not finished,
    }


async def list_jobs(
    include_finished: bool = True,
    limit: int = JOB_LIST_DEFAULT_LIMIT,
    offset: int = 0,
    *,
    include_recent_failures: bool = False,
    active_sessions: set[str] | None = None,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), JOB_LIST_MAX_LIMIT))
    offset = max(0, int(offset))
    disable_local = get_settings().disable_local
    active: set[str] = set()
    if disable_local:
        listed_shells = True
    elif active_sessions is not None:
        active = set(active_sessions)
        listed_shells = True
    else:
        listed_shells = False
        if _jobs_need_shell_refresh(_load_store()):
            active = _active_session_ids(await list_shells())
            listed_shells = True
    while True:
        now = _utc()
        retry_shell_list = False
        with _store_transaction() as store:
            if not listed_shells and _jobs_need_shell_refresh(store):
                retry_shell_list = True
            else:
                jobs = [_refresh_job_status(job, active, now) for job in store.get("jobs", [])]
                store["jobs"] = jobs
                _prune_store(store)
                jobs = store["jobs"]
                visible_jobs = (
                    [job for job in jobs if job.get("kind") == "managed"]
                    if disable_local
                    else jobs
                )
                candidates = [
                    job
                    for job in visible_jobs
                    if include_finished or job.get("status") not in TERMINAL_STATUSES
                ]
                candidates.sort(
                    key=lambda job: (
                        job.get("status") not in TERMINAL_STATUSES,
                        float(job.get("created_at") or 0),
                    ),
                    reverse=True,
                )
                total = len(candidates)
                counts: dict[str, int] = {}
                known_statuses = TERMINAL_STATUSES | set(_REFRESHABLE_JOB_STATUSES)
                for job in visible_jobs:
                    status = str(job.get("status") or "unknown")
                    status = status if status in known_statuses else "unknown"
                    counts[status] = counts.get(status, 0) + 1

                recent_failures = (
                    [
                        _job_list_summary(job)
                        for job in sorted(
                            (
                                job for job in visible_jobs
                                if job.get("status") in {"failed", "lost"}
                                and now - float(job.get("updated_at") or job.get("created_at") or 0) <= 86_400
                            ),
                            key=lambda job: float(job.get("updated_at") or job.get("created_at") or 0),
                            reverse=True,
                        )[:3]
                    ]
                    if include_recent_failures
                    else None
                )
                extra = {"recent_failures": recent_failures} if recent_failures is not None else {}
                rows: list[dict[str, Any]] = []
                page_start = min(offset, total)
                for job in candidates[page_start : page_start + limit]:
                    row = _job_list_summary(job)
                    new_returned = len(rows) + 1
                    next_offset = page_start + new_returned
                    candidate_response = {
                        "jobs": [*rows, row],
                        "counts": counts,
                        "total": total,
                        "returned": new_returned,
                        "offset": page_start,
                        "next_offset": next_offset if next_offset < total else None,
                        "truncated": next_offset < total,
                        **extra,
                    }
                    if len(json.dumps(candidate_response, ensure_ascii=True).encode("utf-8")) > JOB_LIST_MAX_RESPONSE_BYTES:
                        break
                    rows.append(row)
        if not retry_shell_list:
            break
        active = _active_session_ids(await list_shells())
        listed_shells = True

    returned = len(rows)
    next_offset = page_start + returned
    return {
        "jobs": rows,
        "counts": counts,
        "total": total,
        "returned": returned,
        "offset": page_start,
        "next_offset": next_offset if next_offset < total else None,
        "truncated": next_offset < total,
        **extra,
    }


async def get_job(job_id: str) -> dict[str, Any]:
    active, listed_shells = await _active_sessions_for_job_id(job_id)
    while True:
        retry_shell_list = False
        with _store_transaction() as store:
            job = _find_job(store, job_id)
            if not listed_shells and _job_needs_shell_refresh(job):
                retry_shell_list = True
            else:
                job = _refresh_job_status(job, active)
                if get_settings().disable_local and job.get("kind") != "managed":
                    raise ValueError("local shell jobs are unavailable when local access is disabled")
                return {"job": _public_job(job)}
        if retry_shell_list:
            active = _active_session_ids(await list_shells())
            listed_shells = True


async def tail_job(job_id: str, lines: int = 200) -> dict[str, Any]:
    active, listed_shells = await _active_sessions_for_job_id(job_id)
    while True:
        retry_shell_list = False
        with _store_transaction() as store:
            job = _find_job(store, job_id)
            if not listed_shells and _job_needs_shell_refresh(job):
                retry_shell_list = True
            else:
                job = _refresh_job_status(job, active)
                if get_settings().disable_local and job.get("kind") != "managed":
                    raise ValueError("local shell jobs are unavailable when local access is disabled")
                public_job = _public_job(job)
                log_path = job.get("log_path")
                session_id = str(job.get("session_id") or "")
                status = str(job.get("status") or "")
        if not retry_shell_list:
            break
        active = _active_session_ids(await list_shells())
        listed_shells = True
    output = _read_log_tail(log_path, lines)
    if not output and status == "running" and public_job.get("backend") != "managed":
        try:
            tail = await read_shell(session_id, lines)
            output = str(tail.get("output", ""))
        except Exception:
            # A short command can exit between listing sessions and capturing
            # its pane. The capture failure is not a completion verdict.
            # Recheck the durable receipt and session state through the same
            # reconciliation path used by list/get, including receipt grace.
            active = _active_session_ids(await list_shells())
            with _store_transaction() as store:
                current = _find_job(store, job_id)
                if str(current.get("session_id") or "") == session_id:
                    _refresh_job_status(current, active)
                public_job = _public_job(current)
                log_path = current.get("log_path")
            output = _read_log_tail(log_path, lines)
    result = {"job": public_job, "output": output}
    if public_job.get("status") in TERMINAL_STATUSES:
        result["message"] = (
            f"job completed with exit code {public_job.get('exit_code')}"
            if public_job.get("exit_code") is not None
            else f"job is {public_job.get('status')}"
        )
    return result


async def _stop_managed_job(job_id: str) -> dict[str, Any]:
    with _store_transaction() as store:
        job = _refresh_job_status(_find_job(store, job_id), set())
        if job.get("status") != "running":
            return {"job": _public_job(job), "killed": False, "stderr": ""}
        job["status"] = "stopping"
        job["updated_at"] = _utc()

    task = _MANAGED_JOB_TASKS.get(job_id)
    killed = task is not None and not task.done()
    if killed:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    else:
        await to_thread(
            _finish_managed_job,
            job_id,
            status="stopped",
            exit_code=None,
            error=None,
        )

    with _store_transaction() as store:
        job = _find_job(store, job_id)
        if job.get("status") == "stopping":
            completed_at = _utc()
            job.update(
                {
                    "status": "stopped",
                    "updated_at": completed_at,
                    "completed_at": completed_at,
                    "exit_code": None,
                    "error": None,
                }
            )
        public_job = _public_job(job)
    audit("job_stop", job_id=job_id, backend="managed", killed=killed)
    return {"job": public_job, "killed": killed, "stderr": ""}


async def _retry_managed_job(
    job_id: str,
    *,
    idempotency_key: str | None = None,
    request_fingerprint: str | None = None,
) -> dict[str, Any]:
    request_fingerprint = request_fingerprint or _idempotency_fingerprint(
        "retry", {"job_id": job_id}
    )
    with _store_transaction() as store:
        existing = _find_idempotent_job(
            store,
            action="retry",
            key=idempotency_key,
            fingerprint=request_fingerprint,
        )
        if existing is not None:
            return _public_job(existing)
        job = _refresh_job_status(_find_job(store, job_id), set())
        if job.get("status") in {"starting", "running", "stopping", "retrying"}:
            raise RuntimeError(f"job is still active: {job_id}")
        kind = str(job.get("managed_kind") or "")
        if kind not in _MANAGED_JOB_HANDLERS:
            raise RuntimeError(f"managed job handler is unavailable: {kind}")
        payload = dict(job.get("managed_payload") or {})
        attempts = int(job.get("attempts") or 1) + 1
        if get_settings().stateless_controller:
            log_path = f"state://job-logs/{job_id}/{attempts}.log"
            get_state_store().write_bytes(remove_prefix(log_path, "state://"), b"")
        else:
            paths = _attempt_paths(job_id, attempts)
            _private_write_text(paths["log"], "")
            log_path = str(paths["log"])
        started_at = _utc()
        _record_idempotency_request(
            job,
            action="retry",
            key=idempotency_key,
            fingerprint=request_fingerprint,
        )
        job.update(
            {
                "status": "running",
                "updated_at": started_at,
                "last_started_at": started_at,
                "completed_at": None,
                "exit_code": None,
                "error": None,
                "log_path": log_path,
                "log_truncated": False,
                "output_bytes": 0,
                "attempts": attempts,
                "progress": None,
                "result": None,
            }
        )
        public_job = _public_job(job)
    _remove_attempt_files(job_id, keep_attempt=attempts)
    try:
        _launch_managed_job(job_id, kind, payload, log_path)
    except BaseException as exc:
        error = f"retry failed: {type(exc).__name__}: {exc}"
        await to_thread(
            _finish_managed_job,
            job_id,
            status="failed",
            exit_code=1,
            error=error,
        )
        raise
    audit("job_retry", job_id=job_id, backend="managed", attempts=attempts)
    return public_job


async def stop_job(job_id: str) -> dict[str, Any]:
    with _store_transaction() as store:
        job = _find_job(store, job_id)
        managed = job.get("kind") == "managed"
        if get_settings().disable_local and not managed:
            raise ValueError("local shell jobs are unavailable when local access is disabled")
    if managed:
        return await _stop_managed_job(job_id)
    active = _active_session_ids(await list_shells())
    session_id = ""
    operation_id = ""
    try:
        with _store_transaction() as store:
            job = _refresh_job_status(_find_job(store, job_id), active)
            if job.get("status") == "running":
                session_id = str(job.get("session_id") or "")
                job["status"] = "stopping"
                job["updated_at"] = _utc()
                operation_id = _begin_job_operation(job, "stop")
            else:
                return {
                    "job": _public_job(job),
                    "killed": False,
                    "stderr": "",
                }
    except BaseException:
        _ACTIVE_JOB_OPERATIONS.discard(operation_id)
        raise

    try:
        try:
            stop_task = asyncio.create_task(kill_shell(session_id))
            result = await asyncio.shield(stop_task)
        except asyncio.CancelledError:
            await _settle_task_after_cancellation(stop_task)
            cleanup = asyncio.create_task(
                _reconcile_cancelled_shell_stop(job_id, operation_id, session_id)
            )
            await _settle_task_after_cancellation(cleanup)
            raise
        except Exception as exc:
            still_active = True
            with contextlib.suppress(Exception):
                still_active = session_id in _active_session_ids(await list_shells())
            with _store_transaction() as store:
                job = _find_job(store, job_id)
                if (
                    job.get("status") == "stopping"
                    and str(job.get("session_id") or "") == session_id
                    and _job_operation_matches(job, operation_id)
                ):
                    job["status"] = "running" if still_active else "lost"
                    job["updated_at"] = _utc()
                    job["error"] = f"stop failed: {type(exc).__name__}: {exc}"
                    if not still_active:
                        job["completed_at"] = job["updated_at"]
                    _clear_job_operation(job)
            raise

        killed = bool(result.get("killed"))
        stderr = str(result.get("stderr") or "")
        still_active = False
        if not killed:
            still_active = True
            with contextlib.suppress(Exception):
                still_active = session_id in _active_session_ids(await list_shells())
        with _store_transaction() as store:
            job = _find_job(store, job_id)
            if (
                job.get("status") == "stopping"
                and str(job.get("session_id") or "") == session_id
                and _job_operation_matches(job, operation_id)
            ):
                if not killed and still_active:
                    job["status"] = "running"
                    job["updated_at"] = _utc()
                    job["completed_at"] = None
                    job["exit_code"] = None
                    job["error"] = f"stop failed: {stderr}" if stderr else "stop failed"
                else:
                    job["status"] = "stopped" if killed else "lost"
                    job["updated_at"] = _utc()
                    job["completed_at"] = job["updated_at"]
                    job["exit_code"] = None
                _clear_job_operation(job)
            public_job = _public_job(job)
        audit("job_stop", job_id=job_id, session=session_id, killed=killed)
        return {"job": public_job, "killed": killed, "stderr": stderr}
    finally:
        _ACTIVE_JOB_OPERATIONS.discard(operation_id)


def job_retry_machine_requirements(job_id: str) -> list[tuple[str, str]]:
    """Return persisted endpoints before an Agent retries a managed job.

    This does not execute or refresh the job. Unknown managed handlers need
    their own audited policy before they can be retried by an Agent.
    """
    with _store_transaction() as store:
        job = _find_job(store, job_id)
        if job.get("kind") != "managed":
            return []
        if job.get("managed_kind") != "transfer":
            raise PermissionError("Managed job has no audited Agent retry policy")
        payload = job.get("managed_payload") or {}
        return [(payload.get("source_machine") or "local", "read"),
                (payload.get("destination_machine") or "local", "write")]


async def retry_job(
    job_id: str, idempotency_key: str | None = None
) -> dict[str, Any]:
    idempotency_key = _normalize_idempotency_key(idempotency_key)
    request_fingerprint = _idempotency_fingerprint("retry", {"job_id": job_id})
    with _store_transaction() as store:
        job = _find_job(store, job_id)
        existing = _find_idempotent_job(
            store,
            action="retry",
            key=idempotency_key,
            fingerprint=request_fingerprint,
        )
        if existing is not None:
            return _public_job(existing)
        managed = job.get("kind") == "managed"
        if get_settings().disable_local and not managed:
            raise ValueError("local shell jobs are unavailable when local access is disabled")
    if managed:
        return await _retry_managed_job(
            job_id,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
        )
    active = _active_session_ids(await list_shells())
    operation_id = ""
    existing_job = None
    try:
        with _store_transaction() as store:
            existing_job = _find_idempotent_job(
                store,
                action="retry",
                key=idempotency_key,
                fingerprint=request_fingerprint,
            )
            if existing_job is None:
                job = _refresh_job_status(_find_job(store, job_id), active)
                if job.get("status") in {"starting", "running", "stopping", "retrying"}:
                    raise RuntimeError(f"job is still active: {job_id}")
                attempts = int(job.get("attempts") or 1) + 1
                command = str(job["command"])
                cwd = str(job.get("cwd") or ".")
                display_name = str(job.get("name") or job_id)
                shell_name = _shell_safe_name(f"{display_name}-{job_id}-{attempts}")
                _record_idempotency_request(
                    job,
                    action="retry",
                    key=idempotency_key,
                    fingerprint=request_fingerprint,
                )
                job.update(
                    {
                        "status": "retrying",
                        "updated_at": _utc(),
                        "pending_attempt": attempts,
                        "pending_session_name": shell_name,
                    }
                )
                operation_id = _begin_job_operation(job, "retry")
    except BaseException:
        _ACTIVE_JOB_OPERATIONS.discard(operation_id)
        raise
    if existing_job is not None:
        return _public_job(existing_job)

    paths: dict[str, Path] | None = None
    try:
        try:
            paths, runner_command = _prepare_attempt(job_id, attempts, command, cwd)
            with _store_transaction() as store:
                job = _find_job(store, job_id)
                if (
                    job.get("status") != "retrying"
                    or not _job_operation_matches(job, operation_id)
                ):
                    raise RuntimeError(f"job changed while preparing retry: {job_id}")
                job.update(
                    {
                        "pending_command_path": str(paths["command"]),
                        "pending_log_path": str(paths["log"]),
                        "pending_status_path": str(paths["status"]),
                    }
                )
            start_task = asyncio.create_task(_launch_attempt(cwd, shell_name, runner_command, paths=paths))
            shell = await asyncio.shield(start_task)
        except asyncio.CancelledError:
            shell = await _settle_task_after_cancellation(start_task)
            cleanup = asyncio.create_task(
                _reconcile_cancelled_shell_start(
                    job_id,
                    operation_id,
                    str((shell or {}).get("session_id") or shell_name),
                    action="retry",
                    shell=shell if isinstance(shell, dict) else None,
                    paths=paths,
                )
            )
            await _settle_task_after_cancellation(cleanup)
            raise
        except Exception as exc:
            _remove_attempt_paths(paths)
            with _store_transaction() as store:
                job = _find_job(store, job_id)
                if (
                    job.get("status") == "retrying"
                    and _job_operation_matches(job, operation_id)
                ):
                    _clear_pending_retry(job)
                    _clear_job_operation(job)
                    job["status"] = "failed"
                    job["updated_at"] = _utc()
                    job["completed_at"] = job["updated_at"]
                    job["error"] = f"retry failed: {type(exc).__name__}: {exc}"
            raise

        now = _utc()
        changed_while_retrying = False
        try:
            with _store_transaction() as store:
                job = _find_job(store, job_id)
                if (
                    job.get("status") != "retrying"
                    or not _job_operation_matches(job, operation_id)
                ):
                    changed_while_retrying = True
                else:
                    _clear_pending_retry(job)
                    _clear_job_operation(job)
                    job.update(
                        {
                            "status": "running",
                            "session_id": shell["session_id"],
                            "backend": shell.get("backend"),
                            "command_path": str(paths["command"]),
                            "log_path": str(paths["log"]),
                            "status_path": str(paths["status"]),
                            "updated_at": now,
                            "last_started_at": now,
                            "completed_at": None,
                            "exit_code": None,
                            "error": None,
                            "log_truncated": False,
                            "output_bytes": 0,
                            "attempts": attempts,
                        }
                    )
                public_job = _public_job(job)
        except Exception as exc:
            with contextlib.suppress(Exception):
                await kill_shell(str(shell["session_id"]))
            _remove_attempt_paths(paths)
            with contextlib.suppress(Exception), _store_transaction() as store:
                job = _find_job(store, job_id)
                if (
                    job.get("status") == "retrying"
                    and _job_operation_matches(job, operation_id)
                ):
                    _clear_pending_retry(job)
                    _clear_job_operation(job)
                    job["status"] = "failed"
                    job["updated_at"] = _utc()
                    job["completed_at"] = job["updated_at"]
                    job["error"] = f"retry commit failed: {type(exc).__name__}: {exc}"
            raise
        if changed_while_retrying:
            with contextlib.suppress(Exception):
                await kill_shell(str(shell["session_id"]))
            _remove_attempt_paths(paths)
            raise RuntimeError(f"job changed while retrying: {job_id}")
        _remove_attempt_files(job_id, keep_attempt=attempts)
        audit(
            "job_retry",
            job_id=job_id,
            session=shell["session_id"],
            attempts=attempts,
        )
        return public_job
    finally:
        _ACTIVE_JOB_OPERATIONS.discard(operation_id)


def _runner_shell_args(shell: str, command: str) -> list[str]:
    name = Path(shell).name.lower()
    powershell = "power" + "shell"
    if name in {powershell + ".exe", powershell, "pwsh.exe", "pwsh"}:
        return [shell, "-NoProfile", "-NonInteractive", "-Command", command]
    if name in {"cmd.exe", "cmd"}:
        return [shell, "/S", "/C", command]
    return [shell, "-lc", command]


def _compact_log(handle: BinaryIO, max_bytes: int) -> bool:
    handle.flush()
    size = handle.tell()
    if size <= max_bytes:
        return False
    handle.seek(max(0, size - max_bytes))
    tail = handle.read(max_bytes)
    handle.seek(0)
    handle.write(tail)
    handle.truncate()
    handle.seek(0, os.SEEK_END)
    handle.flush()
    return True


def _encode_runner_env_policy(values: list[str]) -> str:
    payload = json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def _parse_runner_env_policy(raw: str, label: str) -> list[str]:
    try:
        decoded = base64.b64decode(
            raw.encode("ascii"), altchars=b"-_", validate=True
        ).decode("utf-8")
        value = json.loads(decoded)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} must be a URL-safe Base64 JSON string list") from exc
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a URL-safe Base64 JSON string list")
    return value


def _write_runner_status(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    try:
        _private_write_text(temporary, json.dumps(payload, indent=2, sort_keys=True))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def run_job_runner_cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--command-file", required=True)
    parser.add_argument("--log-file", required=True)
    parser.add_argument("--status-file", required=True)
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--shell", required=True)
    parser.add_argument("--max-log-bytes", type=int, required=True)
    parser.add_argument(
        "--env-blocklist-b64",
        default=_encode_runner_env_policy(["CLOUDFLARE_TUNNEL_TOKEN"]),
    )
    parser.add_argument(
        "--env-blocked-prefixes-b64",
        default=_encode_runner_env_policy(["LOCAL_SHELL_MCP_", "DOCKER_"]),
    )
    args = parser.parse_args(argv)

    command_path = Path(args.command_file)
    log_path = Path(args.log_file)
    status_path = Path(args.status_file)
    max_log_bytes = max(1, int(args.max_log_bytes))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    output_bytes = 0
    truncated = False
    exit_code: int | None = None
    error: str | None = None
    process: subprocess.Popen[bytes] | None = None
    prev_handlers: dict[int, Any] = {}

    def _handle_termination(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    for sig_name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(ValueError, OSError):
                prev_handlers[sig] = signal.signal(sig, _handle_termination)

    try:
        command = command_path.read_text(encoding="utf-8")
        blocked_names = _parse_runner_env_policy(
            args.env_blocklist_b64, "env blocklist"
        )
        blocked_prefixes = _parse_runner_env_policy(
            args.env_blocked_prefixes_b64, "env blocked prefixes"
        )
        # Like one-shot CMD, preserve the command tail instead of applying
        # C-runtime argv quoting. Popen accepts a raw string on Windows.
        launch_args: list[str] | str = _runner_shell_args(args.shell, command)
        if sys.platform == "win32" and Path(args.shell).name.lower() in {"cmd", "cmd.exe"}:
            launch_args = windows_cmd_command_line(args.shell, command)
        popen_kwargs = managed_process_kwargs()
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(  # noqa: S603
            launch_args,
            cwd=args.cwd,
            env=filtered_subprocess_env(blocked_names, blocked_prefixes),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **popen_kwargs,
        )
        if process.stdout is None:
            raise RuntimeError("job process did not expose stdout")
        with log_path.open("w+b") as log:
            with contextlib.suppress(OSError):
                log_path.chmod(0o600)
            while True:
                # BufferedReader.read(n) waits for n bytes or EOF, so short
                # progress messages otherwise remain invisible until exit.
                chunk = process.stdout.read1(65536)
                if not chunk:
                    break
                output_bytes += len(chunk)
                # A Windows scheduled Worker uses pythonw.exe without stdio.
                # The job log remains authoritative even without stdout.
                output_stream = getattr(sys.stdout, "buffer", None)
                if output_stream is not None:
                    try:
                        output_stream.write(chunk)
                        output_stream.flush()
                    except (BrokenPipeError, OSError):
                        if sys.stdout is sys.__stdout__:
                            with contextlib.suppress(OSError):
                                devnull = os.open(os.devnull, os.O_WRONLY)
                                os.dup2(devnull, 1)
                                os.close(devnull)
                log.write(chunk)
                log.flush()
                if log.tell() > max_log_bytes * 2:
                    truncated = _compact_log(log, max_log_bytes) or truncated
            exit_code = process.wait()
            truncated = _compact_log(log, max_log_bytes) or truncated
    except BaseException as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        if sys.stderr is not None:
            with contextlib.suppress(BrokenPipeError, OSError):
                print(error, file=sys.stderr, flush=True)
        if isinstance(exc, SystemExit) and isinstance(exc.code, int):
            exit_code = exc.code
        elif exit_code is None:
            exit_code = 127
    finally:
        poll = getattr(process, "poll", None)
        if process is not None and callable(poll) and poll() is None:
            pid = getattr(process, "pid", None)
            for sig_name, method in (("SIGTERM", "terminate"), ("SIGKILL", "kill")):
                if sys.platform != "win32" and isinstance(pid, int):
                    with contextlib.suppress(OSError):
                        os.killpg(pid, getattr(signal, sig_name))
                else:
                    with contextlib.suppress(OSError, AttributeError):
                        getattr(process, method)()
                with contextlib.suppress(subprocess.TimeoutExpired, OSError, AttributeError):
                    process.wait(timeout=1.0)
                    break
        for sig, handler in prev_handlers.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, handler)
        _write_runner_status(
            status_path,
            {
                "completed_at": _utc(),
                "exit_code": exit_code,
                "error": error,
                "log_truncated": truncated,
                "output_bytes": output_bytes,
            },
        )
    raise SystemExit(exit_code if exit_code is not None else 127)
