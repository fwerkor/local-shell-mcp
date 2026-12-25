"""Regression tests for worker availability across controller restarts.

A controller restart used to mark every enrolled worker offline until its next
successful poll, because ``status`` is not persisted and was hardcoded to
``"offline"`` while loading the registry.  The offline window was also shorter
than one complete worker poll failure cycle, so a single transient gateway error
could flap a healthy worker to offline.
"""

import json

from local_shell_mcp.remote import (
    REMOTE_WORKER_REGISTRY_FILE_NAME,
    RemoteManager,
    _remote_offline_after_s,
)
from local_shell_mcp.settings import get_settings


def _registry_payload(workers):
    return {
        "version": 1,
        "generation": "test-generation",
        "workers": workers,
        "invites": [],
        "revoked_registrations": {},
    }


def _write_registry(tmp_path, monkeypatch, workers):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "file")
    get_settings.cache_clear()
    state_dir = tmp_path / ".local-shell-mcp"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / REMOTE_WORKER_REGISTRY_FILE_NAME).write_text(
        json.dumps(_registry_payload(workers)), encoding="utf-8"
    )


def _worker_item(name, token, last_seen):
    return {
        "name": name,
        "access": token,
        "workdir": "/tmp",
        "created_at": last_seen,
        "last_seen": last_seen,
        "capabilities": [],
        "info": {},
        "reset_generation": 0,
        "registration_key": "",
    }


def test_recently_seen_worker_survives_registry_reload(tmp_path, monkeypatch):
    """A worker connected when the controller stopped must not flap offline."""
    now = 1_000_000.0
    monkeypatch.setattr("local_shell_mcp.remote._utc", lambda: now)
    _write_registry(tmp_path, monkeypatch, [_worker_item("live-worker", "live-token", now - 5)])

    manager = RemoteManager()
    result = manager.list_machines()

    assert result["machines"][0]["name"] == "live-worker"
    assert result["machines"][0]["status"] == "online"
    assert result["counts"] == {"online": 1, "offline": 0, "total": 1}


def test_stale_worker_stays_offline_after_registry_reload(tmp_path, monkeypatch):
    """A worker that was already gone must not be resurrected by the reload."""
    now = 1_000_000.0
    monkeypatch.setattr("local_shell_mcp.remote._utc", lambda: now)
    _write_registry(
        tmp_path,
        monkeypatch,
        [_worker_item("dead-worker", "dead-token", now - _remote_offline_after_s() - 1)],
    )

    manager = RemoteManager()
    result = manager.list_machines()

    assert result["machines"][0]["status"] == "offline"
    assert result["counts"] == {"online": 0, "offline": 1, "total": 1}


def test_never_seen_worker_stays_offline_after_registry_reload(tmp_path, monkeypatch):
    """An enrolled worker that never polled must remain offline."""
    now = 1_000_000.0
    monkeypatch.setattr("local_shell_mcp.remote._utc", lambda: now)
    _write_registry(tmp_path, monkeypatch, [_worker_item("new-worker", "new-token", 0)])

    manager = RemoteManager()
    result = manager.list_machines()

    assert result["machines"][0]["status"] == "offline"
    assert result["machines"][0]["last_seen"] is None


def test_offline_window_covers_one_poll_failure_cycle(tmp_path, monkeypatch):
    """The window must exceed poll timeout + grace + max retry backoff."""
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    from local_shell_mcp import remote

    settings = get_settings()
    failure_cycle_s = (
        float(settings.remote_poll_timeout_s)
        + remote._WORKER_POLL_TIMEOUT_GRACE_S
        + remote._WORKER_RETRY_MAX_DELAY_S
    )

    assert _remote_offline_after_s() > failure_cycle_s


def test_offline_window_never_drops_below_legacy_floor(tmp_path, monkeypatch):
    """A large poll timeout keeps the previous 2x behaviour."""
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_POLL_TIMEOUT_S", "600")
    get_settings.cache_clear()

    assert _remote_offline_after_s() >= 1200
