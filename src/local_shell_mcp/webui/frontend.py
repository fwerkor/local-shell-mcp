"""Serve the compiled first-party React workspace from LSM's Python server.

JavaScript tooling is build-only. In onefile releases, the compressed frontend
is lazily unpacked into the Controller's private `.local-shell-mcp/` directory;
no WebUI runtime requires a Node process or writes beside the executable.
"""

from __future__ import annotations

import hashlib
import math
import mimetypes
import os
import re
import shutil
import tarfile
import tempfile
import threading
from functools import lru_cache
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Match, Route

_STATIC_PREFIXES = ("monaco/", "assets/", "fonts/", "images/", "locales/", "favicon", "robots.txt", "manifest", "sw.js", "sw-heal.js", "registerSW.js", "workbox-")
_SPA_PREFIXES = ("c", "login", "register", "search", "agents", "settings", "control", "projects", "skills", "chat", "d", "presets", "prompts", "schedules", "memories")
_ACTION_OAUTH_SPA_PATHS = frozenset({"/oauth/success", "/oauth/error"})
_CACHE_LOCK = threading.Lock()
_MAX_FILE_BYTES = 60 * 1024 * 1024
_MAX_ASSET_BYTES = 256 * 1024 * 1024
_PRECOMPRESSED = (("br", ".br"), ("gzip", ".gz"))
_HASHED_ASSET = re.compile(r"^assets/[^/.]+\.[\w-]{8}\.(?:js|css)$")
_IMMUTABLE_CACHE = "public, max-age=31536000, immutable"


def _encoding_qualities(header: str) -> dict[str, float]:
    """Parse the subset of Accept-Encoding emitted by mainstream browsers."""
    qualities: dict[str, float] = {}
    for item in header.split(","):
        parts = [part.strip() for part in item.split(";")]
        if not parts[0]:
            continue
        quality = 1.0
        for parameter in parts[1:]:
            name, separator, value = parameter.partition("=")
            if name.strip().lower() != "q" or not separator:
                continue
            try:
                quality = float(value)
            except ValueError:
                quality = 0.0
            if not math.isfinite(quality) or not 0 <= quality <= 1:
                quality = 0.0
        qualities[parts[0].lower()] = quality
    return qualities


def _precompressed_variant(
    path: Path, accept_encoding: str, *, varying: bool, allow_identity: bool = True,
) -> tuple[Path, str]:
    """Select the best available coding without compressing per request."""
    if not varying:
        return path, "identity"
    qualities = _encoding_qualities(accept_encoding)
    wildcard = qualities.get("*")
    explicit_identity = "identity" in qualities
    identity = qualities.get("identity", wildcard if wildcard is not None else 1.0)
    candidates = [(identity, -len(_PRECOMPRESSED), path, "identity")] if identity > 0 else []
    identity_only = explicit_identity and len(qualities) == 1
    for priority, (encoding, suffix) in enumerate(_PRECOMPRESSED):
        if identity_only:
            quality = 0.0
        else:
            quality = qualities.get(encoding, wildcard if wildcard is not None else 0.0)
        candidate = path.with_name(path.name + suffix)
        if quality > 0 and candidate.parent == path.parent and not candidate.is_symlink() and candidate.is_file():
            candidates.append((quality, -priority, candidate, encoding))
    if not candidates:
        raise LookupError("No acceptable static asset representation")
    _, _, candidate, encoding = max(candidates)
    return candidate, encoding


