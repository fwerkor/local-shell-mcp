from __future__ import annotations

import base64
import hashlib
import json
import random
import string
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import local_shell_mcp.oauth as oauth
from local_shell_mcp.settings import get_settings

pytestmark = pytest.mark.usefixtures("legacy_file_state_backend")

def _configure(tmp_path, monkeypatch, **env):
    values = {
        "LOCAL_SHELL_MCP_WORKSPACE_ROOT": str(tmp_path),
        "LOCAL_SHELL_MCP_STATE_DIR": str(tmp_path / ".state"),
        "LOCAL_SHELL_MCP_AUTH_MODE": "oauth",
        "LOCAL_SHELL_MCP_OAUTH_JWT_SECRET": "oauth-test-secret-that-is-more-than-32-bytes",
        "LOCAL_SHELL_MCP_PUBLIC_BASE_URL": "http://testserver",
        "LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN": "correct-admin-pin",
    }
    values.update({key: str(value) for key, value in env.items()})
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    oauth._CLIENTS.clear()
    oauth._CODES.clear()
    oauth._PIN_FAILURES.clear()

def _app() -> Starlette:
    return Starlette(
        routes=[
            Route("/.well-known/oauth-protected-resource", oauth.oauth_protected_resource),
            Route("/.well-known/oauth-authorization-server", oauth.oauth_server_metadata),
            Route("/oauth/register", oauth.oauth_register, methods=["POST"]),
            Route("/oauth/authorize", oauth.oauth_authorize_get, methods=["GET"]),
            Route("/oauth/authorize", oauth.oauth_authorize_post, methods=["POST"]),
            Route("/oauth/token", oauth.oauth_token, methods=["POST"]),
        ]
    )

def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")

def _register(client: TestClient, redirect: str = "https://client.test/callback") -> str:
    response = client.post(
        "/oauth/register",
        json={"client_name": "test client", "redirect_uris": [redirect]},
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]

def test_metadata_and_forwarded_base_urls(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app(), base_url="http://internal")

    protected = client.get("/.well-known/oauth-protected-resource")
    server = client.get("/.well-known/oauth-authorization-server")

    assert protected.headers["cache-control"] == "no-store"
    assert protected.json()["resource"] == "http://testserver"
    assert server.json()["issuer"] == "http://testserver"
    assert server.json()["authorization_endpoint"].endswith("/oauth/authorize")
    assert "S256" in server.json()["code_challenge_methods_supported"]

    monkeypatch.delenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL")
    get_settings.cache_clear()
    forwarded = TestClient(_app(), base_url="http://internal").get(
        "/.well-known/oauth-protected-resource",
        headers={"x-forwarded-proto": "wss", "x-forwarded-host": "public.test"},
    )
    assert forwarded.json()["resource"] == "https://public.test"

def test_registration_rejects_every_invalid_shape(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())

    assert client.post("/oauth/register", content=b"not-json").status_code == 400
    for redirects in (None, [], ["https://x.test"] * (oauth.MAX_REDIRECT_URIS + 1), "bad"):
        body = {} if redirects is None else {"redirect_uris": redirects}
        response = client.post("/oauth/register", json=body)
        assert response.status_code == 400
    assert client.post("/oauth/register", json={"redirect_uris": [123]}).status_code == 400

    invalid_uris = [
        "",
        "relative/path",
        "https://client.test/cb#fragment",
        "http:///missing-host",
        "x" * (oauth.MAX_OAUTH_URI_LENGTH + 1),
    ]
    for uri in invalid_uris:
        response = client.post("/oauth/register", json={"redirect_uris": [uri]})
        assert response.status_code == 400, uri

    response = client.post(
        "/oauth/register",
        json={
            "client_name": "x" * (oauth.MAX_CLIENT_NAME_LENGTH + 1),
            "redirect_uris": ["https://client.test/cb"],
        },
    )
    assert response.status_code == 400

    monkeypatch.setattr(oauth, "MAX_OAUTH_CLIENTS", 0)
    assert client.post(
        "/oauth/register", json={"redirect_uris": ["https://client.test/cb"]}
    ).status_code == 503

def test_registration_reuses_matching_public_client_without_consuming_capacity(
    tmp_path, monkeypatch
):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    body = {
        "client_name": "local-shell-mcp WebUI",
        "redirect_uris": [
            "https://client.test/second",
            "https://client.test/first",
        ],
    }

    first = client.post("/oauth/register", json=body)
    repeated = client.post(
        "/oauth/register",
        json={**body, "redirect_uris": list(reversed(body["redirect_uris"]))},
    )

    assert first.status_code == 201
    assert first.json()["reused"] is False
    assert repeated.status_code == 200
    assert repeated.json()["reused"] is True
    assert repeated.json()["client_id"] == first.json()["client_id"]
    assert len(oauth._CLIENTS) == 1

    monkeypatch.setattr(oauth, "MAX_OAUTH_CLIENTS", 1)
    at_capacity = client.post("/oauth/register", json=body)
    assert at_capacity.status_code == 200
    assert at_capacity.json()["client_id"] == first.json()["client_id"]
    assert len(oauth._CLIENTS) == 1

