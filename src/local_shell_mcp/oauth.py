from __future__ import annotations

import base64
import hashlib
import hmac
import html as html_lib
import json
import math
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from functools import lru_cache
from importlib.resources import files
from string import Template
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .audit import audit
from .settings import get_settings
from .state_store import get_state_store, state_lock


@dataclass
class OAuthClient:
    client_id: str
    redirect_uris: list[str] = field(default_factory=list)
    client_name: str | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))
    approved: bool = False


@dataclass
class AuthCode:
    code: str
    client_id: str
    redirect_uri: str
    scope: str
    resource: str
    code_challenge: str | None
    code_challenge_method: str | None
    created_at: int = field(default_factory=lambda: int(time.time()))
    used: bool = False


_CLIENTS: dict[str, OAuthClient] = {}
_CODES: dict[str, AuthCode] = {}
MAX_OAUTH_CLIENTS = 1_024
MAX_OAUTH_CODES = 2_048
MAX_REFRESH_GRANTS = 4_096
REFRESH_STORE = "oauth-refresh-grants.json"
_REFRESH_LOCK = threading.RLock()
DEFAULT_CONNECTOR_ACCESS_TTL = 3600
REFRESH_IDLE_TTL = 90 * 24 * 60 * 60
REFRESH_REPLAY_HISTORY = 4
MAX_REDIRECT_URIS = 10
MAX_OAUTH_URI_LENGTH = 2_048
MAX_CLIENT_NAME_LENGTH = 200
OAUTH_PENDING_CLIENT_TTL_S = 24 * 60 * 60
OAUTH_CLIENT_STORE_VERSION = 1
OAUTH_CLIENT_STORE_FILE_NAME = "oauth-clients.json"
OAUTH_CODE_STORE_VERSION = 1
OAUTH_CODE_STORE_FILE_NAME = "oauth-codes.json"
OAUTH_PIN_FAILURE_LIMIT = 5
OAUTH_PIN_FAILURE_WINDOW_S = 5 * 60
MAX_OAUTH_PIN_SOURCES = 4_096
ALL_OAUTH_SCOPES = (
    "shell:read",
    "shell:write",
    "shell:execute",
    "browser:use",
    "file:share",
    "remote:use",
)
_LEGACY_CLIENT_ID_RE = re.compile(r"local-shell-mcp-[A-Za-z0-9_-]{16,128}\Z")
_CLIENT_STORE_LOCK = threading.RLock()
_CODE_STORE_LOCK = threading.RLock()
_LOADED_CLIENT_STORE_SIGNATURE: tuple[str, str | None, str, str] | None = None
_PIN_FAILURE_LOCK = threading.Lock()
_PIN_FAILURES: OrderedDict[str, deque[float]] = OrderedDict()


def public_base_url(request: Request | None = None) -> str:
    settings = get_settings()
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    if request is not None:
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        if proto == "ws":
            proto = "http"
        elif proto == "wss":
            proto = "https"
        host = (
            request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or request.url.netloc
        )
        return f"{proto}://{host}".rstrip("/")
    from .settings import controller_base_url

    return controller_base_url()


def issuer_url(request: Request | None = None) -> str:
    settings = get_settings()
    return (settings.oauth_issuer or public_base_url(request)).rstrip("/")


def resource_url(request: Request | None = None) -> str:
    settings = get_settings()
    return (settings.oauth_resource or public_base_url(request)).rstrip("/")


def _resource_aliases(request: Request | None = None) -> tuple[str, ...]:
    resource = resource_url(request)
    public = public_base_url(request)
    aliases = {resource, resource + "/"}
    # Only the advertised service root and its actual MCP endpoint are aliases.
    # A separately configured resource identifier is not a wildcard.
    if resource in {public, public + "/mcp"}:
        aliases.update({public, public + "/", public + "/mcp", public + "/mcp/"})
    return tuple(sorted(aliases))


def _canonical_resource(value: str, request: Request) -> str | None:
    return resource_url(request) if value in _resource_aliases(request) else None


def _scopes() -> list[str]:
    return list(ALL_OAUTH_SCOPES)


def _scope_value() -> str:
    return " ".join(ALL_OAUTH_SCOPES)


def _client_store_signature() -> tuple[str, str | None, str, str]:
    settings = get_settings()
    return (
        settings.state_backend,
        settings.state_backend_url,
        settings.state_backend_prefix,
        str(settings.state_dir),
    )