@lru_cache(maxsize=16)
def _extract_frontend(archive: Path, state_dir: Path) -> Path:
    """Verify and atomically extract a versioned archive into private state."""
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()[:20]
    root = state_dir / "runtime" / "webui"
    target = root / digest
    marker = target / "index.html"
    if marker.is_file():
        return target
    root.mkdir(parents=True, exist_ok=True)
    with _CACHE_LOCK:
        if marker.is_file():
            return target
        staging = Path(tempfile.mkdtemp(prefix=".webui-", dir=root))
        try:
            total = 0
            with tarfile.open(archive, "r:gz") as contents:
                for item in contents:
                    parts = PurePosixPath(item.name).parts
                    # Tar paths are POSIX paths even on Windows. pathlib.Path
                    # follows the host platform and misses /absolute entries
                    # on Windows, allowing unexpected extraction locations.
                    if (not item.isfile() or not parts or "\\" in item.name or
                        PurePosixPath(item.name).is_absolute() or
                        (parts[0].endswith(":") or (len(parts[0]) > 1 and parts[0][1] == ":")) or
                        any(part in {"..", "."} or part.startswith(".") for part in parts)):
                        raise ValueError("Unsafe WebUI asset in release payload")
                    total += item.size
                    if item.size > _MAX_FILE_BYTES or total > _MAX_ASSET_BYTES:
                        raise ValueError("Oversized WebUI release payload")
                    destination = staging.joinpath(*parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    source = contents.extractfile(item)
                    if source is None:
                        raise ValueError("Missing WebUI asset in release payload")
                    with source, destination.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    if os.name != "nt":
                        destination.chmod(0o600)
            if not (staging / "index.html").is_file():
                raise ValueError("WebUI release payload lacks index.html")
            if target.exists():
                shutil.rmtree(target)
            staging.rename(target)
            return target
        finally:
            if staging.exists():
                shutil.rmtree(staging)


def bundled_frontend() -> Path | None:
    root = Path(__file__).resolve().parent
    # The installed archive belongs to the current package version. Untracked
    # assets left by older installations must not shadow it after a pip upgrade.
    package_archive = root / "frontend.tar.gz"
    if package_archive.is_file():
        from ..settings import get_settings

        return _extract_frontend(package_archive, get_settings().state_dir)
    candidates = [root / "assets", root.parents[2] / "ui" / "workspace" / "client" / "dist"]
    for candidate in candidates:
        if (candidate / "index.html").is_file():
            return candidate
    source_archive = root.parents[2] / "ui" / "workspace" / "frontend.tar.gz"
    if source_archive.is_file():
        from ..settings import get_settings

        return _extract_frontend(source_archive, get_settings().state_dir)
    return None


def is_spa_path(path: str) -> bool:
    first = path.strip("/").split("/", 1)[0]
    return not first or first in _SPA_PREFIXES or path in _ACTION_OAUTH_SPA_PATHS


def is_public_frontend(path: str, method: str) -> bool:
    if method not in {"GET", "HEAD"}:
        return False
    relative = path.lstrip("/")
    return path == "/auth/login" or is_spa_path(path) or relative.startswith(_STATIC_PREFIXES)


async def frontend(request: Request) -> Response:
    if is_spa_path(request.url.path):
        from ..settings import get_settings
        from .auth import COOKIE, _store

        if (request.url.path not in _ACTION_OAUTH_SPA_PATHS and get_settings().auth_mode != "none"
                and not _store().session(request.cookies.get(COOKIE, ""))):
            from .auth import login_redirect_url

            destination = request.url.path
            if request.url.query:
                destination += "?" + request.url.query
            if request.url.path == "/login" or request.url.path.startswith("/login/"):
                destination = request.query_params.get("redirect_to")
            return RedirectResponse(login_redirect_url(destination), status_code=303)
        if request.url.path in {"/", "/c", "/c/"}:
            target = "/c/new"
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(target, status_code=307)
    try:
        root = bundled_frontend()
    except (OSError, ValueError, tarfile.TarError):
        return JSONResponse({"error": "Unable to unpack WebUI assets"}, status_code=503)
    if root is None:
        return JSONResponse({"error": "WebUI assets have not been built"}, status_code=503)
    relative = unquote(request.path_params.get("path", ""))
    if "\x00" in relative or any(part in {".", ".."} or part.startswith(".") for part in relative.split("/")):
        return Response(status_code=404)
    try:
        path = (root / relative).resolve(strict=False)
        path.relative_to(root.resolve())
    except (OSError, ValueError):
        return Response(status_code=404)
    if not path.is_file() or path.suffix in {".map", ".gz", ".br"}:
        if not is_spa_path("/" + relative):
            return Response(status_code=404)
        path = root / "index.html"
    if path.name == "index.html":
        cache = "no-store"
    elif relative.startswith("monaco/") or relative in {"manifest.webmanifest", "sw.js", "sw-heal.js", "registerSW.js"}:
        cache = "no-cache"
    elif _HASHED_ASSET.fullmatch(relative):
        cache = _IMMUTABLE_CACHE
    else:
        cache = "public, max-age=3600"
    media_type = "application/manifest+json" if path.suffix == ".webmanifest" else mimetypes.guess_type(path)[0]
    varying = path.name != "index.html"
    headers = {"Cache-Control": cache}
    if varying:
        headers["Vary"] = "Accept-Encoding"
    try:
        accept_encoding = request.headers.get("accept-encoding", "")
        qualities = _encoding_qualities(accept_encoding)
        served, encoding = _precompressed_variant(
            path, accept_encoding, varying=varying,
            # Ranges use the selected representation's byte offsets; identity
            # remains the fallback whenever the client accepts it.
            allow_identity="range" not in request.headers or qualities.get("identity", 0.0) > 0,
        )
    except LookupError:
        return Response(status_code=406, headers=headers)
    if encoding != "identity":
        headers["Content-Encoding"] = encoding
    return FileResponse(served, headers=headers, media_type=media_type, stat_result=served.stat())


class FrontendRoute(Route):
    """Leave MCP and unknown server paths to the underlying application."""

    def matches(self, scope):
        path = scope.get("path", "")
        if scope["type"] != "http" or (path != "/" and not is_public_frontend(path, scope.get("method", ""))):
            return Match.NONE, {}
        return super().matches(scope)


def frontend_routes() -> list[Route]:
    return [FrontendRoute("/{path:path}", frontend, methods=["GET", "HEAD"])]