def test_registration_reuses_approved_client_after_memory_reload(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    redirect = "https://client.test/ui-callback"
    body = {
        "client_name": "local-shell-mcp WebUI",
        "redirect_uris": [redirect],
    }
    registered = client.post("/oauth/register", json=body)
    client_id = registered.json()["client_id"]
    approved = client.post(
        "/oauth/authorize",
        data={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
            "pin": "correct-admin-pin",
        },
        follow_redirects=False,
    )
    assert approved.status_code == 302

    oauth._CLIENTS.clear()
    repeated = client.post("/oauth/register", json=body)

    assert repeated.status_code == 200
    assert repeated.json()["client_id"] == client_id
    assert repeated.json()["reused"] is True

    monkeypatch.setattr(oauth, "MAX_OAUTH_CLIENTS", 1)
    distinct = client.post(
        "/oauth/register",
        json={**body, "client_name": "different client"},
    )
    assert distinct.status_code == 503

def test_registered_clients_survive_memory_reset_after_approval(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    redirect = "https://client.test/persistent-callback"
    client_id = _register(client, redirect)
    store_path = get_settings().state_dir / oauth.OAUTH_CLIENT_STORE_FILE_NAME
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }

    assert not store_path.exists()
    approved = client.post(
        "/oauth/authorize",
        data={**params, "pin": "correct-admin-pin"},
        follow_redirects=False,
    )
    assert approved.status_code == 302
    assert store_path.exists()

    oauth._CLIENTS.clear()
    response = client.get("/oauth/authorize", params=params)

    assert "Unknown client_id" not in response.text
    assert client_id in oauth._CLIENTS
    assert oauth._CLIENTS[client_id].approved is True

def test_unapproved_registrations_do_not_fill_persistent_store(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(oauth, "MAX_OAUTH_CLIENTS", 2)
    client = TestClient(_app())

    first = _register(client, "https://first.test/callback")
    second = _register(client, "https://second.test/callback")
    third = _register(client, "https://third.test/callback")

    assert first not in oauth._CLIENTS
    assert second in oauth._CLIENTS
    assert third in oauth._CLIENTS
    assert not (get_settings().state_dir / oauth.OAUTH_CLIENT_STORE_FILE_NAME).exists()

def test_v2_client_id_is_migrated_after_pin_approval(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    client_id = "local-shell-mcp-" + "v2LegacyClientId_1234567890abcd"
    redirect = "https://client.test/v2-callback"
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }

    invalid_redirect = client.get(
        "/oauth/authorize",
        params={**params, "redirect_uri": "relative/callback"},
    )
    assert "redirect_uri must be absolute" in invalid_redirect.text

    form = client.get("/oauth/authorize", params=params)
    assert "Unknown client_id" not in form.text
    assert "<strong>OAuth client</strong>" in form.text
    assert client_id not in oauth._CLIENTS

    rejected = client.post("/oauth/authorize", data={**params, "pin": "wrong"})
    assert "Invalid admin PIN" in rejected.text
    assert client_id not in oauth._CLIENTS

    approved = client.post(
        "/oauth/authorize",
        data={**params, "pin": "correct-admin-pin"},
        follow_redirects=False,
    )
    assert approved.status_code == 302
    assert client_id in oauth._CLIENTS

    oauth._CLIENTS.clear()
    reloaded = client.get("/oauth/authorize", params=params)
    assert "Unknown client_id" not in reloaded.text
    assert "<strong>OAuth client</strong>" in reloaded.text
    assert client_id in oauth._CLIENTS

def test_authorize_validation_and_pin_failures(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    client_id = _register(client)
    base = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://client.test/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }

    cases = [
        ({**base, "response_type": "token"}, "Only response_type=code"),
        ({key: value for key, value in base.items() if key != "client_id"}, "Missing client_id"),
        ({key: value for key, value in base.items() if key != "redirect_uri"}, "Missing redirect_uri"),
        ({**base, "client_id": "missing"}, "Unknown client_id"),
        ({**base, "redirect_uri": "https://other.test/cb"}, "not registered"),
        ({key: value for key, value in base.items() if key != "code_challenge"}, "Missing code_challenge"),
        ({**base, "code_challenge_method": "plain"}, "Only code_challenge_method=S256"),
    ]
    for params, message in cases:
        response = client.get("/oauth/authorize", params=params)
        assert response.status_code == 200
        assert message in response.text

    invalid_post = client.post("/oauth/authorize", data={"client_id": "missing"})
    assert "Only response_type=code" in invalid_post.text

    ignored_scope = client.get(
        "/oauth/authorize",
        params={**base, "scope": "shell:read git:write unknown:scope"},
    )
    assert "Unsupported OAuth scope" not in ignored_scope.text
    assert oauth._scope_value() in ignored_scope.text

    wrong_pin = client.post("/oauth/authorize", data={**base, "pin": "wrong"})
    assert wrong_pin.status_code == 200
    assert "Invalid admin PIN" in wrong_pin.text
    assert not oauth._CODES

def test_pin_failures_are_rate_limited_by_source(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    now = [1_000.0]
    monkeypatch.setattr(oauth.time, "monotonic", lambda: now[0])

    app = _app()
    blocked = TestClient(app, client=("198.51.100.10", 50_000))
    other = TestClient(app, client=("198.51.100.11", 50_000))
    recovering = TestClient(app, client=("198.51.100.12", 50_000))
    client_id = _register(blocked)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://client.test/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }

    for _ in range(oauth.OAUTH_PIN_FAILURE_LIMIT - 1):
        response = blocked.post("/oauth/authorize", data={**params, "pin": "wrong"})
        assert response.status_code == 200
        assert "Invalid admin PIN" in response.text

    limited = blocked.post("/oauth/authorize", data={**params, "pin": "wrong"})
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == str(oauth.OAUTH_PIN_FAILURE_WINDOW_S)
    assert "Too many failed PIN attempts" in limited.text
    assert not oauth._CODES

    still_limited = blocked.post(
        "/oauth/authorize",
        data={**params, "pin": "correct-admin-pin"},
        follow_redirects=False,
    )
    assert still_limited.status_code == 429

    other_source = other.post(
        "/oauth/authorize",
        data={**params, "pin": "correct-admin-pin"},
        follow_redirects=False,
    )
    assert other_source.status_code == 302

    one_failure = recovering.post("/oauth/authorize", data={**params, "pin": "wrong"})
    assert one_failure.status_code == 200
    assert "198.51.100.12" in oauth._PIN_FAILURES
    recovered_early = recovering.post(
        "/oauth/authorize",
        data={**params, "pin": "correct-admin-pin"},
        follow_redirects=False,
    )
    assert recovered_early.status_code == 302
    assert "198.51.100.12" not in oauth._PIN_FAILURES

    now[0] += oauth.OAUTH_PIN_FAILURE_WINDOW_S + 1
    recovered_after_window = blocked.post(
        "/oauth/authorize",
        data={**params, "pin": "correct-admin-pin"},
        follow_redirects=False,
    )
    assert recovered_after_window.status_code == 302
    assert "198.51.100.10" not in oauth._PIN_FAILURES

def test_pin_failure_sources_are_bounded(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(oauth, "MAX_OAUTH_PIN_SOURCES", 2)
    monkeypatch.setattr(oauth.time, "monotonic", lambda: 1_000.0)

    oauth._record_pin_failure("source-a")
    oauth._record_pin_failure("source-b")
    oauth._record_pin_failure("source-a")
    oauth._record_pin_failure("source-c")

    assert list(oauth._PIN_FAILURES) == ["source-a", "source-c"]

def test_localhost_webui_can_reauthorize_with_external_public_url(tmp_path, monkeypatch):
    _configure(
        tmp_path,
        monkeypatch,
        LOCAL_SHELL_MCP_PUBLIC_BASE_URL="https://controller.example.test",
    )
    localhost = TestClient(_app(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 44001))
    callback = "http://127.0.0.1:8765/ui/callback"
    client_id = _register(localhost, callback)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": callback,
        "scope": "shell:read admin:config",
        "resource": "https://controller.example.test",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
        "pin": "correct-admin-pin",
    }
    approved = localhost.post("/oauth/authorize", data=params, follow_redirects=False)
    assert approved.status_code == 302
    code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
    assert "admin:config" in oauth._CODES[code].scope.split()

    remote = TestClient(_app(), base_url="https://evil.example.test", client=("203.0.113.55", 44002))
    remote_callback = "https://evil.example.test/ui/callback"
    remote_id = _register(remote, remote_callback)
    denied = remote.post(
        "/oauth/authorize",
        data={**params, "client_id": remote_id, "redirect_uri": remote_callback},
        follow_redirects=False,
    )
    assert denied.status_code == 302
    remote_code = parse_qs(urlsplit(denied.headers["location"]).query)["code"][0]
    assert "admin:config" not in oauth._CODES[remote_code].scope.split()

def test_complete_authorization_code_flow_and_token_failures(tmp_path, monkeypatch):
    _configure(
        tmp_path,
        monkeypatch,
        LOCAL_SHELL_MCP_OAUTH_ACCESS_TOKEN_TTL_S=120,
        LOCAL_SHELL_MCP_OAUTH_CODE_TTL_S=30,
    )
    client = TestClient(_app())
    redirect = "https://client.test/callback?existing=1"
    client_id = _register(client, redirect)
    verifier = "verifier-with-enough-entropy"
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect,
        "scope": "shell:read shell:execute",
        "resource": "http://testserver",
        "state": "opaque-state",
        "code_challenge": _challenge(verifier),
        "code_challenge_method": "S256",
        "pin": "correct-admin-pin",
    }

    approved = client.post("/oauth/authorize", data=params, follow_redirects=False)
    assert approved.status_code == 302
    parsed = urlsplit(approved.headers["location"])
    query = parse_qs(parsed.query)
    code = query["code"][0]
    assert query["state"] == ["opaque-state"]
    assert query["iss"] == ["http://testserver"]
    assert "existing=1" in parsed.query

    unsupported = client.post("/oauth/token", data={"grant_type": "password"})
    assert unsupported.json()["error"] == "unsupported_grant_type"
    unknown = client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": "missing"},
    )
    assert unknown.json()["error"] == "invalid_grant"

    mismatch = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": "wrong",
            "redirect_uri": redirect,
            "code_verifier": verifier,
        },
    )
    assert "mismatch" in mismatch.json()["error_description"]

    bad_pkce = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_verifier": "wrong",
        },
    )
    assert "PKCE" in bad_pkce.json()["error_description"]

    token_response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        },
    )
    assert token_response.status_code == 200
    body = token_response.json()
    assert body["expires_in"] == 120
    claims = jwt.decode(
        body["access_token"],
        "oauth-test-secret-that-is-more-than-32-bytes",
        algorithms=["HS256"],
        audience="http://testserver",
        issuer="http://testserver",
    )
    assert claims["client_id"] == client_id
    assert claims["scope"] == oauth._scope_value()
    assert body["scope"] == oauth._scope_value()
    assert claims["exp"] > claims["iat"]

    reused = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        },
    )
    assert reused.json()["error"] == "invalid_grant"

