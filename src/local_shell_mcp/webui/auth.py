"""Single-login WebUI sessions backed by the Controller's SQLite database.

LSM OAuth owns identity and scopes; the React client receives a short-lived
OAuth bearer minted from the same issuer, never a second identity database.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from ..settings import get_settings

# Session reads are common to every authenticated WebUI request. Reuse only
# this read-only connection per worker thread; writes keep their independent
# transactional connections and every read still observes current SQLite data.
_SESSION_READ_CONNECTIONS = threading.local()


def _session_read_connection(path: Path):
    # Keep WebUI importable in the explicit no-sqlite recovery mode.
    import sqlite3

    connection = getattr(_SESSION_READ_CONNECTIONS, "connection", None)
    if connection is None or _SESSION_READ_CONNECTIONS.path != path:
        if connection is not None:
            connection.close()
        uri = "file:" + quote(path.as_posix(), safe="/:") + "?" + urlencode({"mode": "ro"})
        connection = sqlite3.connect(uri, uri=True, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA query_only=ON")
        _SESSION_READ_CONNECTIONS.path = path
        _SESSION_READ_CONNECTIONS.connection = connection
    return connection


COOKIE = "lsm_workspace"
TICKET_TTL = 60
SESSION_TTL = 30 * 24 * 60 * 60  # 30 days for WebUI login sessions
_LOGIN_PATH_RE = re.compile(r"(?:^|/)login(?:/|$)")


def safe_workspace_redirect(value: object) -> str | None:
    """Return a same-origin workspace path, or None when the value is unsafe."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return None
    path = value.split("?", 1)[0].split("#", 1)[0]
    if _LOGIN_PATH_RE.search(path) or path in {"/auth/login", "/auth/login/"}:
        return None
    return value


def login_redirect_url(destination: object) -> str:
    safe = safe_workspace_redirect(destination)
    if safe is None:
        return "/auth/login"
    return "/auth/login?redirect_to=" + quote(safe, safe="")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    from urllib.parse import urlsplit

    parsed = urlsplit(origin)
    settings = get_settings()
    configured_origin = getattr(settings, "public_base_url", None)
    if configured_origin:
        expected = urlsplit(configured_origin)
        allowed = (parsed.scheme == expected.scheme and parsed.netloc == expected.netloc)
        if not allowed:
            # A directly connected local browser may use loopback while the
            # Controller advertises a public URL. Forwarded proxy connections
            # must never inherit this local-origin exception.
            from ..auth import _is_direct_localhost_request

            allowed = (_is_direct_localhost_request(request)
                       and parsed.scheme == request.url.scheme
                       and parsed.netloc == request.headers.get("host"))
    else:
        allowed = parsed.scheme == request.url.scheme and parsed.netloc == request.headers.get("host")
    if not allowed:
        raise HTTPException(403, detail="Cross-origin authentication operation blocked")


@dataclass(frozen=True)
class WebSession:
    owner: str
    scopes: str
    grant_until: int


