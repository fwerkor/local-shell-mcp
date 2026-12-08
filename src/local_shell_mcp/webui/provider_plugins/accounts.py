"""Per-channel credential snapshots and serialized plugin authentication."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from ..actions import ActionRepository
from ..provider_profiles import _CHANNEL_PREFIX, _OWNER
from ..routes import _repo

_locks = WeakValueDictionary()


def channel_lock(name):
    lock = _locks.get(name)
    if lock is None:
        lock = asyncio.Lock()
        _locks[name] = lock
    return lock


def validate_auth(auth):
    if not isinstance(auth, dict) or len(json.dumps(auth)) > 65536:
        raise ValueError("Invalid plugin credentials")
    if auth.get("type") == "api":
        if not isinstance(auth.get("key"), str) or not auth["key"]:
            raise ValueError("Invalid plugin credentials")
    elif auth.get("type") == "oauth":
        if (not isinstance(auth.get("access"), str) or not auth["access"]
                or not isinstance(auth.get("refresh"), str)
                or type(auth.get("expires")) not in {float, int}):
            raise ValueError("Invalid plugin credentials")
    else:
        raise ValueError("Invalid plugin credentials")
    return auth


def seal(auth):
    return ActionRepository(_repo().database)._cipher().encrypt(
        json.dumps(validate_auth(auth)).encode()).decode()


def unseal(binding):
    if "auth" in binding:
        # Support the first development implementation; next write seals it.
        return validate_auth(binding["auth"])
    try:
        raw = ActionRepository(_repo().database)._cipher().decrypt(binding["credentials"].encode())
        return validate_auth(json.loads(raw))
    except Exception as exc:
        raise ValueError("Plugin credentials are unavailable; reconnect the channel") from exc


def load(name):
    value = _repo().setting(_OWNER, _CHANNEL_PREFIX + name)
    if not isinstance(value, dict) or not value.get("provider_plugin"):
        raise ValueError("Plugin channel no longer exists")
    return value


def save_auth(name, expected, auth):
    """A stale stream cannot overwrite a newer sign-in or resurrect a deletion."""
    credentials = seal(auth)
    database = _repo().database
    with database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT value FROM settings WHERE owner=? AND key=?",
                         (_OWNER, _CHANNEL_PREFIX + name)).fetchone()
        if not row:
            raise ValueError("Plugin channel no longer exists")
        value = json.loads(row[0])
        binding = value.get("provider_plugin") or {}
        if binding.get("identity") != expected.get("identity") or (
                binding.get("plugin"), binding.get("provider")) != (
                expected.get("plugin"), expected.get("provider")):
            raise ValueError("Plugin channel changed; retry")
        if binding.get("credentials") != expected.get("credentials") or binding.get("auth") != expected.get("auth"):
            raise ValueError("Plugin credentials changed; retry")
        binding.pop("auth", None)
        binding["credentials"] = credentials
        db.execute("UPDATE settings SET value=? WHERE owner=? AND key=?",
                   (json.dumps(value), _OWNER, _CHANNEL_PREFIX + name))
    expected.clear()
    expected.update(binding)


@asynccontextmanager
async def open_account(name, *, timeout=30, expected=None):
    """Serialize operations that may rotate a refresh token for this channel."""
    from .runtime import open_plugin
    lock = channel_lock(name)
    await lock.acquire()
    held = True

    def release():
        nonlocal held
        if held:
            held = False
            lock.release()

    try:
        value = load(name)
        binding = value["provider_plugin"]
        if expected and (binding.get("identity"), binding["plugin"], binding["provider"]) != (
                expected.get("identity"), expected["plugin"], expected["provider"]):
            raise ValueError("Plugin channel changed; retry")
        auth = unseal(binding)
        async with open_plugin(binding["plugin"], timeout) as (host, catalog):
            def persist(updated):
                save_auth(name, binding, updated)
            host.on_auth = persist
            host.release_account_lock = release
            yield host, catalog, value, auth
    finally:
        release()


async def refresh_plugin_accounts(database):
    """Keep OAuth credentials warm independently of channel routing state."""
    with database.connect() as db:
        rows = db.execute(
            "SELECT value FROM settings WHERE owner=? AND key LIKE ? "
            "AND json_extract(value,'$.provider_plugin') IS NOT NULL",
            (_OWNER, _CHANNEL_PREFIX + "%")).fetchall()
    semaphore = asyncio.Semaphore(4)

    async def refresh(row):
        async with semaphore:
            try:
                value = json.loads(row[0])
                if unseal(value["provider_plugin"]).get("type") != "oauth":
                    return
                async with open_account(value["name"]) as (host, _, current, auth):
                    if auth.get("type") == "oauth":
                        await host.call("refreshCredentials", {
                            "provider": current["provider_plugin"]["provider"], "auth": auth})
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Provider credential refresh failed (%s)", type(exc).__name__)

    await asyncio.gather(*(refresh(row) for row in rows))


async def serve_plugin_account_refresh(database):
    while True:
        try:
            await refresh_plugin_accounts(database)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Provider credential refresh cycle failed (%s)", type(exc).__name__)
        await asyncio.sleep(60)
