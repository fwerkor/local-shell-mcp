from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .audit import audit
from .fs_ops import relative_display, resolve_path
from .settings import controller_base_url as _public_base_url
from .settings import get_settings
from .transfer_ops import (
    MAX_HTTP_TRANSFER_CHUNK_BYTES,
    transfer_abort_write,
    transfer_begin_write,
    transfer_finish_verified_write,
    transfer_finish_write,
    transfer_mark_complete_write,
    transfer_prepare_stream_write,
    transfer_refresh_stream_write,
    transfer_write_bytes,
)
from .transfer_ops import (
    MAX_TRANSFER_CHUNK_BYTES as _LEGACY_MAX_TRANSFER_CHUNK_BYTES,
)

MAX_TRANSFER_CHUNK_BYTES = _LEGACY_MAX_TRANSFER_CHUNK_BYTES

REMOTE_TRANSFER_PREFIX = "/remote/transfer"
REMOTE_TRANSFER_UPLOAD_PREFIX = f"{REMOTE_TRANSFER_PREFIX}/upload/"
REMOTE_TRANSFER_DOWNLOAD_PREFIX = f"{REMOTE_TRANSFER_PREFIX}/download/"
_TRANSFER_CHUNK_BYTES = 1024 * 1024
_STREAM_LEASE_REFRESH_INTERVAL_S = 60.0
_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
_RANGE_RE = re.compile(r"^bytes=(\d+)-(\d*)$")
_TICKET_LOCK = threading.RLock()
_ACTIVE_SNAPSHOT_PATHS: set[str] = set()
_ORPHAN_PRUNE_INTERVAL_S = 60.0
_LAST_ORPHAN_PRUNE_AT = 0.0


@dataclass
class _TransferTicket:
    token: str
    direction: Literal["upload", "download"]
    path: str
    expected_bytes: int
    expected_sha256: str | None
    overwrite: bool
    created_at: float
    expires_at: float
    display_path: str | None = None
    cleanup_path: str | None = None
    claimed: bool = False
    transfer_id: str | None = None
    received_bytes: int = 0
    completed_data: dict[str, Any] | None = None
    transport: str = "http-chunks"
    digest_hasher: Any | None = None
    source_handle: Any | None = None
    source_identity: tuple[int, int, int, int, int] | None = None
    report_download_completion: bool = False


_TICKETS: dict[str, _TransferTicket] = {}


def _now() -> float:
    return time.time()


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _ticket_ttl_s() -> int:
    return max(60, int(get_settings().remote_job_timeout_s))


def _validate_expected(expected_bytes: int, expected_sha256: str) -> tuple[int, str]:
    size = int(expected_bytes)
    digest = str(expected_sha256).lower()
    if size < 0:
        raise ValueError("expected_bytes must be >= 0")
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ValueError("expected_sha256 must be a SHA-256 digest")
    return size, digest


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _cleanup_ticket_file(ticket: _TransferTicket) -> None:
    if ticket.direction == "upload" and ticket.transfer_id:
        with contextlib.suppress(Exception):
            transfer_abort_write(ticket.path, ticket.transfer_id)
        ticket.transfer_id = None
    if ticket.source_handle is not None:
        with contextlib.suppress(Exception):
            ticket.source_handle.close()
        ticket.source_handle = None
    if not ticket.cleanup_path:
        return
    cleanup = Path(ticket.cleanup_path)
    if ticket.source_identity is not None:
        try:
            current = cleanup.stat()
        except OSError:
            return
        if (current.st_dev, current.st_ino) != ticket.source_identity[:2]:
            return
    with contextlib.suppress(OSError):
        cleanup.unlink(missing_ok=True)


def _prune_orphan_download_snapshots_locked(now: float) -> None:
    directory = get_settings().state_dir / "remote-transfers"
    if not directory.is_dir():
        return
    referenced = {
        str(Path(ticket.cleanup_path))
        for ticket in _TICKETS.values()
        if ticket.cleanup_path
    }
    referenced.update(_ACTIVE_SNAPSHOT_PATHS)
    cutoff = now - _ticket_ttl_s()
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for path in entries:
        try:
            if not path.is_file() or str(path) in referenced:
                continue
            if path.suffix != ".bin" and not path.name.endswith(".tmp"):
                continue
            if path.stat().st_mtime > cutoff:
                continue
            path.unlink(missing_ok=True)
        except OSError:
            continue


