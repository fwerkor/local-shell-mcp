"""Google account authorization for the Antigravity channel, with no real network."""
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from local_shell_mcp.webui import model_oauth
from local_shell_mcp.webui.provider_errors import ProviderStreamError


@pytest.fixture
def google(monkeypatch):
    """Answer the token and userinfo endpoints; record outgoing form bodies."""
    calls = {"token": [], "userinfo": 0}

    def handle(request):
        if request.url.path.endswith("/token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            calls["token"].append(form)
            if form["grant_type"] == "refresh_token":
                return httpx.Response(200, json={"access_token": "fresh", "expires_in": 3600,
                                                 "token_type": "Bearer"})
            return httpx.Response(200, json={"access_token": "access-1", "refresh_token": "refresh-1",
                                             "expires_in": 3600, "token_type": "Bearer",
                                             "scope": " ".join(model_oauth.GOOGLE_SCOPES)})
        calls["userinfo"] += 1
        return httpx.Response(200, json={"email": "User@Example.com"})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    return calls


def test_authorization_url_uses_registered_redirect_and_pkce():
    url = model_oauth.AntigravityAuthorization().authorize(
        model_oauth.GOOGLE_REDIRECT, "lsm.invalid", "state-1", "nonce-1", "verifier-1", {})
    query = parse_qs(urlsplit(url).query)
    assert urlsplit(url).netloc == "accounts.google.com"
    assert query["redirect_uri"] == [model_oauth.GOOGLE_REDIRECT]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["state-1"]
    assert set(query["scope"][0].split()) == set(model_oauth.GOOGLE_SCOPES)
    # The nonce is not part of Google's authorization request.
    assert "nonce" not in query


def test_reauthorization_hints_the_original_account():
    url = model_oauth.AntigravityAuthorization().authorize(
        model_oauth.GOOGLE_REDIRECT, "lsm.invalid", "s", "n", "v", {"subject": "user@example.com"})
    assert parse_qs(urlsplit(url).query)["login_hint"] == ["user@example.com"]


@pytest.mark.asyncio
async def test_exchange_verifies_identity_and_keeps_refresh_token(google):
    credentials = await model_oauth.AntigravityAuthorization().exchange(
        {"code": "auth-code"}, model_oauth.GOOGLE_REDIRECT, "nonce", "verifier", {})
    assert credentials["access_token"] == "access-1"
    assert credentials["refresh_token"] == "refresh-1"
    assert credentials["subject"] == "user@example.com"
    assert credentials["client_id"] == model_oauth.GOOGLE_CLIENT_ID
    form = google["token"][0]
    assert (form["grant_type"], form["code"], form["redirect_uri"]) == (
        "authorization_code", "auth-code", model_oauth.GOOGLE_REDIRECT)
    assert form["code_verifier"] == "verifier"


@pytest.mark.asyncio
async def test_reauthorization_must_use_the_original_account(google):
    with pytest.raises(ValueError, match="original Google account"):
        await model_oauth.AntigravityAuthorization().exchange(
            {"code": "auth-code"}, model_oauth.GOOGLE_REDIRECT, "n", "v",
            {"subject": "someone-else@example.com"})


@pytest.mark.asyncio
async def test_declined_authorization_is_reported(google):
    with pytest.raises(ValueError, match="declined"):
        await model_oauth.AntigravityAuthorization().exchange(
            {"error": "access_denied"}, model_oauth.GOOGLE_REDIRECT, "n", "v", {})


@pytest.mark.asyncio
async def test_refresh_retains_rotating_refresh_token(google):
    updated = await model_oauth.AntigravityAuthorization().refresh(
        {"access_token": "old", "refresh_token": "refresh-1", "expires_at": 0,
         "client_id": model_oauth.GOOGLE_CLIENT_ID, "subject": "user@example.com"})
    assert updated["access_token"] == "fresh"
    assert updated["refresh_token"] == "refresh-1"
    assert updated["subject"] == "user@example.com"
    assert google["token"][-1]["grant_type"] == "refresh_token"


@pytest.mark.asyncio
async def test_revoked_grant_requires_reauthorization(monkeypatch):
    def handle(request):
        return httpx.Response(400, json={"error": "invalid_grant"})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    with pytest.raises(model_oauth.ReauthorizationRequired):
        await model_oauth.AntigravityAuthorization().refresh(
            {"access_token": "old", "refresh_token": "revoked", "expires_at": 0})


@pytest.mark.asyncio
async def test_catalog_rejects_an_unprovisioned_account(monkeypatch):
    def handle(request):
        if request.url.path.endswith(":loadCodeAssist"):
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"models": {}})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    with pytest.raises(ProviderStreamError):
        await model_oauth.AntigravityAuthorization().catalog("token")


def test_adapter_is_registered_for_channels():
    assert model_oauth.adapter("antigravity").protocol == "antigravity"
    assert model_oauth.adapter("antigravity").redirect_uri == model_oauth.GOOGLE_REDIRECT


def test_credentials_reject_a_malformed_token_response():
    with pytest.raises(ValueError):
        model_oauth._google_credentials({"access_token": "a b", "refresh_token": "r",
                                         "expires_in": 3600}, {})
    with pytest.raises(ValueError):
        model_oauth._google_credentials({"access_token": "a", "refresh_token": "r",
                                         "expires_in": 0}, {})
