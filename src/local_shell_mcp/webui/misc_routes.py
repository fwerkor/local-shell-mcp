"""First-party React application preferences and optional capability endpoints.

All persistent user settings are in the same Controller SQLite database.
Unavailable services are explicitly disabled rather than pretending that a
speech, search, credit or file backend is running.
"""

from __future__ import annotations

import re

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .routes import _body, _owner, _repo

_MAX_ITEMS = 500
_MAX_PREFERENCE_BYTES = 256 * 1024


async def banner(request: Request):
    _owner(request)
    return JSONResponse(None)


async def files(request: Request):
    owner = _owner(request)
    from .attachments import file_record

    with _repo().database.connect() as db:
        rows = db.execute("SELECT * FROM attachments WHERE owner=? ORDER BY created_at DESC LIMIT 500",
                          (owner,)).fetchall()
    return JSONResponse([file_record(row) for row in rows])


async def preferences(request: Request):
    owner = _owner(request)
    repo = _repo()
    is_pinned = request.path_params["kind"] == "pinned-order"
    key = "user.pinned-order" if is_pinned else "user.favorites"
    if request.method == "GET":
        result = repo.setting(owner, key, [])
        return JSONResponse(result if isinstance(result, list) else [])
    body = await _body(request)
    field = "pinnedOrder" if is_pinned else "favorites"
    items = body.get(field)
    if not isinstance(items, list) or len(items) > _MAX_ITEMS:
        raise HTTPException(400, detail="An array with up to 500 entries is required")
    if len(str(items).encode("utf-8")) > _MAX_PREFERENCE_BYTES:
        raise HTTPException(413, detail="Preferences are too large")
    if is_pinned and not all(isinstance(item, str) for item in items):
        raise HTTPException(400, detail="Pinned-order entries must be strings")
    if not is_pinned and not all(isinstance(item, dict) for item in items):
        raise HTTPException(400, detail="Favorites must be objects")
    repo.save_setting(owner, key, items)
    return JSONResponse(items)


async def speech_config(request: Request):
    _owner(request)
    return JSONResponse({
        "speechToText": {"enabled": False},
        "textToSpeech": {"enabled": False},
    })


async def search_available(request: Request):
    _owner(request)
    # First-party web tools do not require a third-party API key.
    return JSONResponse(True)


async def role(request: Request):
    _owner(request)
    name = request.path_params["role_name"]
    if name not in {"USER", "ADMIN"}:
        raise HTTPException(404, detail="Role does not exist")
    # LSM is a single-user Controller. Ownership and OAuth scopes remain the
    # authority; these UI metadata fields never grant endpoint capabilities.
    from .memory import memory_config
    has_memory = memory_config(_repo(), _owner(request)) is not None
    return JSONResponse({
        "name": name,
        "permissions": {
            # Match the retained React PermissionTypes and Permissions enum
            # wire values exactly. Lowercase interface config keys are NOT
            # interchangeable with these RBAC role-permission identifiers.
            "AGENTS": {"USE": True, "CREATE": True, "SHARE": False, "SHARE_PUBLIC": False},
            "MCP_SERVERS": {"USE": True, "CREATE": False, "SHARE": False, "SHARE_PUBLIC": False},
            "WEB_SEARCH": {"USE": True},
            "PROMPTS": {"USE": False, "CREATE": False, "SHARE": False, "SHARE_PUBLIC": False},
            "BOOKMARKS": {"USE": True},
            "SKILLS": {"USE": True, "CREATE": True, "SHARE": False, "SHARE_PUBLIC": False},
            "SCHEDULES": {"USE": True, "CREATE": True},
            "MEMORIES": {"USE": has_memory, "CREATE": has_memory, "UPDATE": has_memory, "READ": has_memory, "OPT_OUT": True},
        },
    })


async def balance(request: Request):
    _owner(request)
    # This is a client-side visibility shim. LSM does not track vendor credits.
    return JSONResponse({"tokenCredits": 0, "autoRefillEnabled": False})


_FEATURE_DEFAULT_KEY = "conversation.features.global"
_DEFAULT_FEATURES = {"web": True, "mcp": True, "memory": True, "mcpServers": None}