def test_expired_code_capacity_pruning_and_pkce_variants(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, LOCAL_SHELL_MCP_OAUTH_CODE_TTL_S=1)
    client = TestClient(_app())
    client_id = _register(client)

    expired = oauth.AuthCode(
        code="expired",
        client_id=client_id,
        redirect_uri="https://client.test/callback",
        scope="shell:read",
        resource="http://testserver",
        code_challenge=None,
        code_challenge_method=None,
        created_at=int(time.time()) - 100,
    )
    oauth._CODES[expired.code] = expired
    response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": expired.code,
            "client_id": client_id,
            "redirect_uri": expired.redirect_uri,
        },
    )
    assert response.json()["error"] == "invalid_grant"

    oauth._CODES.clear()
    oauth._CODES["used"] = oauth.AuthCode(
        code="used",
        client_id=client_id,
        redirect_uri="https://client.test/callback",
        scope="shell:read",
        resource="http://testserver",
        code_challenge=None,
        code_challenge_method=None,
        used=True,
    )
    oauth._CLIENTS["old"] = oauth.OAuthClient(
        client_id="old",
        redirect_uris=["https://old.test/cb"],
        created_at=0,
        approved=True,
    )
    oauth._CLIENTS["stale-pending"] = oauth.OAuthClient(
        client_id="stale-pending",
        redirect_uris=["https://pending.test/cb"],
        created_at=0,
    )
    monkeypatch.setattr(oauth, "MAX_OAUTH_CODES", 2)
    for index in range(4):
        oauth._CODES[str(index)] = oauth.AuthCode(
            code=str(index),
            client_id=client_id,
            redirect_uri="https://client.test/callback",
            scope="shell:read",
            resource="http://testserver",
            code_challenge=None,
            code_challenge_method=None,
            created_at=100 + index,
        )
    oauth._prune_oauth_state(now=100_000)
    assert "used" not in oauth._CODES
    assert "old" in oauth._CLIENTS
    assert "stale-pending" not in oauth._CLIENTS

    for index in range(4):
        oauth._CODES[str(index)] = oauth.AuthCode(
            code=str(index),
            client_id=client_id,
            redirect_uri="https://client.test/callback",
            scope="shell:read",
            resource="http://testserver",
            code_challenge=None,
            code_challenge_method=None,
            created_at=100_000,
        )
    oauth._prune_oauth_state(now=100_000)
    assert len(oauth._CODES) <= 2

    assert oauth._verify_pkce(expired, None) is True
    plain = oauth.AuthCode(
        code="plain",
        client_id="c",
        redirect_uri="https://x.test",
        scope="",
        resource="",
        code_challenge="secret",
        code_challenge_method="plain",
    )
    assert oauth._verify_pkce(plain, None) is False
    assert oauth._verify_pkce(plain, "secret") is True
    assert oauth._verify_pkce(plain, "other") is False