def _prune_locked(now: float | None = None) -> None:
    current = _now() if now is None else now
    for token, ticket in list(_TICKETS.items()):
        if ticket.expires_at <= current and not ticket.claimed:
            removed = _TICKETS.pop(token, None)
            if removed is not None:
                _cleanup_ticket_file(removed)


def _maybe_prune_orphan_download_snapshots_locked(now: float) -> None:
    global _LAST_ORPHAN_PRUNE_AT
    if _LAST_ORPHAN_PRUNE_AT and now < _LAST_ORPHAN_PRUNE_AT + _ORPHAN_PRUNE_INTERVAL_S:
        return
    _LAST_ORPHAN_PRUNE_AT = now
    _prune_orphan_download_snapshots_locked(now)


def _create_ticket(
    direction: Literal["upload", "download"],
    path: Path,
    expected_bytes: int,
    expected_sha256: str | None,
    overwrite: bool,
    *,
    token: str | None = None,
    display_path: Path | None = None,
    cleanup_path: Path | None = None,
    transfer_id: str | None = None,
    source_handle: Any | None = None,
    source_identity: tuple[int, int, int, int, int] | None = None,
    report_download_completion: bool = False,
) -> dict[str, Any]:
    size = int(expected_bytes)
    if size < 0:
        raise ValueError("expected_bytes must be >= 0")
    digest = None
    if expected_sha256 is not None:
        _, digest = _validate_expected(size, expected_sha256)
    token = token or secrets.token_urlsafe(32)
    now = _now()
    ticket = _TransferTicket(
        token=token,
        direction=direction,
        path=str(path),
        expected_bytes=size,
        expected_sha256=digest,
        overwrite=bool(overwrite),
        created_at=now,
        expires_at=now + _ticket_ttl_s(),
        display_path=str(display_path or path),
        cleanup_path=str(cleanup_path) if cleanup_path is not None else None,
        transfer_id=transfer_id,
        source_handle=source_handle,
        source_identity=source_identity,
        report_download_completion=report_download_completion,
    )
    with _TICKET_LOCK:
        _prune_locked(now)
        _maybe_prune_orphan_download_snapshots_locked(now)
        _TICKETS[token] = ticket
    audit(
        "remote_transfer_ticket_created",
        direction=direction,
        path=relative_display(Path(ticket.display_path or ticket.path)),
        bytes=size,
        token_id=_token_id(token),
    )
    return {
        "token": token,
        "url": f"{_public_base_url()}{REMOTE_TRANSFER_PREFIX}/{direction}/{token}",
        "path": relative_display(Path(ticket.display_path or ticket.path)),
        "bytes": size,
        "sha256": digest,
        "expires_at": ticket.expires_at,
    }


def create_upload_ticket(
    destination_path: str,
    expected_bytes: int,
    expected_sha256: str | None,
    overwrite: bool = True,
) -> dict[str, Any]:
    destination = resolve_path(destination_path, follow_final_symlink=False)
    begin = transfer_begin_write(str(destination), overwrite, expected_bytes)
    try:
        return _create_ticket(
            "upload",
            destination,
            expected_bytes,
            expected_sha256,
            overwrite,
            transfer_id=begin["transfer_id"],
        )
    except Exception:
        transfer_abort_write(str(destination), begin["transfer_id"])
        raise


def _download_snapshot_path(token: str) -> Path:
    directory = get_settings().state_dir / "remote-transfers"
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        directory.chmod(0o700)
    return directory / f"{hashlib.sha256(token.encode('utf-8')).hexdigest()}.bin"