def _validate_feature_change(body: dict) -> dict:
    changes = {}
    for key in ("web", "mcp", "memory"):
        if key in body:
            if type(body[key]) is not bool:
                raise ValueError(f"{key} must be a boolean")
            changes[key] = body[key]
    if "mcpServers" in body:
        servers = body["mcpServers"]
        if servers is not None and (not isinstance(servers, list) or len(servers) > 128 or
            any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name)
                for name in servers) or len(set(servers)) != len(servers)):
            raise ValueError("mcpServers must be null or up to 128 unique server names")
        changes["mcpServers"] = servers
    return changes


def effective_features(owner: str, conversation_id: str | None = None, *, repo=None) -> dict:
    repository = repo or _repo()
    defaults = repository.setting(owner, _FEATURE_DEFAULT_KEY, {})
    result = {**_DEFAULT_FEATURES, **{k: v for k, v in defaults.items()
              if k in _DEFAULT_FEATURES}} if isinstance(defaults, dict) else dict(_DEFAULT_FEATURES)
    if conversation_id:
        saved = repository.setting(owner, "conversation.permissions." + conversation_id, {})
        if isinstance(saved, dict):
            result.update({k: v for k, v in saved.items() if k in _DEFAULT_FEATURES})
    return result


async def feature_defaults(request: Request):
    owner = _owner(request)
    repo = _repo()
    if request.method == "PUT":
        body = await _body(request)
        try:
            changes = _validate_feature_change(body)
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        repo.save_setting(owner, _FEATURE_DEFAULT_KEY,
                          {**effective_features(owner, repo=repo), **changes})
    return JSONResponse(effective_features(owner, repo=repo))


def _conversation_agent_id(repo, owner: str, conversation: dict) -> str | None:
    # Scheduled chats can have an Agent only on the run. A subsequent plain
    # run clears the selection. Do not load the full run state for this lookup.
    with repo.database.connect() as db:
        row = db.execute(
            "SELECT r.agent_id FROM runs r JOIN conversations c ON c.id=r.conversation_id "
            "WHERE c.owner=? AND r.conversation_id=? AND coalesce(json_extract(r.state,'$.historyDeleted'),0)=0 "
            "ORDER BY r.created_at DESC,r.id DESC LIMIT 1",
            (owner, conversation["conversationId"]),
        ).fetchone()
    return row["agent_id"] if row else conversation.get("agent_id")


async def approval_preferences(request: Request):
    from .agents import AgentRepository
    from .approval_settings import CHAT_PREFIX, GLOBAL_KEY, effective_mode, validate_mode

    owner = _owner(request)
    repo = _repo()
    conversation_id = request.path_params.get("conversation_id")
    agent = None
    if conversation_id:
        conversation = repo.conversation(owner, conversation_id)
        if conversation is None:
            raise HTTPException(404, detail="Conversation not found")
        agent_id = _conversation_agent_id(repo, owner, conversation)
        if agent_id:
            agent = AgentRepository(repo.database).get(owner, agent_id)
    key = CHAT_PREFIX + conversation_id if conversation_id else GLOBAL_KEY
    default = "inherit" if conversation_id else "automatic"
    if request.method == "PUT":
        body = await _body(request)
        try:
            mode = validate_mode(body.get("mode"), inherit=bool(conversation_id))
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        repo.save_setting(owner, key, mode)
    mode = repo.setting(owner, key, default)
    effective = effective_mode(repo, owner, conversation_id, agent) if conversation_id else mode
    return JSONResponse({"mode": mode, "effective": effective})


async def conversation_permissions(request: Request):
    from .machine_permissions import (
        _CONVERSATION,
        _stored,
        resolve_access,
        validate_access_map,
    )

    owner = _owner(request)
    conversation_id = request.path_params["conversation_id"]
    repo = _repo()
    convo = repo.conversation(owner, conversation_id)
    if convo is None:
        raise HTTPException(404, detail="Conversation not found")
    key = "conversation.permissions." + conversation_id
    machine_key = _CONVERSATION + conversation_id
    if request.method == "PUT":
        payload = await _body(request)
        try:
            changes = _validate_feature_change(payload)
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        # Never grant access to machines from legacy boolean flags.
        if "machines" in payload:
            try:
                machines = validate_access_map(payload["machines"])
            except ValueError as exc:
                raise HTTPException(400, detail=str(exc)) from exc
            repo.save_setting(owner, machine_key, machines)
        existing = repo.setting(owner, key, {})
        repo.save_setting(owner, key, {**(existing if isinstance(existing, dict) else {}), **changes})
        if "machines" in payload:
            from .durable_tasks import mark_revoked

            mark_revoked(owner)
    flags = effective_features(owner, conversation_id, repo=repo)
    stored = _stored(repo, owner, machine_key)
    effective = resolve_access(owner, conversation_id, repo=repo)
    agent_id = _conversation_agent_id(repo, owner, convo)
    return JSONResponse({**flags, "lsm": False,
                         **({"agentId": agent_id} if agent_id else {}),
                         "machines": stored, "effective": effective,
                         "projectId": convo.get("projectId")})