def _load_clients_locked() -> None:
    global _LOADED_CLIENT_STORE_SIGNATURE

    signature = _client_store_signature()
    if (
        get_settings().state_backend == "file"
        and signature == _LOADED_CLIENT_STORE_SIGNATURE
        and _CLIENTS
    ):
        return

    _CLIENTS.clear()
    _LOADED_CLIENT_STORE_SIGNATURE = signature
    raw = get_state_store().read_bytes(OAUTH_CLIENT_STORE_FILE_NAME)
    if raw is None:
        return

    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != OAUTH_CLIENT_STORE_VERSION:
            raise ValueError("unsupported OAuth client store version")
        rows = data.get("clients")
        if not isinstance(rows, dict):
            raise ValueError("OAuth client store clients field is invalid")
        for client_id, row in rows.items():
            if not isinstance(client_id, str) or not isinstance(row, dict):
                continue
            redirect_uris = row.get("redirect_uris")
            if not isinstance(redirect_uris, list) or not all(
                isinstance(uri, str) for uri in redirect_uris
            ):
                continue
            client_name = row.get("client_name")
            if client_name is not None and not isinstance(client_name, str):
                client_name = None
            try:
                created_at = int(row.get("created_at") or 0)
            except (TypeError, ValueError):
                created_at = 0
            _CLIENTS[client_id] = OAuthClient(
                client_id=client_id,
                redirect_uris=redirect_uris,
                client_name=client_name,
                created_at=created_at or int(time.time()),
                approved=bool(row.get("approved", True)),
            )
    except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
        audit("oauth_client_store_unreadable", path=OAUTH_CLIENT_STORE_FILE_NAME, error=repr(exc))
        _CLIENTS.clear()


def _save_clients_locked() -> None:
    persist_pending = get_settings().state_backend != "file"
    payload = {
        "version": OAUTH_CLIENT_STORE_VERSION,
        "clients": {
            client_id: {
                "redirect_uris": client.redirect_uris,
                "client_name": client.client_name,
                "created_at": client.created_at,
                "approved": client.approved,
            }
            for client_id, client in sorted(_CLIENTS.items())
            if persist_pending or client.approved
        },
    }
    get_state_store().write_bytes(
        OAUTH_CLIENT_STORE_FILE_NAME,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        ),
    )


def _load_codes_locked() -> None:
    if get_settings().state_backend == "file":
        return
    raw = get_state_store().read_bytes(OAUTH_CODE_STORE_FILE_NAME)
    _CODES.clear()
    if raw is None:
        return
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != OAUTH_CODE_STORE_VERSION:
            raise ValueError("unsupported OAuth code store version")
        rows = data.get("codes")
        if not isinstance(rows, list):
            raise ValueError("OAuth code store codes field is invalid")
        for row in rows:
            if not isinstance(row, dict):
                continue
            code = str(row.get("code") or "")
            if not code:
                continue
            _CODES[code] = AuthCode(
                code=code,
                client_id=str(row.get("client_id") or ""),
                redirect_uri=str(row.get("redirect_uri") or ""),
                scope=str(row.get("scope") or ""),
                resource=str(row.get("resource") or ""),
                code_challenge=(
                    str(row["code_challenge"])
                    if row.get("code_challenge") is not None
                    else None
                ),
                code_challenge_method=(
                    str(row["code_challenge_method"])
                    if row.get("code_challenge_method") is not None
                    else None
                ),
                created_at=int(row.get("created_at") or 0),
                used=bool(row.get("used", False)),
            )
    except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        audit("oauth_code_store_unreadable", path=OAUTH_CODE_STORE_FILE_NAME, error=repr(exc))
        _CODES.clear()


def _save_codes_locked() -> None:
    if get_settings().state_backend == "file":
        return
    payload = {
        "version": OAUTH_CODE_STORE_VERSION,
        "codes": [
            {
                "code": item.code,
                "client_id": item.client_id,
                "redirect_uri": item.redirect_uri,
                "scope": item.scope,
                "resource": item.resource,
                "code_challenge": item.code_challenge,
                "code_challenge_method": item.code_challenge_method,
                "created_at": item.created_at,
                "used": item.used,
            }
            for item in _CODES.values()
        ],
    }
    get_state_store().write_bytes(
        OAUTH_CODE_STORE_FILE_NAME,
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"),
    )


def _get_client(client_id: str) -> OAuthClient | None:
    with _CLIENT_STORE_LOCK:
        _load_clients_locked()
        return _CLIENTS.get(client_id)