def _create_download_snapshot(
    source: Path, token: str, expected_bytes: int, expected_sha256: str
) -> Path:
    snapshot = _download_snapshot_path(token)
    temporary = snapshot.with_name(snapshot.name + f".{secrets.token_hex(8)}.tmp")
    digest = hashlib.sha256()
    completed = False
    with _TICKET_LOCK:
        _ACTIVE_SNAPSHOT_PATHS.update((str(temporary), str(snapshot)))
    try:
        with source.open("rb") as source_handle, temporary.open("xb") as output:
            before = os.fstat(source_handle.fileno())
            if before.st_size != expected_bytes:
                raise ValueError(
                    f"size mismatch: expected {expected_bytes}, got {before.st_size}"
                )
            while chunk := source_handle.read(_TRANSFER_CHUNK_BYTES):
                digest.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
            after = os.fstat(source_handle.fileno())
            identity_before = (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            identity_after = (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            )
            if identity_before != identity_after:
                raise RuntimeError("source changed while creating remote transfer snapshot")
        if digest.hexdigest() != expected_sha256:
            raise ValueError("file sha256 mismatch")
        with contextlib.suppress(OSError):
            temporary.chmod(0o600)
        os.replace(temporary, snapshot)
        completed = True
        return snapshot
    finally:
        with _TICKET_LOCK:
            _ACTIVE_SNAPSHOT_PATHS.discard(str(temporary))
            if not completed:
                _ACTIVE_SNAPSHOT_PATHS.discard(str(snapshot))
        temporary.unlink(missing_ok=True)


def create_download_ticket(
    source_path: str,
    expected_bytes: int,
    expected_sha256: str,
) -> dict[str, Any]:
    size, digest = _validate_expected(expected_bytes, expected_sha256)
    source = resolve_path(source_path, must_exist=True)
    if not source.is_file():
        raise ValueError(f"source is not a file: {source_path}")
    token = secrets.token_urlsafe(32)
    snapshot = _create_download_snapshot(source, token, size, digest)
    try:
        return _create_ticket(
            "download",
            snapshot,
            size,
            digest,
            False,
            token=token,
            display_path=source,
            cleanup_path=snapshot,
        )
    except Exception:
        snapshot.unlink(missing_ok=True)
        raise
    finally:
        with _TICKET_LOCK:
            _ACTIVE_SNAPSHOT_PATHS.discard(str(snapshot))


def create_stream_download_ticket(
    source_path: str,
    expected_bytes: int | None = None,
    expected_sha256: str | None = None,
    *,
    cleanup_source: bool = False,
) -> dict[str, Any]:
    """Create a one-shot ticket bound to one open source file.

    The source is not pre-hashed. Its SHA-256 is computed while the HTTP
    response is streamed, so the source file is read only once.
    """

    if (expected_bytes is None) != (expected_sha256 is None):
        raise ValueError("expected_bytes and expected_sha256 must be provided together")
    expected_size = None if expected_bytes is None else int(expected_bytes)
    if expected_size is not None and expected_size < 0:
        raise ValueError("expected_bytes must be >= 0")
    expected_digest = None
    if expected_sha256 is not None:
        assert expected_size is not None
        _, expected_digest = _validate_expected(expected_size, expected_sha256)

    source = resolve_path(source_path, must_exist=True)
    handle = source.open("rb")
    try:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"source is not a file: {source_path}")
        if expected_size is not None and before.st_size != expected_size:
            raise ValueError(f"size mismatch: expected {expected_size}, got {before.st_size}")
        return _create_ticket(
            "download",
            source,
            before.st_size,
            expected_digest,
            False,
            display_path=source,
            cleanup_path=source if cleanup_source else None,
            source_handle=handle,
            source_identity=_file_identity(before),
            report_download_completion=expected_digest is None,
        )
    except Exception:
        handle.close()
        raise


def revoke_transfer_ticket(token: str) -> dict[str, Any]:
    with _TICKET_LOCK:
        removed = _TICKETS.pop(token, None)
    if removed is not None:
        _cleanup_ticket_file(removed)
        audit(
            "remote_transfer_ticket_revoked",
            direction=removed.direction,
            token_id=_token_id(token),
        )
    return {"revoked": removed is not None}


def shutdown_transfer_tickets() -> int:
    with _TICKET_LOCK:
        tickets = list(_TICKETS.values())
        _TICKETS.clear()
    for ticket in tickets:
        _cleanup_ticket_file(ticket)
    return len(tickets)


def _claim_ticket(token: str, direction: Literal["upload", "download"]) -> _TransferTicket:
    with _TICKET_LOCK:
        _prune_locked()
        ticket = _TICKETS.get(token)
        if ticket is None:
            raise FileNotFoundError("transfer ticket does not exist or has expired")
        if ticket.direction != direction:
            raise PermissionError("transfer ticket direction mismatch")
        if ticket.direction == "download" and ticket.completed_data is not None:
            raise FileNotFoundError("transfer ticket has already completed")
        if ticket.claimed:
            raise RuntimeError("transfer ticket is already in use")
        ticket.claimed = True
        return ticket


