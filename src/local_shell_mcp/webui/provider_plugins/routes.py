"""Provider plugin configuration within the existing single-user settings."""
from __future__ import annotations

import json
import uuid

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from ..provider_profiles import (
    _CHANNEL_PREFIX,
    _NAME,
    _OWNER,
    _RESERVED,
    _access,
    _stored_channels,
    _validate,
)
from ..routes import _body, _repo
from . import flows, model_channel_metadata, packages
from .accounts import load, open_account, seal
from .runtime import open_plugin, registry


def result(value):
    return JSONResponse(value, headers={"Cache-Control": "no-store"})


def _reserved(name):
    return name.lower() in _RESERVED or name.lower().endswith("assistants")


def _suggest_name(provider, existing):
    base = provider["name"].strip()
    if not _NAME.fullmatch(base):
        base = "Plugin channel"
    elif _reserved(base):
        base = base[:56] + " account"
    if base.lower() not in existing:
        return base
    for index in range(2, 66):
        suffix = f" {index}"
        candidate = base[:64 - len(suffix)].rstrip() + suffix
        if candidate.lower() not in existing:
            return candidate
    return base


def _check_name(name, *, replace):
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name != name.strip():
        raise HTTPException(400, detail="Invalid channel name: use 1–64 characters, starting with a letter")
    if _reserved(name):
        raise HTTPException(400, detail="Reserved channel name; choose a different name (for example, OpenAI-Codex)")
    existing = _stored_channels()
    match = next((ch for ch in existing if ch["name"].lower() == name.lower()), None)
    if replace:
        if not match or match["name"] != name or not (match.get("provider_plugin") or match.get("oauth_id")):
            raise HTTPException(409, detail="Channel changed; reconnect again")
    elif match:
        raise HTTPException(409, detail="Channel name already exists")
    elif len(existing) >= 64:
        raise HTTPException(400, detail="At most 64 named channels are supported")
    return match


def _channel(catalog, name, plugin, auth):
    models = [model_channel_metadata(model) for model in catalog["models"]]
    if not models:
        raise ValueError("Provider plugin has no available models")
    kind, base = models[0]["provider"], models[0]["base_url"]
    if any(m["provider"] != kind or m["base_url"] != base for m in models):
        raise ValueError("A plugin channel must use a single API protocol and base URL")
    by_id = {m["model"]: m for m in models}
    value = _validate({
        "provider": kind, "name": name, "base_url": base,
        "models": list(by_id), "auto_discover": False,
        "model_contexts": {key: m["context_window"] for key, m in by_id.items()
                           if 1 <= m.get("context_window", 0) <= 2_000_000},
    })
    if not value.get("name"):
        raise ValueError("A plugin channel requires a name")
    value["api_key"] = ""
    value["model_output_limits"] = {key: m["max_output_tokens"] for key, m in by_id.items()
                                    if m.get("max_output_tokens")}
    value["provider_plugin"] = {
        "plugin": plugin, "provider": catalog["id"], "credentials": seal(auth),
        "identity": uuid.uuid4().hex,
        "models": {key: m["wire_model"] for key, m in by_id.items()},
    }
    return value


def _preserve_options(updated, previous):
    updated["enabled"] = previous.get("enabled", True)
    updated["model_sampling"] = {m: v for m, v in (previous.get("model_sampling") or {}).items()
                                 if m in updated["models"]}
    updated["model_contexts"].update({m: v for m, v in previous.get("model_contexts", {}).items()
                                      if m in updated["models"]})


def _save(value, *, replace=False, expected=None):
    name = value["name"]
    with _repo().database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT value FROM settings WHERE owner=? AND key LIKE ?",
                          (_OWNER, _CHANNEL_PREFIX + "%")).fetchall()
        existing = [json.loads(row[0]) for row in rows]
        match = next((ch for ch in existing if ch["name"].lower() == name.lower()), None)
        if replace:
            if (not match or match["name"] != name or match != expected
                    or not (match.get("provider_plugin") or match.get("oauth_id"))):
                raise HTTPException(409, detail="Channel changed; reconnect again")
            _preserve_options(value, match)
            db.execute("UPDATE settings SET value=? WHERE owner=? AND key=?",
                       (json.dumps(value), _OWNER, _CHANNEL_PREFIX + name))
        else:
            if match:
                raise HTTPException(409, detail="Channel name already exists")
            if len(existing) >= 64:
                raise HTTPException(400, detail="At most 64 named channels are supported")
            db.execute("INSERT INTO settings(owner,key,value) VALUES(?,?,?)",
                       (_OWNER, _CHANNEL_PREFIX + name, json.dumps(value)))


def _listed():
    installed = packages.installed()
    return {"plugins": sorted(registry()),
            "installed": {key: value["source"] for key, value in installed.items()}}


async def _remove(plugin):
    with _repo().database.connect() as db:
        rows = db.execute("SELECT value FROM settings WHERE owner=? AND key LIKE ?",
                          (_OWNER, _CHANNEL_PREFIX + "%")).fetchall()
    if any((json.loads(row[0]).get("provider_plugin") or {}).get("plugin") == plugin for row in rows):
        raise HTTPException(409, detail="Delete or reconnect channels using this plugin first")
    await packages.remove(plugin)