class WebAuthStore:
    def __init__(self, directory: Path):
        from ..sqlite_store import shared_database

        self.database = shared_database(directory.resolve())

    def issue_ticket(self, owner: str, scopes: str, grant_until: int, *, renewable: bool = False) -> str:
        now = int(time.time())
        if not owner or grant_until <= now:
            raise ValueError("An active authenticated identity is required")
        secret = secrets.token_urlsafe(32)
        with self.database.connect() as db:
            db.execute("DELETE FROM web_login_tickets WHERE expires_at<=?", (now,))
            db.execute("INSERT INTO web_login_tickets(hash,owner,scopes,grant_until,expires_at,renewable) VALUES(?,?,?,?,?,?)",
                       (_hash(secret), owner, scopes, grant_until, now + TICKET_TTL, int(renewable)))
        return secret

    def redeem(self, ticket: str) -> tuple[str, WebSession]:
        if len(ticket) > 256 or len(ticket) < 32:
            raise ValueError("Invalid login ticket")
        now = int(time.time())
        with self.database.connect() as db:
            db.execute("DELETE FROM web_sessions WHERE expires_at<=?", (now,))
            row = db.execute("DELETE FROM web_login_tickets WHERE hash=? RETURNING owner,scopes,grant_until,expires_at,renewable",
                             (_hash(ticket),)).fetchone()
            if not row or row["expires_at"] < now or row["grant_until"] < now:
                raise ValueError("Invalid or expired login ticket")
            raw = secrets.token_urlsafe(48)
            expiry = min(row["grant_until"], now + SESSION_TTL)
            db.execute("INSERT INTO web_sessions(hash,owner,scopes,grant_until,expires_at,renewable) VALUES(?,?,?,?,?,?)",
                       (_hash(raw), row["owner"], row["scopes"], row["grant_until"], expiry, row["renewable"]))
            return raw, WebSession(row["owner"], row["scopes"], row["grant_until"])

    def session(self, cookie: str) -> WebSession | None:
        if not cookie or len(cookie) > 256:
            return None
        now = int(time.time())
        db = _session_read_connection(self.database.path)
        row = db.execute("SELECT owner,scopes,grant_until,expires_at FROM web_sessions WHERE hash=?",
                         (_hash(cookie),)).fetchone()
        if not row or row["expires_at"] <= now or row["grant_until"] <= now:
            return None
        return WebSession(row["owner"], row["scopes"], row["grant_until"])

    def renew(self, cookie: str) -> WebSession | None:
        """Slide an authenticated browser session on actual frontend activity.

        A revoked or expired cookie is never resurrected. The cookie itself is
        the revocable, HttpOnly browser credential; external OAuth tokens keep
        their own independent, shorter expiry.
        """
        if not cookie or len(cookie) > 256:
            return None
        now = int(time.time())
        until = now + SESSION_TTL
        with self.database.connect() as db:
            row = db.execute(
                "UPDATE web_sessions SET expires_at=?,grant_until=? "
                "WHERE hash=? AND expires_at>? AND grant_until>? AND renewable=1 "
                "RETURNING owner,scopes,grant_until",
                (until, until, _hash(cookie), now, now),
            ).fetchone()
            if row is None:
                # Legacy and explicitly bounded OAuth grants stay valid, but
                # no independent connection or 30-day promotion is necessary.
                row = db.execute(
                    "SELECT owner,scopes,grant_until FROM web_sessions "
                    "WHERE hash=? AND expires_at>? AND grant_until>?",
                    (_hash(cookie), now, now),
                ).fetchone()
            return (WebSession(row["owner"], row["scopes"], row["grant_until"])
                    if row is not None else None)

    def revoke(self, cookie: str) -> None:
        with self.database.connect() as db:
            db.execute("DELETE FROM web_sessions WHERE hash=?", (_hash(cookie),))


def _store() -> WebAuthStore:
    return WebAuthStore(get_settings().state_dir)


def _owner(request: Request) -> tuple[str, str, int]:
    from ..auth import principal_scopes

    principal = getattr(request.state, "principal", None)
    if principal and principal.subject:
        from ..oauth import ALL_OAUTH_SCOPES

        scopes = " ".join(sorted(principal_scopes(principal)))
        if principal.claims.get("auth") in {"none", "local-cli", "localhost-bypass"}:
            scopes = " ".join(sorted(ALL_OAUTH_SCOPES))
        expiry = principal.claims.get("exp")
        return principal.subject, scopes, min(int(expiry), int(time.time()) + SESSION_TTL) if isinstance(expiry, int) else int(time.time()) + SESSION_TTL
    if get_settings().auth_mode == "none":
        from ..oauth import ALL_OAUTH_SCOPES

        return "local", " ".join(sorted(ALL_OAUTH_SCOPES)), int(time.time()) + SESSION_TTL
    raise HTTPException(401, detail="LSM login is required")


def public_owner_id(owner: str) -> str:
    """Stable public identity shared by user API and author projections."""
    return hashlib.sha256(owner.encode('utf-8')).hexdigest()[:24]