def _release_ticket(token: str) -> None:
    with _TICKET_LOCK:
        ticket = _TICKETS.get(token)
        if ticket is not None:
            ticket.claimed = False
            ticket.expires_at = _now() + _ticket_ttl_s()


def _upload_ticket_data(ticket: _TransferTicket) -> dict[str, Any]:
    if ticket.completed_data is not None:
        return dict(ticket.completed_data)
    return {
        "path": relative_display(Path(ticket.display_path or ticket.path)),
        "bytes": ticket.expected_bytes,
        "sha256": ticket.expected_sha256,
        "received_bytes": ticket.received_bytes,
        "completed": False,
        "staged": (
            ticket.transfer_id is not None
            and ticket.received_bytes == ticket.expected_bytes
            and ticket.expected_sha256 is not None
        ),
        "transport": ticket.transport,
    }


def get_upload_ticket_status(token: str) -> dict[str, Any]:
    with _TICKET_LOCK:
        _prune_locked()
        ticket = _TICKETS.get(token)
        if ticket is None:
            raise FileNotFoundError("transfer ticket does not exist or has expired")
        if ticket.direction != "upload":
            raise PermissionError("transfer ticket direction mismatch")
        ticket.expires_at = _now() + _ticket_ttl_s()
        return _upload_ticket_data(ticket)


def get_download_ticket_status(token: str) -> dict[str, Any]:
    with _TICKET_LOCK:
        _prune_locked()
        ticket = _TICKETS.get(token)
        if ticket is None:
            raise FileNotFoundError("transfer ticket does not exist or has expired")
        if ticket.direction != "download":
            raise PermissionError("transfer ticket direction mismatch")
        ticket.expires_at = _now() + _ticket_ttl_s()
        if ticket.completed_data is not None:
            return dict(ticket.completed_data)
        return {
            "path": relative_display(Path(ticket.display_path or ticket.path)),
            "bytes": ticket.expected_bytes,
            "sha256": ticket.expected_sha256,
            "received_bytes": ticket.received_bytes,
            "completed": False,
            "transport": ticket.transport,
        }


def _complete_upload_ticket(
    token: str,
    ticket: _TransferTicket,
    finish: dict[str, Any],
    *,
    transport: str | None = None,
) -> dict[str, Any]:
    completed_transport = transport or ticket.transport
    data = {
        "path": finish["path"],
        "bytes": finish["bytes"],
        "sha256": finish["sha256"],
        "received_bytes": finish["bytes"],
        "completed": True,
        "transport": completed_transport,
    }
    with _TICKET_LOCK:
        ticket.transfer_id = None
        ticket.received_bytes = finish["bytes"]
        ticket.completed_data = data
        ticket.transport = completed_transport
        ticket.claimed = False
        ticket.expires_at = _now() + _ticket_ttl_s()
    audit(
        "remote_transfer_completed",
        direction="upload",
        path=finish["path"],
        bytes=finish["bytes"],
        token_id=_token_id(token),
    )
    return data


def _write_upload_chunk(
    ticket: _TransferTicket,
    start: int,
    end: int,
    payload: bytes,
) -> None:
    if ticket.transfer_id is None:
        raise RuntimeError("upload transaction is unavailable")
    transfer_write_bytes(ticket.path, ticket.transfer_id, start, payload)
    with _TICKET_LOCK:
        ticket.received_bytes = end
        ticket.expires_at = _now() + _ticket_ttl_s()


def _finish_upload_transaction(token: str, ticket: _TransferTicket) -> dict[str, Any]:
    if ticket.transfer_id is None:
        raise RuntimeError("upload transaction is unavailable")
    if ticket.expected_sha256 is None:
        raise RuntimeError("upload transaction has no verified digest")
    finish = transfer_finish_write(
        ticket.path,
        ticket.transfer_id,
        ticket.expected_bytes,
        ticket.expected_sha256,
    )
    return _complete_upload_ticket(token, ticket, finish)


