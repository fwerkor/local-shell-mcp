"""Single-user LSM OAuth handoff without a second authentication service."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette

from local_shell_mcp.webui import auth


def test_login_ticket_is_one_use_and_db_backed(tmp_path) -> None:
    first = auth.WebAuthStore(tmp_path)
    ticket = first.issue_ticket("alice", "shell:read", int(time.time()) + 900)
    cookie, session = auth.WebAuthStore(tmp_path).redeem(ticket)
    assert session.owner == "alice"
    assert session.scopes == "shell:read"
    assert first.session(cookie) == session
    with pytest.raises(ValueError, match="Invalid or expired"):
        first.redeem(ticket)
    first.revoke(cookie)
    assert first.session(cookie) is None


def test_session_reads_reuse_thread_local_read_only_connections(tmp_path):
    store = auth.WebAuthStore(tmp_path)
    cookie, session = auth.WebAuthStore(tmp_path).redeem(
        store.issue_ticket("alice", "shell:read", int(time.time()) + 900),
    )
    assert store.session(cookie) == session
    connection = auth._session_read_connection(store.database.path)
    assert auth._session_read_connection(store.database.path) is connection
    import sqlite3

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        connection.execute("DELETE FROM web_sessions")
    with store.database.connect() as db:
        db.execute("DELETE FROM web_sessions")
    assert store.session(cookie) is None
    # Never share a Python SQLite connection between worker threads.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        other = executor.submit(auth._session_read_connection, store.database.path).result()
        assert other is not connection
        executor.submit(other.close).result()
    connection.close()
    auth._SESSION_READ_CONNECTIONS.__dict__.pop("connection", None)


@pytest.mark.parametrize("directory_name", [
    "state#fragment",
    pytest.param("state?query", marks=pytest.mark.skipif(
        os.name == "nt", reason="Windows filenames cannot contain ?",
    )),
    "state%percent",
])
def test_session_read_connection_preserves_special_path_characters(tmp_path, directory_name):
    store = auth.WebAuthStore(tmp_path / directory_name)
    cookie, session = auth.WebAuthStore(tmp_path / directory_name).redeem(
        store.issue_ticket("alice", "shell:read", int(time.time()) + 900),
    )
    assert store.session(cookie) == session
    auth._SESSION_READ_CONNECTIONS.connection.close()
    auth._SESSION_READ_CONNECTIONS.__dict__.clear()


def test_expired_login_cannot_be_redeemed(tmp_path, monkeypatch) -> None:
    now = int(time.time())
    store = auth.WebAuthStore(tmp_path)
    ticket = store.issue_ticket("alice", "shell:read", now + 10)
    monkeypatch.setattr(auth.time, "time", lambda: now + 12)
    with pytest.raises(ValueError, match="expired"):
        store.redeem(ticket)
    assert store.session("invalid") is None


def test_default_webui_session_lasts_30_days_but_not_longer(tmp_path, monkeypatch) -> None:
    now = 1_800_000_000
    day = 24 * 60 * 60
    monkeypatch.setattr(auth.time, "time", lambda: now)
    assert 30 * day == auth.SESSION_TTL
    store = auth.WebAuthStore(tmp_path)
    cookie, _ = store.redeem(store.issue_ticket("alice", "shell:read", now + 90 * day))
    monkeypatch.setattr(auth.time, "time", lambda: now + 30 * day - 1)
    assert store.session(cookie) is not None
    monkeypatch.setattr(auth.time, "time", lambda: now + 30 * day)
    assert store.session(cookie) is None


@pytest.mark.asyncio
async def test_cookie_lifetime_respects_shorter_oauth_grant(tmp_path, monkeypatch) -> None:
    now = 1_800_000_000
    monkeypatch.setattr(auth.time, "time", lambda: now)
    settings = SimpleNamespace(auth_mode="oauth", state_dir=tmp_path,
                               public_base_url="https://lsm.example.test")
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    store = auth.WebAuthStore(tmp_path)
    ticket = store.issue_ticket("alice", "shell:read", now + 300)
    app = Starlette(routes=auth.auth_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                base_url="https://lsm.example.test") as client:
        response = await client.post("/api/auth/lsm", data={"ticket": ticket})
        assert response.status_code == 303
        assert "Max-Age=300" in response.headers["set-cookie"]
        cookie = client.cookies.get(auth.COOKIE)
        assert cookie and store.session(cookie) is not None
        monkeypatch.setattr(auth.time, "time", lambda: now + 300)
        assert store.session(cookie) is None


@pytest.fixture(autouse=True)
def _isolated_real_oauth_settings(tmp_path, monkeypatch):
    # OAuth token helpers read the actual global settings, independently of
    # these tests' mocked auth settings. Never touch the CI host /workspace.
    from local_shell_mcp.settings import get_settings

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_cookie_login_csrf_and_refresh(tmp_path, monkeypatch) -> None:
    secret = "x" * 48
    settings = SimpleNamespace(auth_mode="oauth", state_dir=tmp_path, oauth_jwt_secret=secret,
                               public_base_url="https://lsm.example.test")
    monkeypatch.setattr(auth, "get_settings", lambda: settings)

    app = Starlette(routes=auth.auth_routes())

    async def authenticated(scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/api/ui/webui-ticket":
            scope.setdefault("state", {})["principal"] = SimpleNamespace(
                subject="alice", claims={"auth": "oauth", "scope": "shell:read", "exp": int(time.time()) + 900}
            )
        await app(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=authenticated),
                                base_url="https://lsm.example.test", follow_redirects=False) as client:
        issued = (await client.post("/api/ui/webui-ticket")).json()
        assert len(issued["ticket"]) >= 32
        forged = await client.post("/api/auth/lsm", data={"ticket": issued["ticket"]},
                                   headers={"Origin": "https://attacker.example"})
        assert forged.status_code == 403
        login = await client.post("/api/auth/lsm", data={"ticket": issued["ticket"]},
                                  headers={"Origin": "https://lsm.example.test"})
        assert login.status_code == 303
        assert login.headers["location"] == "/c/new"
        deep = auth.WebAuthStore(tmp_path).issue_ticket("alice", "shell:read", int(time.time()) + 300)
        restored = await client.post("/api/auth/lsm", data={"ticket": deep, "redirect_to": "/c/deep-link?tab=files"},
                                     headers={"Origin": "https://lsm.example.test"})
        assert restored.status_code == 303
        assert restored.headers["location"] == "/c/deep-link?tab=files"
        blocked = auth.WebAuthStore(tmp_path).issue_ticket("alice", "shell:read", int(time.time()) + 300)
        rejected = await client.post("/api/auth/lsm", data={"ticket": blocked, "redirect_to": "https://evil.example/"},
                                     headers={"Origin": "https://lsm.example.test"})
        assert rejected.status_code == 303
        assert rejected.headers["location"] == "/c/new"
        assert "HttpOnly" in login.headers["set-cookie"]
        assert "Secure" in login.headers["set-cookie"]
        replay = await client.post("/api/auth/lsm", data={"ticket": issued["ticket"]})
        assert replay.status_code == 401
        # Signature, resource and issuer are covered by the same existing LSM OAuth code.
        refreshed = await client.post("/api/auth/refresh")
        assert refreshed.status_code == 200
        assert refreshed.json()["user"]["role"] == "USER"
        assert refreshed.json()["user"]["id"]
        await client.post("/api/auth/logout")
        assert (await client.post("/api/auth/refresh")).status_code == 401


@pytest.mark.asyncio
async def test_controller_without_auth_opens_react_without_second_login(tmp_path, monkeypatch) -> None:
    settings = SimpleNamespace(auth_mode="none", state_dir=tmp_path,
                               oauth_jwt_secret="a" * 48, public_base_url="http://localhost")
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    app = Starlette(routes=auth.auth_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                base_url="http://localhost") as client:
        first = await client.post("/api/auth/refresh")
        assert first.status_code == 200, first.text
        assert first.json()["token"]
        assert first.json()["user"]["role"] == "ADMIN"
        second = await client.post("/api/auth/refresh")
        assert second.status_code == 200
        assert first.json()["user"]["id"] == second.json()["user"]["id"]
        assert "set-cookie" not in first.headers

@pytest.mark.asyncio
async def test_display_name_is_private_persistent_and_optional(tmp_path, monkeypatch) -> None:
    settings = SimpleNamespace(auth_mode="oauth", state_dir=tmp_path,
                               public_base_url="https://lsm.example.test")
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    app = Starlette(routes=auth.auth_routes())

    async def authorized(scope, receive, send):
        if scope.get("type") == "http" and b"x-owner" in dict(scope.get("headers", [])):
            owner = dict(scope["headers"])[b"x-owner"].decode()
            scope.setdefault("state", {})["principal"] = SimpleNamespace(
                subject=owner, claims={"auth": "oauth", "scope": "shell:read", "exp": int(time.time()) + 900}
            )
        await app(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=authorized),
                                base_url="https://lsm.example.test") as client:
        headers = {"x-owner": "alice", "Origin": "https://lsm.example.test"}
        initial = await client.get("/api/user", headers=headers)
        assert initial.status_code == 200
        assert initial.json()["name"] == ""
        updated = await client.patch("/api/user", json={"name": "  小航  "}, headers=headers)
        assert updated.status_code == 200
        assert updated.json()["name"] == "小航"
        assert updated.json()["id"] == initial.json()["id"]
        assert (await client.get("/api/user", headers=headers)).json()["name"] == "小航"
        assert auth._frontend_user(auth.WebSession("alice", "shell:read", int(time.time()) + 900))["name"] == "小航"
        assert (await client.get("/api/user", headers={"x-owner": "bob"})).json()["name"] == ""
        for invalid in (None, 42, "x" * 81, "a\nb", "hello\x00"):
            rejected = await client.patch("/api/user", json={"name": invalid}, headers=headers)
            assert rejected.status_code == 400
        assert (await client.get("/api/user", headers=headers)).json()["name"] == "小航"
        forged = await client.patch("/api/user", json={"name": "evil"}, headers={
            "x-owner": "alice", "Origin": "https://attacker.example"})
        assert forged.status_code == 403
        assert (await client.patch("/api/user", json={"name": "Anonymous"})).status_code == 401
        reset = await client.patch("/api/user", json={"name": "  "}, headers=headers)
        assert reset.status_code == 200
        assert reset.json()["name"] == ""
