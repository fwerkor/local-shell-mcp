from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import jwt
from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .audit import audit
from .settings import Settings, get_settings
from .ui_security import (
    has_valid_cli_local_token,
    is_loopback_connection,
    is_loopback_target,
    ui_local_token_context,
)

PUBLIC_PATHS = {
    "/health", "/healthz",
    "/readyz",
    "/docs",
    "/openapi.json",
    "/join",
    "/join.ps1",
    "/remote/worker-bundle.tgz",
    "/remote/register",
    "/remote/resume",
    "/remote/endpoint-proof",
    "/remote/poll",
    "/remote/heartbeat",
    "/remote/result",
}
HUMAN_UI_API_PREFIX = "/api/ui/"
LIVE_UI_API_PREFIX = "/api/live/"
_ACTION_OAUTH_CALLBACK_PATH = re.compile(r"^/api/actions/[A-Za-z0-9_-]{1,128}/oauth/callback$")
CONTROLLER_API_PREFIX = "/api/lsm/controller/"
_REQUEST_BODY_SCOPE_KEY = "local_shell_mcp.request_body"
_REMOTE_TRANSFER_PREFIX = "/remote/transfer/"


def _is_public_path(path: str) -> bool:
    ui_path = "/" + get_settings().ui_path.strip("/")
    return (
        path == "/"
        or path in PUBLIC_PATHS
        or path.startswith("/remote/gui/stream/")
        or path.startswith(_REMOTE_TRANSFER_PREFIX)
        or path.startswith("/.well-known/")
        or path.startswith("/mcp/.well-known/")
        or path.startswith("/oauth/")
        or path.startswith("/download/")
        or path.startswith("/api/ui/files/download/")
        or path in {ui_path, ui_path + "/", ui_path + "/callback", ui_path + "/wallpaper"}
        or path.startswith(ui_path + "/assets/")
    )


MCP_DISCOVERY_METHODS = {
    "initialize",
    "notifications/initialized",
    "ping",
    "tools/list",
    "resources/list",
    "resources/templates/list",
    "prompts/list",
}


@dataclass
class Principal:
    email: str | None
    subject: str | None
    claims: dict[str, Any]


_CURRENT_PRINCIPAL: ContextVar[Principal | None] = ContextVar(
    "local_shell_mcp_current_principal", default=None
)


def current_principal() -> Principal | None:
    return _CURRENT_PRINCIPAL.get()


def principal_scopes(principal: Principal) -> set[str]:
    raw = principal.claims.get("scope", "")
    if isinstance(raw, str):
        return {item for item in raw.split() if item}
    if isinstance(raw, (list, tuple, set)):
        return {str(item) for item in raw if str(item)}
    return set()


def require_scopes(
    principal: Principal, required: list[str] | tuple[str, ...] | set[str]
) -> None:
    required_set = {str(scope) for scope in required if str(scope)}
    if not required_set:
        return
    if principal.claims.get("auth") in {
        "none",
        "native-tui",
        "local-cli",
        "localhost-bypass",
    }:
        return
    missing = sorted(required_set - principal_scopes(principal))
    if not missing:
        return
    required_value = " ".join(sorted(required_set))
    raise HTTPException(
        status_code=403,
        detail=f"OAuth token is missing required scope(s): {', '.join(missing)}",
        headers={
            "WWW-Authenticate": (
                f'Bearer error="insufficient_scope", scope="{required_value}"'
            )
        },
    )


def require_current_scopes(required: list[str] | tuple[str, ...] | set[str]) -> None:
    """Enforce scopes for an authenticated HTTP MCP call.

    Stdio and direct in-process calls have no HTTP principal. auth_mode=none and the
    explicit localhost/native bypasses are intentionally unrestricted.
    """

    principal = current_principal()
    if principal is not None:
        require_scopes(principal, required)