def finalize_upload_ticket(token: str, expected_sha256: str) -> dict[str, Any]:
    ticket = _claim_ticket(token, "upload")
    try:
        if ticket.completed_data is not None:
            data = _upload_ticket_data(ticket)
            _release_ticket(token)
            return data
        if ticket.transfer_id is None:
            raise RuntimeError("upload transaction is unavailable")
        if ticket.received_bytes != ticket.expected_bytes:
            raise ValueError("upload transaction is incomplete")
        _, digest = _validate_expected(ticket.expected_bytes, expected_sha256)
        if ticket.expected_sha256 is None or ticket.expected_sha256 != digest:
            raise ValueError("streamed upload checksum mismatch")
        finish = transfer_finish_write(
            ticket.path,
            ticket.transfer_id,
            ticket.expected_bytes,
            digest,
        )
        return _complete_upload_ticket(token, ticket, finish, transport="http-stream")
    except Exception:
        _release_ticket(token)
        raise


async def _refresh_stream_write_leases(path: str, transfer_id: str) -> None:
    while True:
        await asyncio.sleep(_STREAM_LEASE_REFRESH_INTERVAL_S)
        await asyncio.to_thread(transfer_refresh_stream_write, path, transfer_id)


async def _stream_full_upload(
    request: Request,
    token: str,
    ticket: _TransferTicket,
) -> dict[str, Any]:
    if ticket.transfer_id is None:
        raise RuntimeError("upload transaction is unavailable")
    prepared = await asyncio.to_thread(
        transfer_prepare_stream_write,
        ticket.path,
        ticket.transfer_id,
    )
    temporary = Path(str(prepared["temp_path"]))
    digest = hashlib.sha256()
    received = 0
    pending = bytearray()
    with _TICKET_LOCK:
        ticket.received_bytes = 0
        ticket.transport = "http-stream"
        ticket.expires_at = _now() + _ticket_ttl_s()
    handle = await asyncio.to_thread(temporary.open, "r+b")
    lease_task = asyncio.create_task(_refresh_stream_write_leases(ticket.path, ticket.transfer_id))
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            received += len(chunk)
            if received > ticket.expected_bytes:
                raise ValueError("upload exceeds declared size")
            digest.update(chunk)
            if len(chunk) >= _TRANSFER_CHUNK_BYTES:
                if pending:
                    block = bytes(pending)
                    pending.clear()
                    await asyncio.to_thread(handle.write, block)
                await asyncio.to_thread(handle.write, chunk)
            else:
                pending.extend(chunk)
                if len(pending) >= _TRANSFER_CHUNK_BYTES:
                    block = bytes(pending)
                    pending.clear()
                    await asyncio.to_thread(handle.write, block)
            with _TICKET_LOCK:
                ticket.received_bytes = received
                ticket.expires_at = _now() + _ticket_ttl_s()
        if pending:
            await asyncio.to_thread(handle.write, bytes(pending))
        await asyncio.to_thread(handle.flush)
    finally:
        lease_task.cancel()
        try:
            with contextlib.suppress(asyncio.CancelledError):
                await lease_task
        finally:
            await asyncio.to_thread(handle.close)

    if received != ticket.expected_bytes:
        raise ValueError(f"size mismatch: expected {ticket.expected_bytes}, got {received}")
    actual_digest = digest.hexdigest()
    if ticket.expected_sha256 is None:
        await asyncio.to_thread(
            transfer_mark_complete_write,
            ticket.path,
            ticket.transfer_id,
        )
        with _TICKET_LOCK:
            ticket.expected_sha256 = actual_digest
            ticket.received_bytes = received
            ticket.transport = "http-stream"
            ticket.claimed = False
            ticket.expires_at = _now() + _ticket_ttl_s()
        return _upload_ticket_data(ticket)
    finish = await asyncio.to_thread(
        transfer_finish_verified_write,
        ticket.path,
        ticket.transfer_id,
        ticket.expected_bytes,
        ticket.expected_sha256,
        actual_digest,
    )
    return _complete_upload_ticket(token, ticket, finish, transport="http-stream")


def _complete_ticket(token: str) -> None:
    with _TICKET_LOCK:
        ticket = _TICKETS.pop(token, None)
    if ticket is not None:
        _cleanup_ticket_file(ticket)
        audit(
            "remote_transfer_completed",
            direction=ticket.direction,
            path=relative_display(Path(ticket.path)),
            bytes=ticket.expected_bytes,
            token_id=_token_id(token),
        )


