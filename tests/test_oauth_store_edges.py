from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from edge_case_support import _MemoryStateStore

import local_shell_mcp.oauth as oauth_module


def test_oauth_client_store_loader_handles_bad_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = SimpleNamespace(
        state_backend="memory",
        state_backend_url=None,
        state_backend_prefix="test",
        state_dir=tmp_path,
    )
    monkeypatch.setattr(oauth_module, "get_settings", lambda: settings)
    monkeypatch.setattr(oauth_module, "audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(oauth_module, "_CLIENTS", {})
    monkeypatch.setattr(oauth_module, "_LOADED_CLIENT_STORE_SIGNATURE", None)
    payload = {
        "version": oauth_module.OAUTH_CLIENT_STORE_VERSION,
        "clients": {
            "good": {
                "redirect_uris": ["https://example/callback"],
                "client_name": 123,
                "created_at": "bad",
            },
            "bad-redirect": {"redirect_uris": "nope"},
            3: {"redirect_uris": []},
        },
    }
    store = _MemoryStateStore(
        {oauth_module.OAUTH_CLIENT_STORE_FILE_NAME: __import__("json").dumps(payload).encode()}
    )
    monkeypatch.setattr(oauth_module, "get_state_store", lambda: store)
    oauth_module._load_clients_locked()
    assert set(oauth_module._CLIENTS) == {"good", "3"}
    assert oauth_module._CLIENTS["good"].client_name is None
    assert oauth_module._CLIENTS["good"].created_at > 0

    store.values[oauth_module.OAUTH_CLIENT_STORE_FILE_NAME] = b'{"version":999}'
    oauth_module._load_clients_locked()
    assert oauth_module._CLIENTS == {}

def test_oauth_code_store_loader_handles_rows_and_invalid_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = SimpleNamespace(state_backend="memory")
    monkeypatch.setattr(oauth_module, "get_settings", lambda: settings)
    monkeypatch.setattr(oauth_module, "audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(oauth_module, "_CODES", {})
    payload = {
        "version": oauth_module.OAUTH_CODE_STORE_VERSION,
        "codes": [
            "bad",
            {"code": ""},
            {
                "code": "code",
                "client_id": "client",
                "redirect_uri": "https://example/callback",
                "scope": "shell:read",
                "resource": "resource",
                "code_challenge": "challenge",
                "code_challenge_method": "S256",
                "created_at": 1,
                "used": True,
            },
        ],
    }
    store = _MemoryStateStore(
        {oauth_module.OAUTH_CODE_STORE_FILE_NAME: __import__("json").dumps(payload).encode()}
    )
    monkeypatch.setattr(oauth_module, "get_state_store", lambda: store)
    oauth_module._load_codes_locked()
    assert set(oauth_module._CODES) == {"code"}
    assert oauth_module._CODES["code"].used is True

    store.values[oauth_module.OAUTH_CODE_STORE_FILE_NAME] = b'{"version":1,"codes":"bad"}'
    oauth_module._load_codes_locked()
    assert oauth_module._CODES == {}

def test_oauth_refresh_store_skips_malformed_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    settings = SimpleNamespace(state_backend="memory")
    monkeypatch.setattr(oauth_module, "get_settings", lambda: settings)
    good = {
        "expires_at": now + 60, "client_id": "web", "issuer": "https://example",
        "resource": "https://example/mcp", "scope": "shell:read", "digest": "a" * 64,
    }
    store = _MemoryStateStore(
        {
            oauth_module.REFRESH_STORE: __import__("json").dumps(
                {
                    "good": good,
                    "expired": {**good, "expires_at": now - 5},
                    "infinite": {**good, "expires_at": float("inf")},
                    "incomplete": {"expires_at": now + 60, "client_id": "web"},
                    "bad_scope": {**good, "scope": None},
                    "bad_digest": {**good, "digest": "非ASCII"},
                    **{f"missing_{key}": {k: v for k, v in good.items() if k != key}
                       for key in good},
                    "missing": {"client_id": "broken"},
                    "text": "not-a-row",
                    "flag": {"expires_at": True},
                }
            ).encode()
        }
    )
    monkeypatch.setattr(oauth_module, "get_state_store", lambda: store)

    grants = oauth_module._read_refresh_grants()

    assert grants == {"good": good}
    with pytest.raises(ValueError, match="Invalid OAuth refresh store"):
        store.values[oauth_module.REFRESH_STORE] = b"[]"
        oauth_module._read_refresh_grants()


def test_refresh_replay_history_ignores_corrupt_entries() -> None:
    now = int(time.time())
    good = {"digest": "b" * 64, "at": now - 1}
    row = {"superseded": [
        good, None, {"digest": "非ASCII", "at": now},
        {"digest": "c" * 64, "at": "invalid"}, {"digest": "d" * 64, "at": now + 1},
    ]}
    assert oauth_module._matches_superseded_refresh(row, "b" * 64, now, 5)
    assert not oauth_module._matches_superseded_refresh(row, "c" * 64, now, 5)
    assert not oauth_module._matches_superseded_refresh(row, "d" * 64, now, 5)
    oauth_module._remember_superseded_refresh(row, "e" * 64, now, 5)
    assert row["superseded"] == [good, {"digest": "e" * 64, "at": now}]
    row["superseded"] = None
    assert not oauth_module._matches_superseded_refresh(row, "e" * 64, now, 5)
    oauth_module._remember_superseded_refresh(row, "f" * 64, now, 5)
    assert row["superseded"] == [{"digest": "f" * 64, "at": now}]


def test_oauth_invalid_top_level_fields(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = SimpleNamespace(
        state_backend="memory",
        state_backend_url=None,
        state_backend_prefix="test",
        state_dir=tmp_path,
    )
    monkeypatch.setattr(oauth_module, "get_settings", lambda: settings)
    monkeypatch.setattr(oauth_module, "audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(oauth_module, "_CLIENTS", {})
    monkeypatch.setattr(oauth_module, "_CODES", {})
    monkeypatch.setattr(oauth_module, "_LOADED_CLIENT_STORE_SIGNATURE", None)
    store = _MemoryStateStore(
        {
            oauth_module.OAUTH_CLIENT_STORE_FILE_NAME: (
                '{"version":' + str(oauth_module.OAUTH_CLIENT_STORE_VERSION) + ',"clients":[]}'
            ).encode(),
            oauth_module.OAUTH_CODE_STORE_FILE_NAME: b'{"version":999,"codes":[]}',
        }
    )
    monkeypatch.setattr(oauth_module, "get_state_store", lambda: store)
    oauth_module._load_clients_locked()
    oauth_module._load_codes_locked()
    assert oauth_module._CLIENTS == {}
    assert oauth_module._CODES == {}