async def refresh_saved_plugin_models(name):
    """Discover and persist a plugin channel catalog through the plugin host."""
    async with open_account(name) as (host, _, snapshot, auth):
        binding = snapshot["provider_plugin"]
        discovered = await host.call("discover", {"provider": binding["provider"], "auth": auth})
        # open_account may have persisted a refreshed credential.
        current = load(name)
        if current["provider_plugin"].get("identity") != binding.get("identity"):
            raise ValueError("Plugin channel changed")
        from .accounts import unseal
        updated = _channel(discovered, name, binding["plugin"], unseal(current["provider_plugin"]))
        if (updated["provider"], updated["base_url"]) != (snapshot["provider"], snapshot["base_url"]):
            raise ValueError("Provider plugin endpoint changed; reconnect explicitly")
        updated["provider_plugin"]["identity"] = binding.get("identity")
        _preserve_options(updated, current)
        with _repo().database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM settings WHERE owner=? AND key=?",
                             (_OWNER, _CHANNEL_PREFIX + name)).fetchone()
            if not row or json.loads(row[0]) != current:
                raise HTTPException(409, detail="Channel changed; retry refreshing")
            db.execute("UPDATE settings SET value=? WHERE owner=? AND key=?",
                       (json.dumps(updated), _OWNER, _CHANNEL_PREFIX + name))


async def _refresh(name, *, usage=False):
    if usage:
        async with open_account(name) as (host, _, snapshot, auth):
            binding = snapshot["provider_plugin"]
            return result({"usage": await host.call("usage", {
                "provider": binding["provider"], "auth": auth})})
    await refresh_saved_plugin_models(name)
    return result({"name": name})


async def plugin_routes(request):
    _access(request)
    try:
        if request.method == "GET":
            return result(_listed())
        body = await _body(request)
        action = body.get("action")
        if action in {"status", "code", "cancel"}:
            flow = body.get("flow")
            if not isinstance(flow, str):
                raise ValueError("Sign-in flow required")
            if action == "status":
                try:
                    return result(flows.status(flow))
                except ValueError as exc:
                    raise HTTPException(410, detail="Authorization expired; start again") from exc
            if action == "code":
                try:
                    flows.submit(flow, body.get("code"))
                except ValueError as exc:
                    # These messages are generated by the flow manager, not the plugin.
                    raise HTTPException(400, detail=str(exc)) from exc
            else:
                await flows.cancel(flow)
            return result({"ok": True})
        plugin = body.get("plugin")
        if action == "install":
            identity = await packages.install(body.get("source"))
            return result({"plugin": identity, **_listed()})
        if action in {"update", "remove"}:
            if not isinstance(plugin, str) or plugin not in packages.installed():
                raise ValueError("Unknown installed plugin")
            if action == "update":
                await packages.install(body.get("source") or packages.installed()[plugin]["source"],
                                       plugin_id=plugin)
            else:
                await _remove(plugin)
            return result(_listed())
        if action in {"usage", "refresh"}:
            name = body.get("name")
            if not isinstance(name, str):
                raise ValueError("Channel name required")
            return await _refresh(name, usage=action == "usage")
        if not isinstance(plugin, str) or action not in {"inspect", "prompt", "connect", "authorize"}:
            raise ValueError("Invalid provider plugin operation")
        if action in {"connect", "authorize"}:
            name = body.get("name")
            replace = body.get("replace") is True
            expected = _check_name(name, replace=replace)
        async with open_plugin(plugin) as (host, catalog):
            if action == "inspect":
                existing = {ch["name"].lower() for ch in _stored_channels()}
                return result({"providers": [
                    {**p, "suggested_name": _suggest_name(p, existing)} for p in catalog
                ]})
            provider = body.get("provider")
            method = body.get("method")
            if not isinstance(provider, str) or type(method) is not int:
                raise ValueError("Invalid provider plugin authentication method")
            selected = next((p for p in catalog if p["id"] == provider), None)
            chosen = next((m for m in selected["methods"] if m["index"] == method), None) if selected else None
            if not chosen:
                raise ValueError("Unknown provider plugin authentication method")
            params = {"provider": provider, "method": method, "answers": body.get("answers", {})}
            if action == "prompt":
                return result(await host.call("prompt", params))
            def save(discovered, auth):
                value = _channel(discovered, name, plugin, auth)
                _save(value, replace=replace, expected=expected)
                return value["name"]

            if action == "connect" and chosen["type"] == "api":
                auth = await host.call("apiKey", {**params, "key": body.get("api_key")})
                latest = auth

                def update(value):
                    nonlocal latest
                    latest = value
                host.on_auth = update
                discovered = await host.call("discover", {"provider": provider, "auth": auth})
                return result({"name": save(discovered, latest)})
            if action != "authorize" or chosen["type"] != "oauth":
                raise ValueError("Invalid plugin sign-in method")
        try:
            return result(await flows.start(plugin, params, save))
        except (ValueError, TimeoutError) as exc:
            raise HTTPException(400, detail="Could not start authorization; check the provider plugin and try again") from exc
    except HTTPException:
        raise
    except (ValueError, OSError, KeyError, TypeError, TimeoutError) as exc:
        raise HTTPException(400, detail="Provider plugin operation failed; check configuration and credentials") from exc