def _complete_download_ticket(token: str, ticket: _TransferTicket, digest: str) -> None:
    if not ticket.report_download_completion:
        _complete_ticket(token)
        return
    data = {
        "path": relative_display(Path(ticket.display_path or ticket.path)),
        "bytes": ticket.expected_bytes,
        "sha256": digest,
        "received_bytes": ticket.expected_bytes,
        "completed": True,
        "transport": "http-stream",
    }
    with _TICKET_LOCK:
        ticket.expected_sha256 = digest
        ticket.received_bytes = ticket.expected_bytes
        ticket.completed_data = data
        ticket.transport = "http-stream"
        ticket.claimed = False
        ticket.expires_at = _now() + _ticket_ttl_s()
    if ticket.source_handle is not None:
        with contextlib.suppress(Exception):
            ticket.source_handle.close()
        ticket.source_handle = None
    audit(
        "remote_transfer_completed",
        direction="download",
        path=data["path"],
        bytes=ticket.expected_bytes,
        token_id=_token_id(token),
    )


def _error_response(status_code: int, error: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": error, "message": message},
        status_code=status_code,
    )


def _content_disposition(filename: str) -> str:
    # Control characters, quotes, and backslashes can escape the quoted filename
    # and inject additional response headers.
    fallback = "".join(
        character
        for character in filename.encode("ascii", errors="ignore").decode("ascii")
        if character not in {'"', "\\"} and 32 <= ord(character) < 127
    ).strip() or "download"
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _upload_range(request: Request, ticket: _TransferTicket) -> tuple[int, int, bool]:
    raw_range = request.headers.get("content-range")
    if not raw_range:
        return 0, ticket.expected_bytes, True
    match = _CONTENT_RANGE_RE.fullmatch(raw_range.strip())
    if match is None:
        raise ValueError("Content-Range must use 'bytes start-end/total'")
    start, inclusive_end, total = (int(value) for value in match.groups())
    if total != ticket.expected_bytes:
        raise ValueError(f"Content-Range total must be {ticket.expected_bytes}")
    if inclusive_end < start or inclusive_end >= total:
        raise ValueError("Content-Range bounds are invalid")
    return start, inclusive_end + 1, False


async def upload_status_endpoint(request: Request) -> JSONResponse:
    token = request.path_params["token"]
    try:
        data = get_upload_ticket_status(token)
    except FileNotFoundError as exc:
        return _error_response(404, "transfer_not_found", str(exc))
    except PermissionError as exc:
        return _error_response(409, "transfer_unavailable", str(exc))
    return JSONResponse({"ok": True, "data": data})


async def upload_endpoint(request: Request) -> JSONResponse:
    token = request.path_params["token"]
    try:
        ticket = _claim_ticket(token, "upload")
    except FileNotFoundError as exc:
        return _error_response(404, "transfer_not_found", str(exc))
    except (PermissionError, RuntimeError) as exc:
        return _error_response(409, "transfer_unavailable", str(exc))

    if ticket.completed_data is not None:
        data = _upload_ticket_data(ticket)
        _release_ticket(token)
        return JSONResponse({"ok": True, "data": data})

    try:
        start, end, legacy_full_upload = _upload_range(request, ticket)
        expected_chunk_bytes = end - start
        if not legacy_full_upload and expected_chunk_bytes > MAX_HTTP_TRANSFER_CHUNK_BYTES:
            raise ValueError(
                "upload chunk exceeds the supported request size: "
                f"maximum is {MAX_HTTP_TRANSFER_CHUNK_BYTES} bytes"
            )
        raw_length = request.headers.get("content-length")
        if raw_length:
            try:
                content_length = int(raw_length)
            except ValueError as exc:
                raise ValueError("Content-Length is invalid") from exc
            if content_length != expected_chunk_bytes:
                raise ValueError(
                    f"Expected {expected_chunk_bytes} bytes, got Content-Length {content_length}"
                )
        if not legacy_full_upload and start != ticket.received_bytes:
            data = _upload_ticket_data(ticket)
            _release_ticket(token)
            return JSONResponse(
                {
                    "ok": False,
                    "error": "offset_mismatch",
                    "message": f"Expected upload offset {ticket.received_bytes}, got {start}",
                    "data": data,
                },
                status_code=409,
            )

        if legacy_full_upload:
            data = await _stream_full_upload(request, token, ticket)
            return JSONResponse({"ok": True, "data": data})

        payload = bytearray()
        async for chunk in request.stream():
            if not chunk:
                continue
            if len(payload) + len(chunk) > expected_chunk_bytes:
                raise ValueError("upload exceeds declared chunk size")
            payload.extend(chunk)
        if len(payload) != expected_chunk_bytes:
            raise ValueError(f"size mismatch: expected {expected_chunk_bytes}, got {len(payload)}")

        expected_chunk_sha256 = request.headers.get("x-chunk-sha256")
        actual_chunk_sha256 = hashlib.sha256(payload).hexdigest()
        if expected_chunk_sha256 and actual_chunk_sha256 != expected_chunk_sha256.lower():
            raise ValueError("chunk sha256 mismatch")
        await asyncio.to_thread(
            _write_upload_chunk,
            ticket,
            start,
            end,
            bytes(payload),
        )

        if end == ticket.expected_bytes:
            data = await asyncio.to_thread(
                _finish_upload_transaction,
                token,
                ticket,
            )
            return JSONResponse({"ok": True, "data": data})

        data = _upload_ticket_data(ticket)
        _release_ticket(token)
        return JSONResponse({"ok": True, "data": data})
    except asyncio.CancelledError:
        _release_ticket(token)
        raise
    except Exception as exc:
        if ticket.received_bytes == ticket.expected_bytes:
            with _TICKET_LOCK:
                removed = _TICKETS.pop(token, None)
            if removed is not None:
                _cleanup_ticket_file(removed)
        else:
            _release_ticket(token)
        audit(
            "remote_transfer_upload_failed",
            token_id=_token_id(token),
            error=type(exc).__name__,
            message=str(exc),
        )
        return _error_response(400, type(exc).__name__, str(exc))