def _prune_clients_locked(now: int, *, reserve_slot: bool = False) -> None:
    for client_id, client in list(_CLIENTS.items()):
        if not client.approved and now - client.created_at > OAUTH_PENDING_CLIENT_TTL_S:
            _CLIENTS.pop(client_id, None)

    while reserve_slot and len(_CLIENTS) >= MAX_OAUTH_CLIENTS:
        pending = [client for client in _CLIENTS.values() if not client.approved]
        if not pending:
            break
        oldest = min(pending, key=lambda client: client.created_at)
        _CLIENTS.pop(oldest.client_id, None)


def _registration_key(
    client_name: str | None,
    redirect_uris: list[str],
) -> tuple[str | None, tuple[str, ...]]:
    """Return the stable identity used for idempotent public-client registration."""

    return client_name, tuple(sorted(set(redirect_uris)))


def _matching_registered_client_locked(
    client_name: str | None,
    redirect_uris: list[str],
) -> OAuthClient | None:
    requested = _registration_key(client_name, redirect_uris)
    matches = [
        client
        for client in _CLIENTS.values()
        if _registration_key(client.client_name, client.redirect_uris) == requested
    ]
    if not matches:
        return None
    return min(matches, key=lambda client: (not client.approved, client.created_at, client.client_id))


def _registration_response(client: OAuthClient, *, reused: bool) -> JSONResponse:
    return _json(
        {
            "client_id": client.client_id,
            "client_id_issued_at": client.created_at,
            "client_name": client.client_name or "OAuth client",
            "redirect_uris": client.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "reused": reused,
        },
        status_code=200 if reused else 201,
    )


def _approve_client(client_id: str) -> OAuthClient | None:
    with _CLIENT_STORE_LOCK, state_lock(OAUTH_CLIENT_STORE_FILE_NAME):
        _load_clients_locked()
        client = _CLIENTS.get(client_id)
        if client is None:
            return None
        if not client.approved:
            client.approved = True
            _save_clients_locked()
            audit("oauth_client_approved", client_id=client_id)
        return client


def _persist_legacy_client(client_id: str, redirect_uri: str) -> OAuthClient | None:
    if not _LEGACY_CLIENT_ID_RE.fullmatch(client_id):
        return None
    with _CLIENT_STORE_LOCK, state_lock(OAUTH_CLIENT_STORE_FILE_NAME):
        _load_clients_locked()
        existing = _CLIENTS.get(client_id)
        if existing is not None:
            return existing
        _prune_clients_locked(int(time.time()), reserve_slot=True)
        if len(_CLIENTS) >= MAX_OAUTH_CLIENTS:
            return None
        client = OAuthClient(
            client_id=client_id,
            redirect_uris=[redirect_uri],
            client_name=None,
            approved=True,
        )
        _CLIENTS[client_id] = client
        _save_clients_locked()
    audit("oauth_client_migrated", client_id=client_id, redirect_uris=[redirect_uri])
    return client


def protected_resource_metadata(request: Request) -> dict[str, Any]:
    return {
        "resource": resource_url(request),
        "authorization_servers": [issuer_url(request)],
        "scopes_supported": _scopes(),
        "resource_documentation": f"{public_base_url(request)}/docs",
    }


def authorization_server_metadata(request: Request) -> dict[str, Any]:
    issuer = issuer_url(request)
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "registration_endpoint": f"{issuer}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "revocation_endpoint": f"{issuer}/oauth/revoke",
        "revocation_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": _scopes(),
        "authorization_response_iss_parameter_supported": True,
        "resource_parameter_supported": True,
    }


