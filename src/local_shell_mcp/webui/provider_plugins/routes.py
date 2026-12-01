"""Controller-only configuration for explicitly approved provider plugins."""
from __future__ import annotations

import json

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from ..provider_profiles import (
    _CHANNEL_PREFIX,
    _OWNER,
    _access,
    _validate,
)
from ..routes import _body, _repo
from . import model_channel_metadata
from .runtime import open_plugin, registry


def result(value):
    return JSONResponse(value, headers={"Cache-Control": "no-store"})


def _channel(catalog, name, plugin, auth):
    models = [model_channel_metadata(model) for model in catalog["models"]]
    if not models:
        raise ValueError("Provider plugin has no available models")
    kind, base = models[0]["provider"], models[0]["base_url"]
    if any(m["provider"] != kind or m["base_url"] != base for m in models):
        raise ValueError("A plugin channel must use a single API protocol and base URL")
    by_id = {m["model"]: m for m in models}
    value = _validate({
        "provider": kind, "name": name, "base_url": base, "api_key": auth["key"],
        "models": list(by_id), "auto_discover": False,
        "model_contexts": {key: m["context_window"] for key, m in by_id.items()
                           if 1 <= m.get("context_window", 0) <= 2_000_000},
    })
    if not value.get("name"):
        raise ValueError("A plugin channel requires a name")
    value["api_key"] = ""  # Plugin credentials never enter the native API-key path.
    value["model_output_limits"] = {key: m["max_output_tokens"] for key, m in by_id.items()
                                    if m.get("max_output_tokens")}
    value["provider_plugin"] = {
        "plugin": plugin, "provider": catalog["id"], "auth": auth,
        "models": {key: m["wire_model"] for key, m in by_id.items()},
    }
    return value


def _insert(value):
    name = value["name"]
    with _repo().database.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT value FROM settings WHERE owner=? AND key LIKE ?",
                          (_OWNER, _CHANNEL_PREFIX + "%")).fetchall()
        existing = [json.loads(row[0]) for row in rows]
        if any(ch["name"].lower() == name.lower() for ch in existing):
            raise HTTPException(409, detail="Channel name already exists")
        if len(existing) >= 64:
            raise HTTPException(400, detail="At most 64 named channels are supported")
        db.execute("INSERT INTO settings(owner,key,value) VALUES(?,?,?)",
                   (_OWNER, _CHANNEL_PREFIX + name, json.dumps(value)))


async def plugin_routes(request):
    _access(request)
    try:
        if request.method == "GET":
            return result({"plugins": sorted(registry())})
        body = await _body(request)
        action = body.get("action")
        if action in {"usage", "refresh"}:
            name = body.get("name")
            if not isinstance(name, str):
                raise ValueError("Channel name required")
            value = _repo().setting(_OWNER, _CHANNEL_PREFIX + name)
            binding = value.get("provider_plugin") if isinstance(value, dict) else None
            if not binding:
                raise ValueError("Unknown plugin channel")
            async with open_plugin(binding["plugin"]) as (host, _):
                params = {"provider": binding["provider"], "auth": binding["auth"]}
                if action == "usage":
                    return result({"usage": await host.call("usage", params)})
                discovered = await host.call("discover", params)
                updated = _channel(discovered, name, binding["plugin"], binding["auth"])
            if (updated["provider"], updated["base_url"]) != (value["provider"], value["base_url"]):
                raise ValueError("Provider plugin endpoint changed; reconnect explicitly")
            updated["model_sampling"] = {m: v for m, v in (value.get("model_sampling") or {}).items()
                                         if m in updated["models"]}
            updated["model_contexts"].update({m: v for m, v in value.get("model_contexts", {}).items()
                                              if m in updated["models"]})
            with _repo().database.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT value FROM settings WHERE owner=? AND key=?",
                                 (_OWNER, _CHANNEL_PREFIX + name)).fetchone()
                if not row or json.loads(row[0]) != value:
                    raise HTTPException(409, detail="Channel changed; retry refreshing")
                db.execute("UPDATE settings SET value=? WHERE owner=? AND key=?",
                           (json.dumps(updated), _OWNER, _CHANNEL_PREFIX + name))
            return result({"name": name})
        plugin = body.get("plugin")
        if not isinstance(plugin, str) or action not in {"inspect", "prompt", "connect"}:
            raise ValueError("Invalid provider plugin operation")
        async with open_plugin(plugin) as (host, catalog):
            if action == "inspect":
                return result({"providers": catalog})
            provider = body.get("provider")
            if not isinstance(provider, str) or type(body.get("method")) is not int:
                raise ValueError("Invalid provider plugin authentication method")
            selected = next((p for p in catalog if p["id"] == provider), None)
            if not selected or not any(m["index"] == body["method"] and m["type"] == "api"
                                       for m in selected["methods"]):
                raise ValueError("Only API-key plugin authentication is supported")
            params = {"provider": provider, "method": body["method"],
                      "answers": body.get("answers", {})}
            if action == "prompt":
                return result(await host.call("prompt", params))
            auth = await host.call("apiKey", {**params, "key": body.get("api_key")})
            discovered = await host.call("discover", {"provider": provider, "auth": auth})
            value = _channel(discovered, body.get("name"), plugin, auth)
            _insert(value)
            return result({"name": value["name"]})
    except HTTPException:
        raise
    except (ValueError, OSError, KeyError, TypeError) as exc:
        # Do not reflect plugin-provided exception text.
        raise HTTPException(400, detail="Provider plugin operation failed; check configuration and credentials") from exc