class RangeNotSatisfiable(ValueError):
    """Raised when a download range starts beyond the end of the source file."""

    def __init__(self, expected_bytes: int) -> None:
        super().__init__(f"Range start is outside the {expected_bytes}-byte resource")
        self.expected_bytes = expected_bytes


def _parse_range_header(raw_range: str, expected_bytes: int) -> tuple[int, int]:
    """Resolve one single-range request into a half-open byte interval."""

    match = _RANGE_RE.fullmatch(raw_range.strip())
    if match is None:
        raise ValueError("Range must use 'bytes=start-[end]'")
    raw_start, raw_end = match.groups()
    start = int(raw_start)
    if start >= expected_bytes:
        raise RangeNotSatisfiable(expected_bytes)
    end = expected_bytes if not raw_end else min(int(raw_end) + 1, expected_bytes)
    if end <= start:
        raise ValueError("Range end must not precede its start")
    return start, end


def _validate_bound_download_handle(ticket: _TransferTicket, handle: Any) -> None:
    if ticket.source_identity is None:
        return
    current = os.fstat(handle.fileno())
    identity = _file_identity(current)
    if identity[:4] != ticket.source_identity[:4]:
        raise RuntimeError("stream download source changed during transfer")


def _open_download(ticket: _TransferTicket, start: int = 0):  # noqa: ANN202
    if ticket.source_handle is not None:
        ticket.source_handle.seek(start)
        handle = os.fdopen(os.dup(ticket.source_handle.fileno()), "rb")
        path = Path(ticket.display_path or ticket.path)
    else:
        path = resolve_path(ticket.path, must_exist=True)
        handle = path.open("rb")
        handle.seek(start)
    try:
        current = os.fstat(handle.fileno())
        if current.st_size != ticket.expected_bytes:
            raise ValueError(
                f"size mismatch: expected {ticket.expected_bytes}, got {current.st_size}"
            )
        _validate_bound_download_handle(ticket, handle)
        return path, handle
    except Exception:
        handle.close()
        raise


def _hash_prefix(handle: Any, length: int) -> Any:  # noqa: ANN401
    """Rebuild the streaming digest for the bytes a resumed request skips."""

    digest = hashlib.sha256()
    remaining = length
    handle.seek(0)
    while remaining > 0:
        chunk = handle.read(min(_TRANSFER_CHUNK_BYTES, remaining))
        if not chunk:
            raise RuntimeError("stream download source ended before the resumed offset")
        digest.update(chunk)
        remaining -= len(chunk)
    handle.seek(length)
    return digest