def required_scopes_for_http_tool(path: str, method: str | None = None) -> tuple[str, ...]:
    """Map the compatibility REST tool surface to the scopes declared by MCP tools."""

    read = ("shell:read",)
    write = ("shell:read", "shell:write")
    execute = ("shell:read", "shell:execute")
    browser = ("browser:use",)
    browser_write = ("browser:use", "shell:write")
    browser_execute = ("browser:use", "shell:execute")
    file_share = ("shell:read", "file:share")

    if path.startswith("/tools/download/"):
        return file_share
    if path in {
        "/tools/write_file",
        "/tools/edit_file",
        "/tools/delete",
    }:
        return write
    if path in {
        "/tools/run_shell",
        "/tools/shell_start",
        "/tools/shell_send",
        "/tools/shell_kill",
    }:
        return execute
    if path == "/tools/browser/text":
        return browser
    if path == "/tools/browser/capture":
        return browser_write
    if path == "/tools/playwright/run_script":
        return browser_execute
    if path.startswith("/tools/"):
        return read
    return ()


def _client_host(request: Request) -> str:
    return request.client.host if request.client else ""


def _is_localhost(request: Request) -> bool:
    host = _client_host(request)
    return host in {"127.0.0.1", "::1", "localhost"}


def _host_header_is_loopback(request: Request) -> bool:
    value = request.headers.get("host", "").strip()
    if not value:
        return False
    if value.startswith("["):
        end = value.find("]")
        host = value[1:end] if end >= 0 else value.strip("[]")
    else:
        host = value.split(":", 1)[0]
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_direct_localhost_request(request: Request) -> bool:
    """Return whether an HTTP request came directly from a loopback client.

    Reverse proxies commonly connect to the service over loopback. Requiring a loopback
    Host header and rejecting forwarding metadata prevents that proxy hop from inheriting
    the local development bypass for a public client.
    """

    forwarded_headers = (
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
    )
    return (
        _is_localhost(request)
        and _host_header_is_loopback(request)
        and not any(request.headers.get(name) for name in forwarded_headers)
    )


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip()
    return None


