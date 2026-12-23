from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_shell_mcp import remote_transfer
from local_shell_mcp.settings import get_settings


def test_shutdown_transfer_tickets_closes_handles_and_unlinks_temp(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    try:
        src = tmp_path / "stream.bin"
        src.write_bytes(b"hello world")
        ticket_info = remote_transfer.create_stream_download_ticket(str(src), cleanup_source=True)
        token = ticket_info["token"]

        with remote_transfer._TICKET_LOCK:
            ticket = remote_transfer._TICKETS[token]
            handle = ticket.source_handle
        assert handle is not None and not handle.closed

        closed = remote_transfer.shutdown_transfer_tickets()
        assert closed >= 1
        assert handle.closed
        assert not src.exists()
        assert token not in remote_transfer._TICKETS
    finally:
        get_settings.cache_clear()


def test_prune_orphan_snapshots_continues_past_entry_oserror(tmp_path: Path, monkeypatch):
    transfer_dir = tmp_path / "remote-transfers"
    transfer_dir.mkdir(parents=True)
    bad = transfer_dir / "01_bad.bin"
    good = transfer_dir / "02_good.bin"
    bad.write_bytes(b"bad")
    good.write_bytes(b"good")
    os.utime(bad, (1.0, 1.0))
    os.utime(good, (1.0, 1.0))

    class FakeSettings:
        state_dir = tmp_path
        remote_job_timeout_s = 60

    monkeypatch.setattr(remote_transfer, "get_settings", lambda: FakeSettings())
    orig_stat = Path.stat

    def flaky_stat(self, *args, **kwargs):
        if self.name == "01_bad.bin":
            # Path.is_file() swallows FileNotFoundError, so that error never
            # reaches the prune loop; an access error does.
            raise PermissionError("denied")
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    remote_transfer._prune_orphan_download_snapshots_locked(now=10_000.0)
    assert not good.exists()


@pytest.mark.asyncio
async def test_download_endpoint_releases_ticket_when_cancelled_while_opening(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    src = tmp_path / "stream.bin"
    src.write_bytes(b"hello world")
    token = remote_transfer.create_stream_download_ticket(str(src))["token"]
    opening = threading.Event()
    release = threading.Event()

    def slow_open(ticket, start=0):
        opening.set()
        release.wait(5)

    monkeypatch.setattr(remote_transfer, "_open_download", slow_open)
    try:
        request = SimpleNamespace(path_params={"token": token}, headers={})
        task = asyncio.create_task(remote_transfer.download_endpoint(request))
        for _ in range(200):
            if opening.is_set():
                break
            await asyncio.sleep(0.01)
        assert opening.is_set()
        ticket = remote_transfer._TICKETS[token]
        assert ticket.claimed is True

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ticket.claimed is False
        # The worker's retry can claim the ticket again.
        assert remote_transfer._claim_ticket(token, "download") is ticket
        remote_transfer._release_ticket(token)
    finally:
        release.set()
        remote_transfer.revoke_transfer_ticket(token)
        get_settings.cache_clear()