def _resume_digest(ticket: _TransferTicket, handle: Any, start: int) -> Any:  # noqa: ANN401
    """Reuse the running digest when the client resumes exactly where it stopped."""

    with _TICKET_LOCK:
        cached = ticket.digest_hasher
        delivered = ticket.received_bytes
    if start == 0:
        return hashlib.sha256()
    if cached is not None and start == delivered:
        return cached.copy()
    return _hash_prefix(handle, start)


def _download_iterator(  # noqa: ANN001
    token: str,
    ticket: _TransferTicket,
    handle: Any,
    start: int = 0,
    end: int | None = None,
) -> Iterator[bytes]:
    limit = ticket.expected_bytes if end is None else min(end, ticket.expected_bytes)
    completed = False
    received = start
    try:
        digest = _resume_digest(ticket, handle, start)
        with _TICKET_LOCK:
            ticket.received_bytes = start
            ticket.digest_hasher = digest.copy()
        while received < limit:
            _validate_bound_download_handle(ticket, handle)
            chunk = handle.read(min(_TRANSFER_CHUNK_BYTES, limit - received))
            _validate_bound_download_handle(ticket, handle)
            if not chunk:
                raise RuntimeError(
                    f"stream download source ended at {received} of {ticket.expected_bytes} bytes"
                )
            digest.update(chunk)
            received += len(chunk)
            with _TICKET_LOCK:
                ticket.received_bytes = received
                ticket.digest_hasher = digest.copy()
                ticket.expires_at = _now() + _ticket_ttl_s()
            yield chunk
        if limit == ticket.expected_bytes:
            actual_digest = digest.hexdigest()
            if ticket.expected_sha256 is not None and actual_digest != ticket.expected_sha256:
                raise RuntimeError("stream download source checksum changed during transfer")
            completed = True
            _complete_download_ticket(token, ticket, actual_digest)
    finally:
        handle.close()
        if not completed:
            _release_ticket(token)


async def download_endpoint(request: Request):  # noqa: ANN201
    token = request.path_params["token"]
    try:
        ticket = _claim_ticket(token, "download")
    except FileNotFoundError as exc:
        return _error_response(404, "transfer_not_found", str(exc))
    except (PermissionError, RuntimeError) as exc:
        return _error_response(409, "transfer_unavailable", str(exc))

    start, end = 0, ticket.expected_bytes
    raw_range = request.headers.get("range")
    if raw_range:
        try:
            start, end = _parse_range_header(raw_range, ticket.expected_bytes)
        except RangeNotSatisfiable as exc:
            _release_ticket(token)
            return _error_response(416, "range_not_satisfiable", str(exc))
        except ValueError as exc:
            _release_ticket(token)
            return _error_response(400, "invalid_range", str(exc))

    try:
        path, handle = await asyncio.to_thread(_open_download, ticket, start)
    except FileNotFoundError as exc:
        _release_ticket(token)
        return _error_response(404, "transfer_not_found", str(exc))
    except (PermissionError, RuntimeError) as exc:
        _release_ticket(token)
        return _error_response(409, "transfer_unavailable", str(exc))
    except Exception as exc:
        _release_ticket(token)
        return _error_response(400, type(exc).__name__, str(exc))

    headers = {
        "Content-Length": str(end - start),
        "Content-Disposition": _content_disposition(Path(ticket.display_path or path).name),
        "Cache-Control": "no-store",
        "Accept-Ranges": "bytes",
    }
    if ticket.expected_sha256 is not None:
        headers["X-Content-SHA256"] = ticket.expected_sha256
    status_code = 200
    if start or end != ticket.expected_bytes:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{ticket.expected_bytes}"
        status_code = 206
    return StreamingResponse(
        _download_iterator(token, ticket, handle, start, end),
        status_code=status_code,
        media_type="application/octet-stream",
        headers=headers,
    )


def remote_transfer_routes() -> list[Any]:
    return [
        Route(
            f"{REMOTE_TRANSFER_PREFIX}/upload/{{token}}",
            upload_endpoint,
            methods=["PUT"],
        ),
        Route(
            f"{REMOTE_TRANSFER_PREFIX}/upload/{{token}}",
            upload_status_endpoint,
            methods=["GET"],
        ),
        Route(
            f"{REMOTE_TRANSFER_PREFIX}/download/{{token}}",
            download_endpoint,
            methods=["GET"],
        ),
    ]
