"""Peer receiver uploads must not share one temp file across concurrent PUTs."""

from __future__ import annotations

import hashlib
import http.client
import threading
from pathlib import Path
from urllib.parse import urlsplit

from local_shell_mcp.peer_transfer import close_peer_receiver, open_peer_receiver
from local_shell_mcp.settings import get_settings


def _configure_workspace(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "workspace"
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    get_settings.cache_clear()
    get_settings()
    return root


def test_concurrent_peer_puts_keep_the_finished_destination(tmp_path, monkeypatch):
    root = _configure_workspace(tmp_path, monkeypatch)
    destination = root / "destination.bin"
    payload = b"A" * 8192
    digest = hashlib.sha256(payload).hexdigest()
    receiver = open_peer_receiver(
        path="destination.bin",
        overwrite=True,
        expected_bytes=len(payload),
        expected_sha256=digest,
        bind_host="127.0.0.1",
        advertise_host="127.0.0.1",
        timeout_s=30,
    )
    parsed = urlsplit(receiver["url"])
    results: list[tuple[int, bytes]] = []
    start = threading.Barrier(2)

    def put(body: bytes) -> None:
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
        try:
            start.wait(timeout=5)
            connection.request("PUT", parsed.path, body=body)
            response = connection.getresponse()
            results.append((response.status, response.read()))
        finally:
            connection.close()

    threads = [
        threading.Thread(target=put, args=(payload,)),
        threading.Thread(target=put, args=(payload,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    close_peer_receiver(receiver["receiver_id"])

    statuses = sorted(status for status, _ in results)
    assert 200 in statuses
    assert destination.read_bytes() == payload
    assert all(status in {200, 409} for status, _ in results)