def _is_cross_origin_request(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    host = request.headers.get("host") or request.url.netloc
    expected = f"{request.url.scheme}://{host}".rstrip("/")
    return origin.rstrip("/") != expected


def _verify_oauth(request: Request, settings: Settings) -> Principal:
    from .oauth import ALL_OAUTH_SCOPES, public_base_url, validate_bearer_token

    token = _extract_token(request)
    if not token:
        metadata_url = public_base_url(request) + "/.well-known/oauth-protected-resource"
        raise HTTPException(
            status_code=401,
            detail="Missing OAuth bearer token",
            headers={
                "WWW-Authenticate": (
                    f'Bearer resource_metadata="{metadata_url}", '
                    f'scope="{" ".join(ALL_OAUTH_SCOPES)}"'
                )
            },
        )
    try:
        claims = validate_bearer_token(token, request)
    except jwt.PyJWTError as exc:
        audit("oauth_auth_failed", error=str(exc), path=str(request.url.path), ip=_client_host(request))
        raise HTTPException(status_code=401, detail=f"Invalid OAuth bearer token: {exc}") from exc
    return Principal(email=None, subject=claims.get("sub"), claims=claims)


def verify_request(request: Request) -> Principal:
    settings = get_settings()
    path = str(request.url.path)
    if path == "/mcp" and is_loopback_target(request) and has_valid_cli_local_token(request):
        return Principal(email="localhost", subject="local-cli", claims={"auth": "local-cli"})
    if (
        path.startswith(HUMAN_UI_API_PREFIX)
        and is_loopback_target(request)
        and has_valid_cli_local_token(request)
    ):
        return Principal(email="localhost", subject="local-cli", claims={"auth": "local-cli"})
    if path.startswith(HUMAN_UI_API_PREFIX) and is_loopback_connection(request):
        ui_context = ui_local_token_context(request)
        if ui_context is not None:
            return Principal(
                email=ui_context.email,
                subject=ui_context.subject,
                claims={
                    "auth": "ui-session",
                    "scope": " ".join(ui_context.scopes),
                },
            )
    if path.startswith((HUMAN_UI_API_PREFIX, LIVE_UI_API_PREFIX, CONTROLLER_API_PREFIX)):
        token = _extract_token(request)
        if token:
            from .live_channel import get_live_channel_manager

            auth_context = get_live_channel_manager().authenticate_context(token)
            if auth_context is not None:
                channel, subject, scopes = auth_context
                return Principal(
                    email=None,
                    subject=subject,
                    claims={
                        "auth": "live-channel",
                        "scope": " ".join(scopes),
                        "live_id": channel.live_id,
                    },
                )
            # The React UI authenticates controller calls with its access token.
            claims = None
            try:
                from .oauth import validate_bearer_token

                claims = validate_bearer_token(token, request)
            except jwt.PyJWTError:
                claims = None
            if claims is not None and not (
                settings.auth_mode == "none" and _is_cross_origin_request(request)
            ):
                return Principal(email=None, subject=claims.get("sub"), claims=claims)
            if settings.auth_mode == "none":
                raise HTTPException(status_code=401, detail="Invalid live workspace credential")
    # LibreChat Agent Trigger ingress uses a distinct, revocable source API
    # key. It must NEVER inherit OAuth/PIN/localhost-bypass authentication;
    # neither arbitrary OAuth bearer nor a browser cookie may emit an event.
    if (settings.ui_enabled and settings.state_backend == "sqlite" and
            (path == "/api/agents/v1/events" or path.startswith("/api/agents/v1/events/"))):
        from .sqlite_store import shared_database
        from .webui.event_triggers import validate_source_key

        authorization = request.headers.get("authorization", "")
        if not authorization.lower().startswith("bearer "):
            raise HTTPException(401, detail="A remote Agent event API key is required")
        source = validate_source_key(shared_database(settings.state_dir.resolve()),
                                     authorization[7:].strip())
        if source is None:
            raise HTTPException(401, detail="Invalid or revoked Agent event API key")
        return Principal(email=None, subject=source["owner"], claims={
            "auth": "agent-event", "scope": "agent:event",
            "source_key_id": source["id"],
            "source_permissions": source["permissions"],
        })
    if settings.auth_mode == "none":
        if path.startswith((HUMAN_UI_API_PREFIX, LIVE_UI_API_PREFIX, CONTROLLER_API_PREFIX)) and _is_cross_origin_request(
            request
        ):
            raise HTTPException(
                status_code=401,
                detail="A live workspace credential is required for cross-origin UI access",
            )
        return Principal(email=None, subject="anonymous", claims={"auth": "none"})
    if (
        settings.auth_bypass_localhost
        and settings.mode == "http"
        and _is_direct_localhost_request(request)
    ):
        return Principal(email="localhost", subject="localhost", claims={"auth": "localhost-bypass"})
    if settings.auth_mode == "oauth":
        principal = _verify_oauth(request, settings)
    else:
        raise HTTPException(status_code=500, detail=f"Unsupported auth_mode: {settings.auth_mode}")
    if not path.startswith(HUMAN_UI_API_PREFIX):
        audit("auth_ok", subject=principal.subject, path=path, ip=_client_host(request))
    return principal


class RequestBodyTooLarge(RuntimeError):
    pass


async def _read_body(receive: Receive, max_bytes: int | None = None) -> bytes:
    chunks = []
    total = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        chunk = message.get("body", b"")
        total += len(chunk)
        if max_bytes is not None and total > max_bytes:
            raise RequestBodyTooLarge(
                f"Request body exceeds the configured {max_bytes} byte limit"
            )
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _body_receive(body: bytes, original_receive: Receive) -> Receive:
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return await original_receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _mcp_methods_from_body(body: bytes) -> set[str]:
    if not body:
        return set()
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return set()

    messages = payload if isinstance(payload, list) else [payload]
    methods = set()
    for message in messages:
        if isinstance(message, dict) and isinstance(message.get("method"), str):
            methods.add(message["method"])
    return methods


def _is_mcp_discovery_request(scope: Scope, body: bytes | None) -> bool:
    if scope.get("path") != "/mcp":
        return False

    method = scope.get("method", "").upper()
    if method == "OPTIONS":
        return True
    if method != "POST" or body is None:
        return False

    methods = _mcp_methods_from_body(body)
    return bool(methods) and methods <= MCP_DISCOVERY_METHODS


class McpSessionLimitMiddleware:
    """Bound stateful Streamable HTTP sessions created by the MCP SDK."""

    def __init__(self, app: ASGIApp, session_manager: Any):
        self.app = app
        self.session_manager = session_manager
        self._creation_lock = asyncio.Lock()
        self._pending_creations = 0

    @staticmethod
    def _is_new_session(scope: Scope) -> bool:
        if scope.get("type") != "http":
            return False
        if scope.get("path") != "/mcp" or scope.get("method", "").upper() != "POST":
            return False
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        return b"mcp-session-id" not in headers

    def _active_session_count(self) -> int:
        instances = getattr(self.session_manager, "_server_instances", None)
        if not isinstance(instances, dict):
            return 0
        owners = getattr(self.session_manager, "_session_owners", None)
        for session_id, transport in list(instances.items()):
            if not bool(getattr(transport, "is_terminated", False)):
                continue
            instances.pop(session_id, None)
            if isinstance(owners, dict):
                owners.pop(session_id, None)
        return len(instances)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._is_new_session(scope):
            await self.app(scope, receive, send)
            return

        rejected_limit: int | None = None
        async with self._creation_lock:
            limit = max(1, get_settings().mcp_max_sessions)
            if self._active_session_count() + self._pending_creations >= limit:
                rejected_limit = limit
            else:
                self._pending_creations += 1

        if rejected_limit is not None:
            response = JSONResponse(
                {
                    "ok": False,
                    "error": "mcp_session_limit",
                    "message": f"MCP session limit reached: {rejected_limit}",
                },
                status_code=429,
            )
            await response(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        finally:
            async with self._creation_lock:
                self._pending_creations = max(0, self._pending_creations - 1)


class AuthMiddleware:
    """ASGI middleware for OAuth bearer verification."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        from .webui.frontend import is_public_frontend

        # Startup config is public for the login screen, but a valid bearer
        # must receive the owner-specific feature flags after login.
        if path == "/api/config" and scope.get("method") in {"GET", "HEAD"}:
            request = Request(scope, receive)
            if _extract_token(request):
                try:
                    request.state.principal = _verify_oauth(request, get_settings())
                except HTTPException:
                    # Expired or invalid credentials still get the anonymous
                    # config; no private feature flags are exposed.
                    pass
                else:
                    token = _CURRENT_PRINCIPAL.set(request.state.principal)
                    try:
                        await self.app(scope, receive, send)
                    finally:
                        _CURRENT_PRINCIPAL.reset(token)
                    return
            await self.app(scope, receive, send)
            return

        if (_is_public_path(path)
            # An IdP browser redirect has no bearer header. The Action callback
            # separately verifies the one-use state and HttpOnly CSRF binding;
            # POST /oauth/bind remains bearer-authenticated.
            or (scope.get("method") == "GET" and _ACTION_OAUTH_CALLBACK_PATH.fullmatch(path) is not None)
            or (path == "/health" and scope.get("method") in {"GET", "HEAD"})
            or (path in {"/api/auth/lsm", "/api/auth/refresh", "/api/auth/logout"}
                and scope.get("method") == "POST")
            or is_public_frontend(path, scope.get("method", ""))):
            await self.app(scope, receive, send)
            return

        body = scope.get(_REQUEST_BODY_SCOPE_KEY)
        downstream_receive = receive
        if path == "/mcp" and scope.get("method", "").upper() == "POST":
            if body is None:
                try:
                    body = await _read_body(
                        receive, max(1, get_settings().max_http_request_bytes)
                    )
                except RequestBodyTooLarge as exc:
                    response = JSONResponse(
                        {
                            "ok": False,
                            "error": "request_too_large",
                            "message": str(exc),
                        },
                        status_code=413,
                    )
                    await response(scope, receive, send)
                    return
            downstream_receive = _body_receive(body, receive)

        settings = get_settings()
        if (
            settings.auth_mode == "oauth"
            and not settings.require_auth_for_mcp_discovery
            and _is_mcp_discovery_request(scope, body)
        ):
            await self.app(scope, downstream_receive, send)
            return

        try:
            request = Request(scope, downstream_receive)
            request.state.principal = verify_request(request)
        except HTTPException as exc:
            headers = getattr(exc, "headers", None) or {}
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=headers)
            await response(scope, downstream_receive, send)
            return

        token = _CURRENT_PRINCIPAL.set(request.state.principal)
        try:
            await self.app(scope, downstream_receive, send)
        finally:
            _CURRENT_PRINCIPAL.reset(token)


class EmbeddedUiCorsMiddleware:
    """Allow sandboxed MCP Apps to call authenticated human/live UI APIs.

    The embedded app never uses browser cookies or ambient credentials. In OAuth
    mode a bearer token is still required, so allowing the sandbox origin does not
    bypass endpoint authentication.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    @staticmethod
    def _eligible(scope: Scope) -> bool:
        path = str(scope.get("path") or "")
        return path.startswith(HUMAN_UI_API_PREFIX) or path.startswith(LIVE_UI_API_PREFIX)

    @staticmethod
    def _headers() -> list[tuple[bytes, bytes]]:
        return [
            (b"access-control-allow-origin", b"*"),
            (b"access-control-allow-methods", b"GET, POST, PUT, DELETE, OPTIONS"),
            (b"access-control-allow-headers", b"Authorization, Content-Type"),
            (b"access-control-max-age", b"600"),
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not self._eligible(scope):
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        if scope.get("method", "").upper() == "OPTIONS" and b"origin" in headers:
            response = JSONResponse({}, status_code=204, headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Max-Age": "600",
            })
            await response(scope, receive, send)
            return

        async def send_with_cors(message: Message) -> None:
            if message.get("type") == "http.response.start" and b"origin" in headers:
                mutable = list(message.get("headers", []))
                existing = {key.lower() for key, _ in mutable}
                for key, value in self._headers():
                    if key not in existing:
                        mutable.append((key, value))
                message["headers"] = mutable
            await send(message)

        await self.app(scope, receive, send_with_cors)


class RequestBodyLimitMiddleware:
    """Bound HTTP request buffering before auth, routing, or JSON parsing."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method", "").upper() in {
            "GET",
            "HEAD",
            "OPTIONS",
        }:
            await self.app(scope, receive, send)
            return

        if ((scope.get("method", "").upper() == "POST" and scope.get("path", "") in {"/api/files", "/api/files/images"})
                or scope.get("path", "").startswith("/remote/transfer/upload/")
                or scope.get("path", "") in {"/api/ui/files/upload",
                    "/api/lsm/controller/attachments/upload", "/api/lsm/controller/files/upload"}):
            # Upload tickets validate an exact byte count and SHA-256 while streaming.
            # Buffering here would turn the transfer back into a memory-bound request.
            await self.app(scope, receive, send)
            return

        limit = max(1, get_settings().max_http_request_bytes)
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        raw_content_length = headers.get(b"content-length")
        if raw_content_length:
            try:
                content_length = int(raw_content_length)
            except ValueError:
                content_length = None
            if content_length is not None and content_length > limit:
                response = JSONResponse(
                    {
                        "ok": False,
                        "error": "request_too_large",
                        "message": (
                            f"Request body exceeds the configured {limit} byte limit"
                        ),
                    },
                    status_code=413,
                )
                await response(scope, receive, send)
                return

        try:
            body = await _read_body(receive, limit)
        except RequestBodyTooLarge as exc:
            response = JSONResponse(
                {
                    "ok": False,
                    "error": "request_too_large",
                    "message": str(exc),
                },
                status_code=413,
            )
            await response(scope, receive, send)
            return

        scope[_REQUEST_BODY_SCOPE_KEY] = body
        await self.app(scope, _body_receive(body, receive), send)


# Backwards-compatible alias.
CloudflareAccessMiddleware = AuthMiddleware