def _frontend_user(session: WebSession) -> dict:
    from ..sqlite_store import shared_database
    from .storage import WorkspaceRepository

    repo = WorkspaceRepository(shared_database(get_settings().state_dir))
    memories = repo.setting(session.owner, 'user.memories', True) is not False
    display_name = repo.setting(session.owner, 'user.display_name', '')
    if not isinstance(display_name, str):
        display_name = ''
    owner_id = public_owner_id(session.owner)
    return {
        "id": owner_id, "_id": owner_id, "username": "workspace", "name": display_name,
        "email": "workspace@local-shell-mcp.invalid",
        "role": "ADMIN" if (get_settings().auth_mode == "none" and session.owner == "local")
        or "admin:config" in session.scopes.split() else "USER",
        "provider": "local-shell-mcp",
        "emailVerified": True, "avatar": "", "personalization": {"memories": memories},
    }


# This is an OAuth client bootstrap, not another identity or login service.
# The existing Controller authorize endpoint owns PIN verification and grants.
_LOGIN_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>local-shell-mcp</title>
<style>html{color-scheme:light dark}body{font:16px system-ui;max-width:32rem;margin:20vh auto;padding:1.5rem}a{color:inherit}</style>
</head><body><p role="status" id="status">Opening authentication…</p>
<a href="/auth/login" id="retry" hidden>Try again</a><script type="module">
const key = 'lsm.workspace.oauth';
const status = document.getElementById('status');
const b64 = bytes => btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const random = () => b64(crypto.getRandomValues(new Uint8Array(48)));
async function checked(response) {
  const data = await response.json();
  if (!response.ok) throw new Error(data.error_description || data.error || data.detail || `Authentication failed (${response.status})`);
  return data;
}
const redirectKey = 'lsm.workspace.redirect';
const safeRedirect = value => {
  if (!value || !value.startsWith('/') || value.startsWith('//') || value.includes('\\')) return '';
  const path = value.split('?')[0].split('#')[0];
  return /(?:^|\/)login(?:\/|$)/.test(path) || path === '/auth/login' ? '' : value;
};
try {
  const url = new URL(location.href);
  const callback = `${location.origin}/auth/login`;
  const incoming = safeRedirect(url.searchParams.get('redirect_to'));
  if (incoming) sessionStorage.setItem(redirectKey, incoming);
  const retry = document.getElementById('retry');
  const stored = safeRedirect(sessionStorage.getItem(redirectKey) || '');
  if (stored) retry.href = '/auth/login?redirect_to=' + encodeURIComponent(stored);
  if (url.searchParams.has('error')) throw new Error('Authorization was declined. Start authentication again.');
  if (url.searchParams.has('code')) {
    const pending = JSON.parse(sessionStorage.getItem(key) || 'null');
    if (!pending || url.searchParams.get('state') !== pending.state) throw new Error('OAuth state verification failed. Start authentication again.');
    sessionStorage.removeItem(key);
    history.replaceState(null, '', '/auth/login');
    const token = await checked(await fetch('/oauth/token', {
      method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: new URLSearchParams({grant_type:'authorization_code', code:url.searchParams.get('code'),
        client_id:pending.client_id, redirect_uri:callback, code_verifier:pending.verifier})
    }));
    if (!token.access_token) throw new Error('The Controller did not return an OAuth token.');
    const ticket = await checked(await fetch('/api/ui/webui-ticket', {
      method:'POST', headers:{Authorization:`Bearer ${token.access_token}`}
    }));
    const form = document.createElement('form');
    form.method = 'POST'; form.action = '/api/auth/lsm';
    const input = document.createElement('input');
    input.type = 'hidden'; input.name = 'ticket'; input.value = ticket.ticket;
    form.append(input);
    const destination = safeRedirect(sessionStorage.getItem(redirectKey) || '');
    if (destination) {
      const redirect = document.createElement('input');
      redirect.type = 'hidden'; redirect.name = 'redirect_to'; redirect.value = destination;
      form.append(redirect);
      sessionStorage.removeItem(redirectKey);
    }
    document.body.append(form); form.submit();
  } else {
    const metadata = await checked(await fetch('/.well-known/oauth-protected-resource'));
    if (typeof metadata.resource !== 'string' || !metadata.resource) throw new Error('The Controller did not advertise an OAuth resource.');
    const client = await checked(await fetch('/oauth/register', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({client_name:'WebUI', redirect_uris:[callback]})
    }));
    const verifier = random(), state = random();
    const challenge = b64(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))));
    sessionStorage.setItem(key, JSON.stringify({client_id:client.client_id, verifier, state}));
    const authorize = new URL('/oauth/authorize', location.origin);
    authorize.search = new URLSearchParams({response_type:'code', client_id:client.client_id,
      redirect_uri:callback, scope:'shell:read shell:write shell:execute browser:use file:share remote:use admin:config',
      resource:metadata.resource, code_challenge:challenge, code_challenge_method:'S256', state});
    location.replace(authorize);
  }
} catch (error) {
  status.textContent = error instanceof Error ? error.message : String(error);
  document.getElementById('retry').hidden = false;
}
</script></body></html>'''


async def login_page(request: Request) -> Response:
    if get_settings().auth_mode == "none" or _store().session(request.cookies.get(COOKIE, "")):
        target = safe_workspace_redirect(request.query_params.get("redirect_to")) or "/c/new"
        return RedirectResponse(target, status_code=303)
    return HTMLResponse(_LOGIN_HTML, headers={"Cache-Control": "no-store", "Referrer-Policy": "same-origin"})


async def login_ticket(request: Request) -> Response:
    # This exchange represents the OAuth grant just approved in the browser.
    # The Controller's optional local bypass must not replace an explicitly
    # supplied bearer identity or its scopes with the ambient localhost user.
    settings = get_settings()
    if settings.auth_mode == "oauth" and request.headers.get("authorization"):
        from ..auth import _verify_oauth

        request.state.principal = _verify_oauth(request)
    owner, scopes, expiry = _owner(request)
    principal = getattr(request.state, "principal", None)
    client_id = getattr(principal, "claims", {}).get("client_id")
    if client_id == "lsm-webui":
        # A copied first-party bearer must not mint another 30-day session
        # after logout or loss of its owning HttpOnly browser cookie.
        existing = _store().session(request.cookies.get(COOKIE, ""))
        if (existing is None or existing.owner != owner
                or not set(scopes.split()).issubset(set(existing.scopes.split()))):
            raise HTTPException(401, detail="WebUI login expired or was revoked")
    # A fresh OAuth proof opens a *separate, revocable* browser login. Its
    # delegated idle lifetime is independent from the short-lived OAuth bearer
    # used to exchange the ticket; scopes are never expanded.
    # Only an approved first-party OAuth client whose sole callback is the
    # controller's login page can exchange its proof for a sliding session.
    # An arbitrary API client must retain the original bearer grant deadline.
    renewable = False
    if settings.auth_mode == "oauth" and request.headers.get("authorization") and client_id and client_id != "lsm-webui":
        from ..oauth import _get_client

        client = _get_client(client_id)
        origin = (settings.public_base_url or str(request.base_url)).rstrip("/")
        renewable = bool(client and client.approved and client.client_name == "WebUI"
                         and client.redirect_uris == [origin + "/auth/login"])
    if renewable:
        expiry = int(time.time()) + SESSION_TTL
    token = _store().issue_ticket(owner, scopes, expiry, renewable=renewable)
    origin = get_settings().public_base_url or str(request.base_url).rstrip("/")
    return JSONResponse({"ticket": token, "url": origin})


async def authenticate(request: Request) -> Response:
    _same_origin(request)
    form = await request.form()
    raw = form.get("ticket")
    if not isinstance(raw, str):
        raise HTTPException(400, detail="Login ticket is required")
    try:
        cookie, session = _store().redeem(raw)
    except ValueError as exc:
        raise HTTPException(401, detail=str(exc)) from exc
    target = safe_workspace_redirect(form.get("redirect_to")) or "/c/new"
    response = RedirectResponse(url=target, status_code=303)
    # Do not retain a browser cookie beyond an explicitly shorter OAuth grant.
    cookie_ttl = min(SESSION_TTL, max(0, session.grant_until - int(time.time())))
    response.set_cookie(COOKIE, cookie, max_age=cookie_ttl, path="/", httponly=True,
                        secure=request.url.scheme == "https", samesite="lax")
    return response


async def refresh(request: Request) -> Response:
    _same_origin(request)
    cookie = request.cookies.get(COOKIE, "")
    session = _store().renew(cookie)
    if session is None and get_settings().auth_mode == "none":
        # The Controller itself is explicitly unauthenticated. Make the
        # first-party React frontend usable directly without an extra login
        # page, cookie, or redundant LibreChat identity database.
        from ..oauth import ALL_OAUTH_SCOPES

        session = WebSession("local", " ".join(sorted(ALL_OAUTH_SCOPES)),
                             int(time.time()) + SESSION_TTL)
    if session is None:
        raise HTTPException(401, detail="WebUI login expired")
    # JWT is already an LSM OAuth dependency but is not needed merely to serve
    # the React shell or existing Controller endpoints.
    import jwt

    from ..oauth import issue_access_token, issuer_url, resource_url

    token = issue_access_token(client_id="lsm-webui", scope=session.scopes,
                               resource=resource_url(request), subject=session.owner,
                               issuer=issuer_url(request))
    claims = jwt.decode(token, options={"verify_signature": False})
    # The bearer cannot extend the identity grant recorded at initial LSM login.
    if claims.get("exp") is None or int(claims["exp"]) > session.grant_until:
        claims["exp"] = session.grant_until
        token = jwt.encode(claims, get_settings().oauth_jwt_secret, algorithm="HS256")
    response = JSONResponse({"token": token, "user": _frontend_user(session)})
    if cookie and get_settings().auth_mode != "none":
        remaining = min(SESSION_TTL, max(0, session.grant_until - int(time.time())))
        response.set_cookie(COOKIE, cookie, max_age=remaining, path="/", httponly=True,
                            secure=request.url.scheme == "https", samesite="lax")
    return response


async def logout(request: Request) -> Response:
    _same_origin(request)
    cookie = request.cookies.get(COOKIE, "")
    if cookie:
        _store().revoke(cookie)
    response = JSONResponse({"status": "ok"})
    response.delete_cookie(COOKIE, path="/")
    return response


async def current_user(request: Request) -> Response:
    owner, scopes, grant = _owner(request)
    if request.method == "PATCH":
        import unicodedata

        from .routes import _body

        _same_origin(request)
        body = await _body(request)
        name = body.get("name")
        if not isinstance(name, str):
            raise HTTPException(400, detail="Display name must be a string")
        name = name.strip()
        if len(name) > 80 or any(unicodedata.category(char).startswith("C") for char in name):
            raise HTTPException(400, detail="Display name must be at most 80 characters without control characters")
        from ..sqlite_store import shared_database
        from .storage import WorkspaceRepository

        WorkspaceRepository(shared_database(get_settings().state_dir)).save_setting(
            owner, "user.display_name", name,
        )
    return JSONResponse(_frontend_user(WebSession(owner, scopes, grant)))


def auth_routes() -> list[Route]:
    return [
        Route("/auth/login", login_page, methods=["GET"]),
        Route("/api/ui/webui-ticket", login_ticket, methods=["POST"]),
        Route("/api/auth/lsm", authenticate, methods=["POST"]),
        Route("/api/auth/refresh", refresh, methods=["POST"]),
        Route("/api/auth/logout", logout, methods=["POST"]),
        Route("/api/user", current_user, methods=["GET", "PATCH"]),
    ]
