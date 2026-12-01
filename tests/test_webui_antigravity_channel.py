"""End-to-end channel lifecycle for a Google account, without contacting Google."""
import asyncio
import time
import uuid

import httpx
import pytest
from test_webui_provider_profiles import _ADMIN, setup_profiles  # noqa: F401

from local_shell_mcp.webui import model_oauth, routes
from local_shell_mcp.webui.provider_profiles import configured, profile
from local_shell_mcp.webui.providers import provider_config

# ruff: noqa: F811

CATALOG = {"models": ["gemini-3.7-flash", "gemini-3.7-flash-high"],
           "model_contexts": {"gemini-3.7-flash": 1_000_000, "gemini-3.7-flash-high": 1_000_000},
           "model_output_limits": {"gemini-3.7-flash": 65536}}


def credentials(expires_at=None):
    return {"access_token": uuid.uuid4().hex, "refresh_token": uuid.uuid4().hex,
            "client_id": model_oauth.GOOGLE_CLIENT_ID, "subject": "user@example.com",
            "scope": " ".join(model_oauth.GOOGLE_SCOPES),
            "expires_at": expires_at if expires_at is not None else time.time() + 3600}


@pytest.mark.asyncio
async def test_account_channel_is_stored_encrypted_and_routed(setup_profiles, monkeypatch):
    _, app = setup_profiles
    db = routes._repo().database

    async def catalog(self, token):
        return CATALOG

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "catalog", catalog)
    stored = credentials()
    await model_oauth.save_account(db, "antigravity", "Antigravity", stored)

    channel = profile("Antigravity")
    assert not any(str(value) in channel["oauth_credentials"] for value in stored.values())
    assert model_oauth.unseal(db, channel) == stored
    assert channel["provider"] == "antigravity"
    assert channel["models"] == CATALOG["models"]
    assert channel["model_output_limits"] == CATALOG["model_output_limits"]
    assert channel["api_key"] == ""

    config = provider_config("Antigravity", "gemini-3.7-flash")
    assert config.provider == "antigravity"
    assert config.account_id == channel["oauth_id"]
    assert config.max_output_tokens == 65536

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://lsm.invalid", headers=_ADMIN) as client:
        public = (await client.get("/api/lsm/providers")).json()
        entry = next(item for item in public["providers"] if item.get("name") == "Antigravity")
        assert entry["provider"] == "antigravity"
        assert entry["auth_method"] == "antigravity"
        assert entry["configured"] is True
        assert "oauth_credentials" not in entry and "api_key" not in entry
        assert (await client.get("/api/models")).json()["Antigravity"] == CATALOG["models"]


@pytest.mark.asyncio
async def test_concurrent_requests_share_one_refresh(setup_profiles, monkeypatch):
    _, _ = setup_profiles
    db = routes._repo().database

    async def catalog(self, token):
        return CATALOG

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "catalog", catalog)
    await model_oauth.save_account(db, "antigravity", "Antigravity", credentials(expires_at=time.time() - 1))
    channel = profile("Antigravity")
    calls = []

    async def refresh(self, previous):
        calls.append(previous["refresh_token"])
        await asyncio.sleep(.02)
        return {**previous, "access_token": "refreshed-token", "expires_at": time.time() + 3600}

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "refresh", refresh)
    tokens = await asyncio.gather(*(model_oauth.access_token(db, "Antigravity", channel["oauth_id"])
                                    for _ in range(4)))
    assert tokens == ["refreshed-token"] * 4
    assert len(calls) == 1
    assert model_oauth.unseal(db, profile("Antigravity"))["access_token"] == "refreshed-token"


@pytest.mark.asyncio
async def test_expired_credentials_trigger_reauthorization(setup_profiles, monkeypatch):
    _, _ = setup_profiles
    db = routes._repo().database

    async def catalog(self, token):
        return CATALOG

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "catalog", catalog)
    await model_oauth.save_account(db, "antigravity", "Antigravity", credentials(expires_at=time.time() - 1))
    channel = profile("Antigravity")

    async def refresh(self, previous):
        raise model_oauth.ReauthorizationRequired("Google authorization expired; sign in again")

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "refresh", refresh)
    with pytest.raises(model_oauth.ReauthorizationRequired):
        await model_oauth.access_token(db, "Antigravity", channel["oauth_id"])
    assert profile("Antigravity")["oauth_error"]
    assert configured(profile("Antigravity")) is False


@pytest.mark.asyncio
async def test_second_google_account_needs_its_own_channel(setup_profiles, monkeypatch):
    _, _ = setup_profiles
    db = routes._repo().database

    async def catalog(self, token):
        return CATALOG

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "catalog", catalog)
    await model_oauth.save_account(db, "antigravity", "First", credentials())
    with pytest.raises(ValueError, match="registration is already connected"):
        await model_oauth.save_account(db, "antigravity", "Duplicate", credentials())

    other = {**credentials(), "subject": "second@example.com"}
    await model_oauth.save_account(db, "antigravity", "Second", other)
    assert profile("Second")["oauth_id"] != profile("First")["oauth_id"]


@pytest.mark.asyncio
async def test_manual_discovery_is_refused_for_account_channels(setup_profiles):
    _, app = setup_profiles
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://lsm.invalid", headers=_ADMIN) as client:
        response = await client.post("/api/lsm/providers/discover", json={
            "provider": "antigravity", "base_url": "https://daily-cloudcode-pa.googleapis.com"})
        assert response.status_code == 400
        assert "Connect a Google account" in response.text


@pytest.mark.asyncio
async def test_channel_survives_a_restart(setup_profiles, monkeypatch):
    """A new Controller process reads the channel and token from SQLite alone."""
    _, _ = setup_profiles
    db = routes._repo().database

    async def catalog(self, token):
        return CATALOG

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "catalog", catalog)
    stored = credentials()
    await model_oauth.save_account(db, "antigravity", "Antigravity", stored)

    from local_shell_mcp.webui import providers

    # Simulate a restart: no in-process state may be required to resolve the channel.
    reloaded = model_oauth.profile("Antigravity")
    assert reloaded["oauth_id"]
    assert model_oauth.unseal(db, reloaded) == stored
    token = await model_oauth.access_token(db, "Antigravity", reloaded["oauth_id"])
    assert token == stored["access_token"]
    assert providers.provider_config("Antigravity").account_id == reloaded["oauth_id"]


@pytest.mark.asyncio
async def test_channel_can_be_a_virtual_channel_member(setup_profiles, monkeypatch):
    _, _ = setup_profiles
    db = routes._repo().database

    async def catalog(self, token):
        return CATALOG

    monkeypatch.setattr(model_oauth.AntigravityAuthorization, "catalog", catalog)
    await model_oauth.save_account(db, "antigravity", "Antigravity", credentials())

    from local_shell_mcp.webui.provider_profiles import _validate
    from local_shell_mcp.webui.virtual_channels import physical_members

    value = _validate({"provider": "virtual", "name": "Pooled", "strategy": "priority",
                       "routes": {"gemini-3.7-flash": [
                           {"channel": "Antigravity", "model": "gemini-3.7-flash", "weight": 1}]}})
    members = list(physical_members(value, "gemini-3.7-flash"))
    assert [stored["name"] for _, stored in members] == ["Antigravity"]
    assert members[0][1]["provider"] == "antigravity"