async def user_key(request: Request):
    _owner(request)
    provider = request.query_params.get("name", "")
    if not provider:
        raise HTTPException(404, detail="Unknown model channel")
    # The API key belongs to the server environment and is never echoed to
    # React. A fixed expiry advertises availability without secret disclosure.
    from .providers import provider_config

    try:
        provider_config(provider)
    except ValueError:
        raise HTTPException(404, detail="Model provider is not configured") from None
    return JSONResponse({"expiresAt": "2099-12-31T23:59:59.000Z"})


async def tool_calls(request: Request):
    owner = _owner(request)
    cid = request.query_params.get("conversationId")
    if not cid or _repo().conversation(owner, cid) is None:
        raise HTTPException(404, detail="Conversation not found")
    # Tool execution is not available in the basic Python text generation
    # runtime. No synthesized tool calls are returned as successful work.
    return JSONResponse([])


async def api_health(request: Request):
    return JSONResponse({"status": "ok"})


async def files_config(request: Request):
    _owner(request)
    from ..settings import get_settings
    from .attachments import MAX_ATTACHMENT_BYTES

    disabled = get_settings().disable_local
    endpoint = {"disabled": disabled, "fileLimit": 32, "fileSizeLimit": MAX_ATTACHMENT_BYTES,
                "totalSizeLimit": MAX_ATTACHMENT_BYTES, "legacyFileUploadUX": True,
                # Storage accepts every format. Native media remains an explicit
                # capability; everything else is delivered as an owner-checked
                # Controller path by GenerationStore, not fabricated model text.
                "supportedMimeTypes": [".*"],
                "defaultLLMDeliveryPath": {
                    "fallback": "none",
                    "overrides": {"image/*": "provider", "application/pdf": "provider"},
                }}
    return JSONResponse({"endpoints": {"default": endpoint, "agents": endpoint},
                         "serverFileSizeLimit": MAX_ATTACHMENT_BYTES, "legacyFileUploadUX": True})


async def web_search_auth(request: Request):
    _owner(request)
    return JSONResponse({"authenticated": True, "authTypes": []})


def misc_routes() -> list[Route]:
    from .machine_permissions import machine_permission_routes

    return [*machine_permission_routes(),
        Route("/health", api_health, methods=["GET"]),
        Route("/api/health", api_health, methods=["GET"]),
        Route("/api/banner", banner, methods=["GET"]),
        Route("/api/keys", user_key, methods=["GET"]),
        Route("/api/agents/tools/calls", tool_calls, methods=["GET"]),
        Route("/api/lsm/approval", approval_preferences, methods=["GET", "PUT"]),
        Route("/api/lsm/approval/{conversation_id}", approval_preferences, methods=["GET", "PUT"]),
        Route("/api/lsm/feature-defaults", feature_defaults, methods=["GET", "PUT"]),
        Route("/api/lsm/preferences/{conversation_id}", conversation_permissions, methods=["GET", "PUT"]),
        Route("/api/files/config", files_config, methods=["GET"]),
        Route("/api/agents/tools/web_search/auth", web_search_auth, methods=["GET"]),
        Route("/api/files", files, methods=["GET"]),
        Route("/api/files/speech/config/get", speech_config, methods=["GET"]),
        Route("/api/search/enable", search_available, methods=["GET"]),
        Route("/api/roles/{role_name}", role, methods=["GET"]),
        Route("/api/balance", balance, methods=["GET"]),
        Route("/api/user/settings/{kind}", preferences, methods=["GET", "POST"]),
    ]