def test_authorization_capacity_error_and_no_pin_hint(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN", "")
    get_settings.cache_clear()
    client = TestClient(_app())
    client_id = _register(client)
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://client.test/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }
    form = client.get("/oauth/authorize", params=params)
    assert "No admin PIN is configured" in form.text

    monkeypatch.setattr(oauth, "MAX_OAUTH_CODES", 0)
    response = client.post("/oauth/authorize", data=params)
    assert "Too many pending authorization requests" in response.text

def test_authorization_page_is_compact_and_follows_system_theme(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    client_id = _register(client)
    response = client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://client.test/callback",
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
        },
    )
    assert response.status_code == 200
    assert "Authorize connection" in response.text
    assert "test client" in response.text
    assert "ChatGPT" not in response.text
    assert 'name="pin"' in response.text
    assert 'autocomplete="current-password"' in response.text
    assert 'name="client_id"' in response.text
    assert "prefers-color-scheme: dark" in response.text
    assert "Read workspace" not in response.text
    assert "LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN" not in response.text

def test_unnamed_oauth_client_has_neutral_authorization_label(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    registered = client.post(
        "/oauth/register", json={"redirect_uris": ["https://client.test/callback"]}
    )
    assert registered.status_code == 201
    assert registered.json()["client_name"] == "OAuth client"
    params = {
        "response_type": "code",
        "client_id": registered.json()["client_id"],
        "redirect_uri": "https://client.test/callback",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
    }
    form = client.get("/oauth/authorize", params=params)
    assert "<strong>OAuth client</strong> wants to access your workspace" in form.text
    assert "ChatGPT" not in form.text


@pytest.mark.parametrize(("host", "expected"), [
    ("0.0.0.0", "http://127.0.0.1:9876"),
    ("::1", "http://[::1]:9876"),
    ("127.0.0.1", "http://127.0.0.1:9876"),
])
def test_controller_url_fallback_uses_configured_listener(tmp_path, monkeypatch, host, expected):
    from local_shell_mcp import downloads, remote_transfer

    _configure(tmp_path, monkeypatch, LOCAL_SHELL_MCP_HOST=host, LOCAL_SHELL_MCP_PORT="9876")
    monkeypatch.delenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL")
    get_settings.cache_clear()
    assert oauth.public_base_url() == expected
    assert downloads._public_base_url() == remote_transfer._public_base_url() == expected


def _connector_code(client, resource=None):
    redirect = "https://client.test/callback"
    registration = client.post("/oauth/register", json={"redirect_uris": [redirect]})
    assert registration.status_code in {200, 201}
    client_id = registration.json()["client_id"]
    verifier = "verifier-with-enough-entropy"
    params = {
        "response_type": "code", "client_id": client_id,
        "redirect_uri": redirect, "code_challenge": _challenge(verifier),
        "code_challenge_method": "S256", "pin": "correct-admin-pin",
    }
    if resource is not None:
        params["resource"] = resource
    response = client.post("/oauth/authorize", data=params, follow_redirects=False)
    if response.status_code != 302:
        return response, None
    code = parse_qs(urlsplit(response.headers["location"]).query)["code"][0]
    return response, {
        "grant_type": "authorization_code", "code": code,
        "client_id": client_id, "redirect_uri": redirect, "code_verifier": verifier,
    }


@pytest.mark.parametrize("resource", [
    None, "http://testserver", "http://testserver/",
    "http://testserver/mcp", "http://testserver/mcp/",
])
def test_connector_resource_aliases(tmp_path, monkeypatch, resource):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    approved, form = _connector_code(client, resource)
    assert approved.status_code == 302
    if resource:
        form["resource"] = resource
    body = client.post("/oauth/token", data=form).json()
    assert body["expires_in"] == 3600
    assert body["refresh_token"]
    claims = oauth.validate_bearer_token(body["access_token"])
    assert claims["aud"] == "http://testserver"
    assert claims["exp"] - claims["iat"] == 3600


def test_connector_rejects_other_resources_and_accepts_legacy_audiences(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(_app())
    for resource in ("https://other.test", "http://testserver/other", "http://testserver/mcp?x=1"):
        response, _ = _connector_code(client, resource)
        assert response.status_code == 400
        token = oauth.issue_access_token(client_id="old", scope="shell:read", resource=resource)
        with pytest.raises(jwt.InvalidAudienceError):
            oauth.validate_bearer_token(token)
    for resource in ("http://testserver/", "http://testserver/mcp"):
        token = oauth.issue_access_token(client_id="old", scope="shell:read", resource=resource)
        assert oauth.validate_bearer_token(token)["aud"] == resource

    _, form = _connector_code(client)
    assert client.post("/oauth/token", data={**form, "resource": "https://other.test"}).json()["error"] == "invalid_target"
    assert client.post("/oauth/token", data=form).status_code == 200


@pytest.mark.parametrize("backend", ["file", "sqlite"])
def test_refresh_rotation_scope_binding_expiry_and_revoke(tmp_path, monkeypatch, backend):
    _configure(tmp_path, monkeypatch, LOCAL_SHELL_MCP_OAUTH_ACCESS_TOKEN_TTL_S=120,
               LOCAL_SHELL_MCP_STATE_BACKEND=backend)
    app = _app()
    app.router.routes.append(Route("/oauth/revoke", oauth.oauth_revoke, methods=["POST"]))
    client = TestClient(app)
    _, form = _connector_code(client, "http://testserver/mcp")
    body = client.post("/oauth/token", data=form).json()
    refresh = {
        "grant_type": "refresh_token", "client_id": form["client_id"],
        "refresh_token": body["refresh_token"],
    }
    assert body["expires_in"] == 120
    assert "refresh_token" in client.get("/.well-known/oauth-authorization-server").json()["grant_types_supported"]
    assert client.post("/oauth/token", data={**refresh, "client_id": "wrong"}).json()["error"] == "invalid_grant"
    assert client.post("/oauth/token", data={**refresh, "resource": "https://other.test"}).json()["error"] == "invalid_target"
    assert client.post("/oauth/token", data={**refresh, "scope": "admin:config"}).json()["error"] == "invalid_scope"
    assert client.post("/oauth/token", data={**refresh, "refresh_token": "invalid.abc.é"}).json()["error"] == "invalid_grant"
    assert body["refresh_token"].encode() not in oauth.get_state_store().read_bytes(oauth.REFRESH_STORE)

    # No in-memory refresh registry; a recreated app reads the persistent grant.
    oauth._CLIENTS.clear()
    oauth._CODES.clear()
    get_settings.cache_clear()
    client = TestClient(app)
    rotated = client.post("/oauth/token", data={**refresh, "scope": "shell:read", "resource": "http://testserver/"}).json()
    assert rotated["refresh_token"] != body["refresh_token"]
    assert oauth.validate_bearer_token(rotated["access_token"])["scope"] == "shell:read"
    assert client.post("/oauth/token", data=refresh).json()["error"] == "invalid_grant"
    assert client.post("/oauth/token", data={**refresh, "refresh_token": rotated["refresh_token"]}).json()["error"] == "invalid_grant"

    _, form = _connector_code(client)
    body = client.post("/oauth/token", data=form).json()
    refresh.update(client_id=form["client_id"], refresh_token=body["refresh_token"])
    assert client.post("/oauth/revoke", data={"token": body["refresh_token"], "client_id": "wrong"}).status_code == 200
    rotated = client.post("/oauth/token", data=refresh).json()
    assert rotated["refresh_token"]
    assert client.post("/oauth/revoke", data={"token": rotated["refresh_token"], "client_id": form["client_id"]}).status_code == 200
    assert client.post("/oauth/token", data={**refresh, "refresh_token": rotated["refresh_token"]}).json()["error"] == "invalid_grant"

    _, form = _connector_code(client)
    body = client.post("/oauth/token", data=form).json()
    refresh.update(client_id=form["client_id"], refresh_token=body["refresh_token"])
    now = time.time()
    monkeypatch.setattr(oauth.time, "time", lambda: now + oauth.REFRESH_IDLE_TTL + 1)
    assert client.post("/oauth/token", data=refresh).json()["error"] == "invalid_grant"


def _rand_id(rng: random.Random, lo: int = 2, hi: int = 16) -> str:
    chars = string.ascii_letters + string.digits + "-_"
    return "".join(rng.choice(chars) for _ in range(rng.randint(lo, hi)))


@pytest.mark.parametrize("backend", ["file", "sqlite"])
@pytest.mark.parametrize("grace_s", [0, 120])
def test_refresh_replay_state_machine_property(tmp_path, monkeypatch, backend, grace_s):
    """Stateful property check for refresh rotation, replay grace, survival, revocation, and bounds."""

    rng = random.Random(101 + grace_s)
    _configure(
        tmp_path,
        monkeypatch,
        LOCAL_SHELL_MCP_OAUTH_ACCESS_TOKEN_TTL_S=120,
        LOCAL_SHELL_MCP_OAUTH_REFRESH_REPLAY_GRACE_S=grace_s,
        LOCAL_SHELL_MCP_STATE_BACKEND=backend,
    )
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(oauth, "audit", lambda ev, **kw: events.append((ev, kw)))
    clock = [int(time.time())]
    monkeypatch.setattr(oauth.time, "time", lambda: float(clock[0]))

    app = _app()
    app.router.routes.append(Route("/oauth/revoke", oauth.oauth_revoke, methods=["POST"]))
    client = TestClient(app)
    _, form = _connector_code(client, "http://testserver/mcp")
    cid = form["client_id"]
    active = client.post("/oauth/token", data=form).json()["refresh_token"]

    alive, superseded, issued = True, [], [active]
    seen = {active}

    def rotate_model(new_tok: str) -> None:
        nonlocal active, superseded
        if grace_s > 0:
            superseded = [(t, at) for t, at in superseded if clock[0] - at <= grace_s]
            superseded.append((active, clock[0]))
            superseded = superseded[-oauth.REFRESH_REPLAY_HISTORY :]
        active = new_tok
        issued.append(new_tok)
        seen.add(new_tok)

    for step in range(24):
        if not alive:
            r = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": cid, "refresh_token": rng.choice(issued)})
            assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
            break
        stale = [t for t in issued if t != active]
        choices = ["active", "tick", "bad"] + (["replay", "replay"] if stale else [])
        op = "revoke" if step == 20 else rng.choice(choices)
        ev_start = len(events)

        if op == "tick":
            clock[0] += rng.choice([0, 1, max(1, grace_s // 2), grace_s, grace_s + 1])
            continue
        if op == "active":
            r = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": cid, "refresh_token": active})
            assert r.status_code == 200 and r.json()["refresh_token"] not in seen
            rotate_model(r.json()["refresh_token"])
        elif op == "replay":
            tok = rng.choice(stale)
            graced = grace_s > 0 and any(t == tok and clock[0] - at <= grace_s for t, at in superseded)
            r = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": cid, "refresh_token": tok})
            step_ev = events[ev_start:]
            if graced:
                assert r.status_code == 200 and r.json()["refresh_token"] not in seen
                assert any(e == "oauth_refresh_replay_grace" for e, _ in step_ev)
                rotate_model(r.json()["refresh_token"])
            else:
                assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
                fails = [kw for e, kw in step_ev if e == "oauth_token_failed"]
                assert len(fails) == 1 and fails[0]["reason"] == "replay"
                if grace_s == 0:
                    alive = False
        elif op == "bad":
            bad_tok, bad_cid = (active[:-4] + "AAAA", cid) if rng.random() < 0.5 else (active, f"wrong-{_rand_id(rng)}")
            r = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": bad_cid, "refresh_token": bad_tok})
            assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
        elif op == "revoke":
            assert client.post("/oauth/revoke", data={"token": rng.choice(issued), "client_id": cid}).status_code == 200
            alive = False

        raw = oauth.get_state_store().read_bytes(oauth.REFRESH_STORE) or b"{}"
        grants = json.loads(raw.decode())
        if alive:
            row = next(iter(grants.values()))
            assert len(row.get("superseded", [])) <= oauth.REFRESH_REPLAY_HISTORY
            if grace_s == 0:
                assert row.get("superseded", []) == []
        else:
            assert grants == {}
    assert all(tok.encode() not in (oauth.get_state_store().read_bytes(oauth.REFRESH_STORE) or b"") for tok in issued)
    assert all(tok not in json.dumps(events) for tok in issued)


def test_oauth_token_failures_audited_and_grace_setting_property(tmp_path, monkeypatch):
    """All /oauth/token failure reasons audit once without leaking secrets, and grace rejects negatives."""

    rng = random.Random(2026)
    _configure(tmp_path, monkeypatch, LOCAL_SHELL_MCP_OAUTH_ACCESS_TOKEN_TTL_S=120)
    for neg in (-1, -60, -rng.randint(2, 10_000)):
        monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_REFRESH_REPLAY_GRACE_S", str(neg))
        get_settings.cache_clear()
        with pytest.raises(ValueError, match="oauth_refresh_replay_grace_s"):
            get_settings()
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_REFRESH_REPLAY_GRACE_S", "0")
    get_settings.cache_clear()

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(oauth, "audit", lambda ev, **kw: events.append((ev, kw)))
    clock = [int(time.time())]
    monkeypatch.setattr(oauth.time, "time", lambda: float(clock[0]))
    client = TestClient(_app())

    def check_fail(data: dict, err: str, gt: str, reason: str, secrets: tuple[str, ...] = ()) -> None:
        start = len(events)
        resp = client.post("/oauth/token", data=data)
        assert resp.status_code == 400 and resp.json()["error"] == err
        fails = [kw for e, kw in events[start:] if e == "oauth_token_failed"]
        assert len(fails) == 1 and fails[0]["grant_type"] == gt and fails[0]["reason"] == reason
        dumped = json.dumps(fails[0])
        assert all(s not in dumped for s in secrets if s)

    for gt in ("", "client_credentials", _rand_id(rng)):
        if gt not in {"authorization_code", "refresh_token"}:
            check_fail({"grant_type": gt}, "unsupported_grant_type", gt or "missing", "unsupported_grant_type")

    check_fail(
        {"grant_type": "authorization_code", "code": _rand_id(rng, 8, 16), "client_id": "x", "redirect_uri": "https://client.test/callback"},
        "invalid_grant", "authorization_code", "unknown_code",
    )
    _, ok_form = _connector_code(client)
    assert client.post("/oauth/token", data=ok_form).status_code == 200
    check_fail(ok_form, "invalid_grant", "authorization_code", "unknown_code", (ok_form["code_verifier"],))

    for ttl in (1, rng.randint(5, 300)):
        monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_CODE_TTL_S", str(ttl))
        get_settings.cache_clear()
        _, exp_form = _connector_code(client)
        clock[0] += ttl + rng.randint(1, 60)
        check_fail(exp_form, "invalid_grant", "authorization_code", "expired_code", (exp_form["code_verifier"],))
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_CODE_TTL_S", "300")
    get_settings.cache_clear()

    for field, bad in (("client_id", f"bad-{_rand_id(rng)}"), ("redirect_uri", f"https://evil.test/{_rand_id(rng)}")):
        _, m_form = _connector_code(client)
        m_form[field] = bad
        check_fail(m_form, "invalid_grant", "authorization_code", "client_or_redirect_mismatch", (m_form["code_verifier"],))

    for bad_v in ("", _rand_id(rng, 43, 50)):
        _, p_form = _connector_code(client)
        p_form["code_verifier"] = bad_v
        check_fail(p_form, "invalid_grant", "authorization_code", "pkce_failed", (bad_v,))

    for grace in (0, 60):
        monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_REFRESH_REPLAY_GRACE_S", str(grace))
        get_settings.cache_clear()
        _, r_form = _connector_code(client)
        rt1 = client.post("/oauth/token", data=r_form).json()["refresh_token"]
        rt2 = client.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": r_form["client_id"], "refresh_token": rt1}).json()["refresh_token"]
        if grace > 0:
            clock[0] += grace + 1
        check_fail({"grant_type": "refresh_token", "client_id": r_form["client_id"], "refresh_token": rt1}, "invalid_grant", "refresh_token", "replay", (rt1, rt2))
    _, t_form = _connector_code(client)
    check_fail({**t_form, "resource": "https://other.test"}, "invalid_target", "authorization_code", "invalid_target")
    rt_live = client.post("/oauth/token", data=t_form).json()["refresh_token"]
    check_fail({"grant_type": "refresh_token", "client_id": t_form["client_id"], "refresh_token": "bad.tok.sig"}, "invalid_grant", "refresh_token", "invalid_token")
    check_fail({"grant_type": "refresh_token", "client_id": "wrong", "refresh_token": rt_live}, "invalid_grant", "refresh_token", "unknown_grant", (rt_live,))
    check_fail({"grant_type": "refresh_token", "client_id": t_form["client_id"], "refresh_token": rt_live, "resource": "https://other.test"}, "invalid_target", "refresh_token", "invalid_target", (rt_live,))
    check_fail({"grant_type": "refresh_token", "client_id": t_form["client_id"], "refresh_token": rt_live, "scope": "admin:config"}, "invalid_scope", "refresh_token", "invalid_scope", (rt_live,))


def test_mcp_well_known_public_boundary_and_routes_property(tmp_path, monkeypatch):
    """/mcp/.well-known/* mirrors canonical metadata without auth while /mcp* stays 401."""

    from starlette.responses import JSONResponse

    from local_shell_mcp.auth import AuthMiddleware, _is_public_path
    from local_shell_mcp.main import _with_oauth_routes

    rng = random.Random(777)
    _configure(tmp_path, monkeypatch, LOCAL_SHELL_MCP_UI_ENABLED="false", LOCAL_SHELL_MCP_REMOTE_ENABLED="false")
    monkeypatch.delenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL", raising=False)
    get_settings.cache_clear()

    for suffix in ("oauth-protected-resource", "oauth-authorization-server", *(_rand_id(rng) for _ in range(20))):
        assert _is_public_path(f"/mcp/.well-known/{suffix}") is True
    for bad in ("/mcp", "/mcp/", "/mcp/.well-known", "/mcp/.well-known-x/a", "/mcp2/.well-known/a", *(f"/mcp/{_rand_id(rng)}" for _ in range(20))):
        assert _is_public_path(bad) is False

    inner = Starlette(routes=[Route("/mcp", lambda req: JSONResponse({"ok": True}), methods=["GET", "POST", "DELETE"])])
    app = _with_oauth_routes(inner)
    app.add_middleware(AuthMiddleware)
    client = TestClient(app, base_url="http://internal")

    for _ in range(8):
        headers = {
            "x-forwarded-proto": rng.choice(["http", "https", "ws", "wss"]),
            "x-forwarded-host": f"h{_rand_id(rng, 3, 8).lower().replace('_', '-')}.example.test{rng.choice(['', ':8443'])}",
        }
        mcp_prm = client.get("/mcp/.well-known/oauth-protected-resource", headers=headers)
        assert mcp_prm.status_code == 200 and mcp_prm.headers["cache-control"] == "no-store"
        assert mcp_prm.json() == client.get("/.well-known/oauth-protected-resource", headers=headers).json()
        mcp_as = client.get("/mcp/.well-known/oauth-authorization-server", headers=headers)
        assert mcp_as.status_code == 200
        assert mcp_as.json() == client.get("/.well-known/oauth-authorization-server", headers=headers).json()
        for method in ("GET", "POST", "DELETE"):
            assert client.request(method, "/mcp", headers=headers).status_code == 401


def test_refresh_grant_capacity_failure_is_audited(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(oauth, "audit", lambda ev, **kw: events.append((ev, kw)))
    client = TestClient(_app())
    _, form = _connector_code(client)

    monkeypatch.setattr(oauth, "MAX_REFRESH_GRANTS", 0)
    start = len(events)
    response = client.post("/oauth/token", data=form)

    assert response.status_code == 503
    assert response.json() == {"error": "temporarily_unavailable"}
    fails = [kw for event, kw in events[start:] if event == "oauth_token_failed"]
    assert len(fails) == 1
    assert fails[0]["grant_type"] == "authorization_code"
    assert fails[0]["reason"] == "refresh_grant_capacity"