def _json(data: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status_code, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


async def oauth_protected_resource(request: Request) -> JSONResponse:
    return _json(protected_resource_metadata(request))


async def oauth_server_metadata(request: Request) -> JSONResponse:
    return _json(authorization_server_metadata(request))


def _prune_oauth_state(now: int | None = None) -> None:
    now = int(time.time()) if now is None else now
    with _CODE_STORE_LOCK, state_lock(OAUTH_CODE_STORE_FILE_NAME):
        _load_codes_locked()
        code_ttl = max(1, get_settings().oauth_code_ttl_s)
        for code, item in list(_CODES.items()):
            if item.used or now - item.created_at > code_ttl:
                _CODES.pop(code, None)
        while len(_CODES) > MAX_OAUTH_CODES:
            oldest = min(_CODES, key=lambda key: _CODES[key].created_at)
            _CODES.pop(oldest, None)
        _save_codes_locked()
    with _CLIENT_STORE_LOCK, state_lock(OAUTH_CLIENT_STORE_FILE_NAME):
        _load_clients_locked()
        _prune_clients_locked(now)
        if get_settings().state_backend != "file":
            _save_clients_locked()


def _validate_redirect_uri(uri: str) -> str | None:
    if not uri or len(uri) > MAX_OAUTH_URI_LENGTH:
        return "redirect_uri is empty or too long"
    parsed = urlsplit(uri)
    if not parsed.scheme or parsed.fragment:
        return "redirect_uri must be absolute and must not contain a fragment"
    if parsed.scheme in {"http", "https"} and not parsed.netloc:
        return "HTTP redirect_uri must include a host"
    return None


async def oauth_register(request: Request) -> JSONResponse:
    _prune_oauth_state()
    try:
        body = await request.json()
    except Exception:
        return _json(
            {"error": "invalid_client_metadata", "error_description": "Request body must be JSON"},
            status_code=400,
        )
    raw_redirects = body.get("redirect_uris", [])
    if (
        not isinstance(raw_redirects, list)
        or not raw_redirects
        or len(raw_redirects) > MAX_REDIRECT_URIS
    ):
        return _json(
            {
                "error": "invalid_redirect_uri",
                "error_description": f"Provide 1 to {MAX_REDIRECT_URIS} redirect_uris",
            },
            status_code=400,
        )
    redirect_uris = [str(x) for x in raw_redirects if isinstance(x, str)]
    if len(redirect_uris) != len(raw_redirects):
        return _json(
            {
                "error": "invalid_redirect_uri",
                "error_description": "redirect_uris must contain strings",
            },
            status_code=400,
        )
    for uri in redirect_uris:
        error = _validate_redirect_uri(uri)
        if error:
            return _json(
                {"error": "invalid_redirect_uri", "error_description": error}, status_code=400
            )
    client_name = body.get("client_name") if isinstance(body.get("client_name"), str) else None
    if client_name and len(client_name) > MAX_CLIENT_NAME_LENGTH:
        return _json(
            {"error": "invalid_client_metadata", "error_description": "client_name is too long"},
            status_code=400,
        )
    with _CLIENT_STORE_LOCK, state_lock(OAUTH_CLIENT_STORE_FILE_NAME):
        _load_clients_locked()
        now = int(time.time())
        _prune_clients_locked(now)
        existing = _matching_registered_client_locked(client_name, redirect_uris)
        if existing is not None:
            audit(
                "oauth_client_reused",
                client_id=existing.client_id,
                redirect_uris=existing.redirect_uris,
            )
            return _registration_response(existing, reused=True)
        _prune_clients_locked(now, reserve_slot=True)
        if len(_CLIENTS) >= MAX_OAUTH_CLIENTS:
            return _json(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "OAuth client registry is full",
                },
                status_code=503,
            )
        client_id = "local-shell-mcp-" + secrets.token_urlsafe(24)
        client = OAuthClient(
            client_id=client_id,
            redirect_uris=redirect_uris,
            client_name=client_name,
        )
        _CLIENTS[client_id] = client
        if get_settings().state_backend != "file":
            _save_clients_locked()
    audit("oauth_client_registered", client_id=client_id, redirect_uris=redirect_uris)
    return _registration_response(client, reused=False)


def _validate_authorize_params(params: dict[str, str]) -> str | None:
    if params.get("response_type") != "code":
        return "Only response_type=code is supported"
    if not params.get("client_id"):
        return "Missing client_id"
    if not params.get("redirect_uri"):
        return "Missing redirect_uri"
    _prune_oauth_state()
    client = _get_client(params["client_id"])
    if not client and not _LEGACY_CLIENT_ID_RE.fullmatch(params["client_id"]):
        return "Unknown client_id"
    if not client:
        redirect_error = _validate_redirect_uri(params["redirect_uri"])
        if redirect_error:
            return redirect_error
    elif params["redirect_uri"] not in client.redirect_uris:
        return "redirect_uri is not registered for this client"
    if not params.get("code_challenge"):
        return "Missing code_challenge"
    if params.get("code_challenge_method") != "S256":
        return "Only code_challenge_method=S256 is supported"
    return None


def _hidden_inputs(params: dict[str, str]) -> str:
    return "\n".join(
        f'<input type="hidden" name="{html_lib.escape(k, quote=True)}" value="{html_lib.escape(v, quote=True)}" />'
        for k, v in params.items()
    )


@lru_cache(maxsize=1)
def _authorize_template() -> Template:
    template = files("local_shell_mcp").joinpath("oauth_authorize.html").read_text(encoding="utf-8")
    return Template(template)


@lru_cache(maxsize=1)
def _oauth_logo_data_uri() -> str:
    logo = files("local_shell_mcp").joinpath("ui_static", "logo.svg").read_bytes()
    encoded = base64.b64encode(logo).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def _authorize_form(
    params: dict[str, str],
    error: str | None = None,
    *,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    settings = get_settings()
    scope = _scope_value() + (" admin:config" if "admin:config" in params.get("scope", "").split() else "")
    client = _get_client(params.get("client_id", ""))
    client_name = client.client_name if client and client.client_name else "OAuth client"
    error_html = (
        f'<div class="notice notice-error" role="alert">{html_lib.escape(error)}</div>'
        if error
        else ""
    )
    if settings.oauth_admin_pin:
        pin_field = """<label class="field" for="pin">
          <span>Admin PIN</span>
          <input id="pin" type="password" name="pin" autocomplete="current-password"
                 placeholder="Enter your PIN" required />
        </label>"""
    else:
        pin_field = """<div class="notice notice-warning" role="status">
          No admin PIN is configured. Approval is unprotected.
        </div>"""
    normalized_params = {**params, "scope": scope}
    logo_data_uri = html_lib.escape(_oauth_logo_data_uri(), quote=True)
    html = _authorize_template().substitute(
        logo_url=logo_data_uri,
        favicon_url=logo_data_uri,
        client_name=html_lib.escape(client_name),
        error_html=error_html,
        hidden_inputs=_hidden_inputs(normalized_params),
        pin_field=pin_field,
    )
    response_headers = {"Cache-Control": "no-store", **(headers or {})}
    return HTMLResponse(html, status_code=status_code, headers=response_headers)


def _pin_source(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _prune_pin_failures_locked(now: float) -> None:
    cutoff = now - OAUTH_PIN_FAILURE_WINDOW_S
    for source, failures in list(_PIN_FAILURES.items()):
        while failures and failures[0] <= cutoff:
            failures.popleft()
        if not failures:
            _PIN_FAILURES.pop(source, None)


def _pin_retry_after_locked(failures: deque[float], now: float) -> int:
    if len(failures) < OAUTH_PIN_FAILURE_LIMIT:
        return 0
    return max(1, math.ceil(failures[0] + OAUTH_PIN_FAILURE_WINDOW_S - now))


def _pin_retry_after(source: str) -> int:
    now = time.monotonic()
    with _PIN_FAILURE_LOCK:
        _prune_pin_failures_locked(now)
        failures = _PIN_FAILURES.get(source)
        if failures is not None:
            _PIN_FAILURES.move_to_end(source)
        return _pin_retry_after_locked(failures, now) if failures else 0


def _record_pin_failure(source: str) -> int:
    now = time.monotonic()
    with _PIN_FAILURE_LOCK:
        _prune_pin_failures_locked(now)
        failures = _PIN_FAILURES.get(source)
        if failures is None:
            while len(_PIN_FAILURES) >= MAX_OAUTH_PIN_SOURCES:
                _PIN_FAILURES.popitem(last=False)
            failures = deque()
            _PIN_FAILURES[source] = failures
        else:
            _PIN_FAILURES.move_to_end(source)
        failures.append(now)
        return _pin_retry_after_locked(failures, now)


def _clear_pin_failures(source: str) -> None:
    with _PIN_FAILURE_LOCK:
        _PIN_FAILURES.pop(source, None)


def _pin_rate_limited_form(params: dict[str, str], source: str, retry_after: int) -> HTMLResponse:
    audit("oauth_pin_rate_limited", client_id=params.get("client_id"), source_ip=source)
    return _authorize_form(
        params,
        error="Too many failed PIN attempts. Try again later.",
        status_code=429,
        headers={"Retry-After": str(retry_after)},
    )


def _make_redirect(redirect_uri: str, query: dict[str, str]) -> RedirectResponse:
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(f"{redirect_uri}{sep}{urlencode(query)}", status_code=302)


async def oauth_authorize_get(request: Request) -> Response:
    params = {k: v for k, v in request.query_params.items()}
    error = _validate_authorize_params(params)
    if not error and params.get("resource") and _canonical_resource(params["resource"], request) is None:
        return _authorize_form(params, error="Invalid resource", status_code=400)
    if error:
        return _authorize_form(params, error=error)
    return _authorize_form(params)


async def oauth_authorize_post(request: Request) -> Response:
    form = await request.form()
    params = {k: str(v) for k, v in form.items() if k != "pin"}
    error = _validate_authorize_params(params)
    if not error and params.get("resource") and _canonical_resource(params["resource"], request) is None:
        return _authorize_form(params, error="Invalid resource", status_code=400)
    if error:
        return _authorize_form(params, error=error)

    settings = get_settings()
    expected_pin = settings.oauth_admin_pin
    submitted_pin = str(form.get("pin") or "")
    if expected_pin:
        source = _pin_source(request)
        retry_after = _pin_retry_after(source)
        if retry_after:
            return _pin_rate_limited_form(params, source, retry_after)
        if not hmac.compare_digest(submitted_pin, expected_pin):
            audit("oauth_pin_failed", client_id=params.get("client_id"), source_ip=source)
            retry_after = _record_pin_failure(source)
            if retry_after:
                return _pin_rate_limited_form(params, source, retry_after)
            return _authorize_form(params, error="Invalid admin PIN")
        _clear_pin_failures(source)

    client = _approve_client(params["client_id"])
    if client is None:
        client = _persist_legacy_client(params["client_id"], params["redirect_uri"])
        if client is None:
            return _authorize_form(params, error="OAuth client registry is full")

    code = secrets.token_urlsafe(32)
    # Management scope is restricted to the WebUI's callback. Direct localhost
    # access may use a different origin from the advertised public OAuth URL.
    from .auth import _is_direct_localhost_request

    ui_path = get_settings().ui_path
    ui_callbacks = {f"{public_base_url(request)}{ui_path}/callback",
                    f"{public_base_url(request)}/auth/login"}
    if _is_direct_localhost_request(request):
        ui_callbacks.add(f"{request.url.scheme}://{request.url.netloc}{ui_path}/callback")
        ui_callbacks.add(f"{request.url.scheme}://{request.url.netloc}/auth/login")
    ui_admin = (
        params.get("redirect_uri") in ui_callbacks
        and "admin:config" in params.get("scope", "").split()
    )
    auth_code = AuthCode(
        code=code,
        client_id=params["client_id"],
        redirect_uri=params["redirect_uri"],
        scope=_scope_value() + (" admin:config" if ui_admin else ""),
        resource=resource_url(request),
        code_challenge=params.get("code_challenge"),
        code_challenge_method=params.get("code_challenge_method"),
    )
    _prune_oauth_state()
    with _CODE_STORE_LOCK, state_lock(OAUTH_CODE_STORE_FILE_NAME):
        _load_codes_locked()
        if len(_CODES) >= MAX_OAUTH_CODES:
            return _authorize_form(
                params, error="Too many pending authorization requests; try again later"
            )
        _CODES[code] = auth_code
        _save_codes_locked()
    audit("oauth_code_issued", client_id=auth_code.client_id, resource=auth_code.resource)
    query = {"code": code, "iss": issuer_url(request)}
    if params.get("state"):
        query["state"] = params["state"]
    return _make_redirect(params["redirect_uri"], query)


def _verify_pkce(code_obj: AuthCode, verifier: str | None) -> bool:
    if not code_obj.code_challenge:
        return True
    if not verifier:
        return False
    if code_obj.code_challenge_method == "S256":
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        return hmac.compare_digest(challenge, code_obj.code_challenge)
    return hmac.compare_digest(verifier, code_obj.code_challenge)


def issue_access_token(
    *,
    client_id: str,
    scope: str,
    resource: str,
    subject: str = "local-user",
    issuer: str | None = None,
    ttl_s: int | None = None,
) -> str:
    settings = get_settings()
    now = int(time.time())
    payload = {
        "iss": (issuer or issuer_url()).rstrip("/"),
        "sub": subject,
        "aud": resource,
        "iat": now,
        "client_id": client_id,
        "scope": scope,
    }
    ttl = settings.oauth_access_token_ttl_s if ttl_s is None else ttl_s
    if ttl > 0:
        payload["exp"] = now + ttl
    return jwt.encode(payload, settings.oauth_jwt_secret, algorithm="HS256")


def _refresh_signature(value: str) -> str:
    return hmac.new(
        get_settings().oauth_jwt_secret.encode(), ("lsm-refresh-v1:" + value).encode(),
        hashlib.sha256,
    ).hexdigest()


def _refresh_family(token: str) -> str | None:
    if len(token) > 256:
        return None
    parts = token.split(".")
    if (
        len(parts) != 3
        or not re.fullmatch(r"[A-Za-z0-9_-]{24}", parts[0])
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", parts[1])
        or not re.fullmatch(r"[0-9a-f]{64}", parts[2])
    ):
        return None
    if not hmac.compare_digest(_refresh_signature(".".join(parts[:2])), parts[2]):
        return None
    return parts[0]


def _refresh_grant_is_current(row: Any, now: int) -> bool:
    """Ignore a corrupt grant instead of failing every refresh on the store."""
    if not isinstance(row, dict):
        return False
    expires_at = row.get("expires_at")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return False
    if isinstance(expires_at, float) and not math.isfinite(expires_at):
        return False
    if expires_at <= now:
        return False
    if not all(isinstance(row.get(key), str) for key in ("client_id", "issuer", "resource", "scope")):
        return False
    digest = row.get("digest")
    return isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None


def _valid_refresh_history(row: dict[str, Any]) -> list[dict[str, Any]]:
    history = row.get("superseded")
    if not isinstance(history, list):
        return []
    return [
        item for item in history
        if isinstance(item, dict)
        and isinstance(item.get("digest"), str)
        and re.fullmatch(r"[0-9a-f]{64}", item["digest"]) is not None
        and type(item.get("at")) is int
    ]


def _read_refresh_grants() -> dict[str, Any]:
    raw = get_state_store().read_bytes(REFRESH_STORE)
    if raw is None:
        return {}
    grants = json.loads(raw)
    if not isinstance(grants, dict):
        raise ValueError("Invalid OAuth refresh store")
    now = int(time.time())
    return {key: row for key, row in grants.items() if _refresh_grant_is_current(row, now)}


def _save_refresh_grants(grants: dict[str, Any]) -> None:
    get_state_store().write_bytes(
        REFRESH_STORE, json.dumps(grants, separators=(",", ":")).encode()
    )


def _refresh_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _remember_superseded_refresh(row: dict[str, Any], digest: str, now: int, grace: int) -> None:
    """Keep the digests this grant rotated away from, inside the grace window."""

    if grace <= 0 or not digest:
        return
    history = [
        item
        for item in _valid_refresh_history(row)
        if 0 <= now - item["at"] <= grace
    ]
    history.append({"digest": digest, "at": now})
    row["superseded"] = history[-REFRESH_REPLAY_HISTORY:]


def _matches_superseded_refresh(row: dict[str, Any], digest: str, now: int, grace: int) -> bool:
    if grace <= 0:
        return False
    return any(
        0 <= now - item["at"] <= grace
        and hmac.compare_digest(item["digest"], digest)
        for item in _valid_refresh_history(row)
    )


def _rotate_refresh(family: str, row: dict[str, Any], *, grace: int | None = None) -> str:
    now = int(time.time())
    previous = row.get("digest")
    if isinstance(previous, str):
        window = max(0, get_settings().oauth_refresh_replay_grace_s if grace is None else grace)
        _remember_superseded_refresh(row, previous, now, window)
    value = family + "." + secrets.token_urlsafe(32)
    token = value + "." + _refresh_signature(value)
    row["digest"] = _refresh_digest(token)
    row["expires_at"] = now + REFRESH_IDLE_TTL
    return token


def _token_response(
    request: Request, client_id: str, scope: str, resource: str,
    refresh_token: str | None = None,
) -> JSONResponse:
    ttl = get_settings().oauth_access_token_ttl_s
    if refresh_token is not None:
        ttl = ttl or DEFAULT_CONNECTOR_ACCESS_TTL
    body = {
        "access_token": issue_access_token(
            client_id=client_id, scope=scope, resource=resource,
            issuer=issuer_url(request), ttl_s=ttl,
        ),
        "token_type": "Bearer",
        "scope": scope,
    }
    if ttl:
        body["expires_in"] = ttl
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    audit("oauth_token_issued", client_id=client_id, resource=resource)
    return _json(body)


def _token_failed(
    grant_type: str,
    reason: str,
    error: str = "invalid_grant",
    *,
    description: str | None = None,
    status_code: int = 400,
    **fields: Any,
) -> JSONResponse:
    audit("oauth_token_failed", grant_type=grant_type, reason=reason, **fields)
    body = {"error": error}
    if description:
        body["error_description"] = description
    return _json(body, status_code=status_code)


def _refresh_grant(request: Request, form: Any) -> JSONResponse:
    token = str(form.get("refresh_token") or "")
    family = _refresh_family(token)
    client_id = str(form.get("client_id") or "")
    if family is None or not client_id:
        return _token_failed("refresh_token", "invalid_token", client_id=client_id)
    with _REFRESH_LOCK, state_lock(REFRESH_STORE):
        grants = _read_refresh_grants()
        row = grants.get(family)
        if not row or row["client_id"] != client_id or row["issuer"] != issuer_url(request):
            return _token_failed("refresh_token", "unknown_grant", client_id=client_id, family=family)
        grace = max(0, get_settings().oauth_refresh_replay_grace_s)
        presented = _refresh_digest(token)
        if not hmac.compare_digest(row["digest"], presented):
            # A correctly authenticated but superseded token is a replay.
            if grace <= 0 or not _matches_superseded_refresh(row, presented, int(time.time()), grace):
                if grace <= 0:
                    grants.pop(family)
                    _save_refresh_grants(grants)
                return _token_failed("refresh_token", "replay", client_id=client_id, family=family)
            audit("oauth_refresh_replay_grace", client_id=client_id, family=family)
        resource = _canonical_resource(row["resource"], request)
        requested = str(form.get("resource") or "")
        if resource is None or (requested and _canonical_resource(requested, request) != resource):
            return _token_failed("refresh_token", "invalid_target", "invalid_target", client_id=client_id, family=family)
        scope = row["scope"]
        if "scope" in form:
            requested_scopes = set(str(form.get("scope") or "").split())
            if not requested_scopes or not requested_scopes.issubset(scope.split()):
                return _token_failed("refresh_token", "invalid_scope", "invalid_scope", client_id=client_id, family=family)
            scope = " ".join(item for item in scope.split() if item in requested_scopes)
        row["scope"] = scope
        row["resource"] = resource
        replacement = _rotate_refresh(family, row, grace=grace)
        _save_refresh_grants(grants)
    return _token_response(request, client_id, scope, resource, replacement)


async def oauth_revoke(request: Request) -> JSONResponse:
    form = await request.form()
    family = _refresh_family(str(form.get("token") or ""))
    client_id = str(form.get("client_id") or "")
    if family is not None:
        with _REFRESH_LOCK, state_lock(REFRESH_STORE):
            grants = _read_refresh_grants()
            row = grants.get(family)
            if row and row["client_id"] == client_id and row["issuer"] == issuer_url(request):
                grants.pop(family)
                _save_refresh_grants(grants)
    return _json({})


async def oauth_token(request: Request) -> JSONResponse:
    form = await request.form()
    grant_type = str(form.get("grant_type") or "")
    if grant_type == "refresh_token":
        return _refresh_grant(request, form)
    if grant_type != "authorization_code":
        return _token_failed(grant_type or "missing", "unsupported_grant_type", "unsupported_grant_type")
    code = str(form.get("code") or "")
    client_id = str(form.get("client_id") or "")
    redirect_uri = str(form.get("redirect_uri") or "")
    verifier = str(form.get("code_verifier") or "") or None
    with _CODE_STORE_LOCK, state_lock(OAUTH_CODE_STORE_FILE_NAME):
        _load_codes_locked()
        code_obj = _CODES.get(code)
        if not code_obj or code_obj.used:
            return _token_failed("authorization_code", "unknown_code", description="Unknown or used code")
        if int(time.time()) - code_obj.created_at > get_settings().oauth_code_ttl_s:
            _CODES.pop(code, None)
            _save_codes_locked()
            return _token_failed("authorization_code", "expired_code", description="Expired code")
        if code_obj.client_id != client_id or code_obj.redirect_uri != redirect_uri:
            return _token_failed("authorization_code", "client_or_redirect_mismatch", description="Client or redirect mismatch")
        if not _verify_pkce(code_obj, verifier):
            return _token_failed("authorization_code", "pkce_failed", description="PKCE verification failed")
        resource = _canonical_resource(code_obj.resource, request)
        requested = str(form.get("resource") or "")
        if resource is None or (requested and _canonical_resource(requested, request) != resource):
            return _token_failed("authorization_code", "invalid_target", "invalid_target", client_id=client_id)
        refresh_token = None
        # The first-party WebUI uses its own session renewal and grant lifetime.
        if "admin:config" not in code_obj.scope.split():
            with _REFRESH_LOCK, state_lock(REFRESH_STORE):
                grants = _read_refresh_grants()
                if len(grants) >= MAX_REFRESH_GRANTS:
                    return _token_failed(
                        "authorization_code", "refresh_grant_capacity", "temporarily_unavailable", status_code=503
                    )
                family = secrets.token_urlsafe(18)
                row = {
                    "client_id": client_id, "scope": code_obj.scope,
                    "resource": resource, "issuer": issuer_url(request),
                }
                refresh_token = _rotate_refresh(family, row)
                grants[family] = row
                _save_refresh_grants(grants)
        code_obj.used = True
        _CODES.pop(code, None)
        _save_codes_locked()
    _prune_oauth_state()
    return _token_response(request, client_id, code_obj.scope, resource, refresh_token)


def validate_bearer_token(token: str, request: Request | None = None) -> dict[str, Any]:
    settings = get_settings()
    return jwt.decode(
        token,
        settings.oauth_jwt_secret,
        algorithms=["HS256"],
        audience=_resource_aliases(request),
        issuer=issuer_url(request),
        options={"require": ["iat", "aud", "iss"]},
    )
