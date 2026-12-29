"""Python serves the original React UI without a resident Node.js process."""

import asyncio
import mimetypes
from pathlib import Path

import httpx
import pytest
import starlette.responses
from starlette.applications import Starlette

from local_shell_mcp.webui import frontend


@pytest.fixture(autouse=True)
def _unauthenticated_controller(tmp_path, monkeypatch):
    from local_shell_mcp.settings import get_settings

    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_react_assets_and_routes(tmp_path, monkeypatch):
    bundle = tmp_path / "assets"
    bundle.mkdir()
    (bundle / "index.html").write_text("<html><title>LSM WebUI</title></html>", encoding="utf-8")
    (bundle / "assets").mkdir()
    (bundle / "assets" / "app.js").write_text("console.log('app')")
    (bundle / "assets" / "secret.map").write_text("private")
    monkeypatch.setattr(frontend, "bundled_frontend", lambda: bundle)
    app = Starlette(routes=frontend.frontend_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for uri in ("/", "/c", "/c/"):
            for method in ("GET", "HEAD"):
                response = await client.request(method, uri)
                assert response.status_code == 307
                assert response.headers["location"] == "/c/new"
        response = await client.get("/c?prompt=hello%20world")
        assert response.headers["location"] == "/c/new?prompt=hello%20world"
        assert (await client.get("/c/new")).status_code == 200
        assert "LSM WebUI" in (await client.get("/control/files")).text
        for uri in ("/skills", "/skills/new", "/skills/deployment:code-humanizer",
                    "/skills/deployment%3Acode-humanizer?file=references%2Fexample.md",
                    "/skills/example-id/edit"):
            response = await client.get(uri)
            assert response.status_code == 200 and "LSM WebUI" in response.text
            assert response.headers["Cache-Control"] == "no-store"
        assert "console.log" in (await client.get("/assets/app.js")).text
        assert (await client.get("/assets/secret.map")).status_code == 404
        assert (await client.get("/api/not-found")).status_code == 404
        assert (await client.get("/.env")).status_code == 404
        assert (await client.get("/foo")).status_code == 404


async def _raw_response(routes, method: str, uri: str, headers: dict[str, str]):
    app = Starlette(routes=routes)
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": uri, "raw_path": uri.encode(),
        "query_string": b"", "root_path": "", "client": ("test", 123), "server": ("test", 80),
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
    }
    messages = []

    disconnected = asyncio.Event()
    requested = False

    async def receive():
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            disconnected.set()

    await app(scope, receive, send)
    status = messages[0]["status"]
    response_headers = {key.decode(): value.decode() for key, value in messages[0]["headers"]}
    return status, response_headers, b"".join(message.get("body", b"") for message in messages[1:])


@pytest.mark.asyncio
async def test_static_assets_use_precompressed_variants(tmp_path, monkeypatch):
    import gzip

    bundle = tmp_path / "bundle"
    assets = bundle / "assets"
    assets.mkdir(parents=True)
    original = (b"console.log('static asset');\n" * 200)
    (assets / "app.01234567.js").write_bytes(original)
    (assets / "app.01234567.js.gz").write_bytes(gzip.compress(original, mtime=0))
    (assets / "app.01234567.js.br").write_bytes(b"brotli fixture")
    guess_type = mimetypes.guess_type

    def platform_without_sidecar_mime_types(path):
        if str(path).endswith((".br", ".gz")):
            return "application/octet-stream", None
        return guess_type(path)

    monkeypatch.setattr(mimetypes, "guess_type", platform_without_sidecar_mime_types)
    monkeypatch.setattr(starlette.responses, "guess_type", platform_without_sidecar_mime_types)
    monkeypatch.setattr(frontend, "bundled_frontend", lambda: bundle)
    app = Starlette(routes=frontend.frontend_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/assets/app.01234567.js", headers={"Accept-Encoding": "identity"},
        )
        assert response.content == original
        assert "content-encoding" not in response.headers
        assert response.headers["vary"] == "Accept-Encoding"

        response = await client.get(
            "/assets/app.01234567.js", headers={"Accept-Encoding": "gzip, deflate"},
        )
        assert response.headers["content-encoding"] == "gzip"
        assert response.content == original
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert response.headers["content-type"].split(";", 1)[0] in {
            "text/javascript", "application/javascript",
        }
        assert response.headers["content-length"] == str((assets / "app.01234567.js.gz").stat().st_size)
        etag = response.headers["etag"]
        response = await client.get(
            "/assets/app.01234567.js", headers={"Accept-Encoding": "gzip", "If-None-Match": etag},
        )
        assert response.status_code == 200
        assert response.content == original

        for method in ("GET", "HEAD"):
            response = await client.request(
                method, "/assets/app.01234567.js", headers={"Accept-Encoding": "gzip;q=0.5, br;q=1"},
            )
            assert response.status_code == 200
            assert response.headers["content-encoding"] == "br"
            assert response.headers["content-length"] == str(len(b"brotli fixture"))
            assert response.headers["content-type"].split(";", 1)[0] in {
            "text/javascript", "application/javascript",
        }
        response = await client.get(
            "/assets/app.01234567.js", headers={"Accept-Encoding": "identity;q=1, br;q=0.5, gzip;q=0.1"},
        )
        assert response.content == original
        assert "content-encoding" not in response.headers
        response = await client.get(
            "/assets/app.01234567.js", headers={"Accept-Encoding": "br;q=0, gzip;q=0, identity;q=0"},
        )
        assert response.status_code == 406
        assert response.headers["vary"] == "Accept-Encoding"
        response = await client.get(
            "/assets/app.01234567.js", headers={"Accept-Encoding": "br;q=0, gzip;q=0"},
        )
        assert response.content == original
        assert "content-encoding" not in response.headers
        response = await client.get(
            "/assets/app.01234567.js", headers={"Accept-Encoding": "identity;q=0, *;q=0"},
        )
        assert response.status_code == 406
        assert (await client.get("/assets/app.01234567.js.gz")).status_code == 404

        gzip_bytes = (assets / "app.01234567.js.gz").read_bytes()
        for method in ("GET", "HEAD"):
            for encoding, length, payload in (
                ("identity", len(original), original),
                ("gzip", len(gzip_bytes), gzip_bytes),
            ):
                status, headers, body = await _raw_response(
                    frontend.frontend_routes(), method, "/assets/app.01234567.js",
                    {"Accept-Encoding": encoding, "Range": "bytes=1-4"},
                )
                response = httpx.Response(status, headers=headers)
                response._content = body
                assert response.status_code == 206
                assert response.headers.get("content-encoding", "identity") == encoding
                assert response.headers["content-range"] == f"bytes 1-4/{length}"
                assert response.headers["content-length"] == "4"
                assert response.headers["vary"] == "Accept-Encoding"
                if method == "GET":
                    assert response.content == payload[1:5]

        status, headers, body = await _raw_response(
            frontend.frontend_routes(), "GET", "/assets/app.01234567.js",
            {"Accept-Encoding": "identity;q=0, br", "Range": "bytes=1-4"},
        )
        response = httpx.Response(status, headers=headers)
        response._content = body
        assert response.status_code == 206
        assert response.headers["content-encoding"] == "br"
        assert response.headers["content-range"] == f"bytes 1-4/{len(b'brotli fixture')}"
        assert response.headers["vary"] == "Accept-Encoding"
        assert response.content == b"brotli fixture"[1:5]


@pytest.mark.asyncio
async def test_only_content_hashed_assets_are_immutable(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    assets = bundle / "assets"
    assets.mkdir(parents=True)
    (bundle / "index.html").write_text("<title>LSM</title>")
    for name in ("app.01234567.js", "app.abcdefgh.css", "app.js", "icon-192x192.png"):
        (assets / name).write_bytes(b"asset")
    monkeypatch.setattr(frontend, "bundled_frontend", lambda: bundle)
    app = Starlette(routes=frontend.frontend_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for name in ("app.01234567.js", "app.abcdefgh.css"):
            response = await client.get(
                "/assets/" + name, headers={"Accept-Encoding": "identity"},
            )
            assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
        for name in ("app.js", "icon-192x192.png"):
            response = await client.get("/assets/" + name)
            assert response.headers["cache-control"] == "public, max-age=3600"
        assert (await client.get("/c/new")).headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_precompressed_sibling_must_not_be_a_symlink(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    assets = bundle / "assets"
    assets.mkdir(parents=True)
    original = b"public identity"
    (assets / "app.js").write_bytes(original)
    outside = tmp_path / "outside"
    outside.write_bytes(b"private symlink target")
    try:
        (assets / "app.js.br").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available in this environment")
    monkeypatch.setattr(frontend, "bundled_frontend", lambda: bundle)
    app = Starlette(routes=frontend.frontend_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/assets/app.js", headers={"Accept-Encoding": "br"})
        assert response.status_code == 200
        assert response.content == original
        assert "content-encoding" not in response.headers
        assert response.headers["vary"] == "Accept-Encoding"


def test_encoding_quality_parser_handles_wildcards_and_invalid_values():
    qualities = frontend._encoding_qualities("gzip;q=0.8, br;q=0, *;q=0.2, bad;q=broken")
    assert qualities == {"gzip": 0.8, "br": 0.0, "*": 0.2, "bad": 0.0}
    assert frontend._encoding_qualities("gzip;q=2, identity;q=-1") == {"gzip": 0.0, "identity": 0.0}
    assert frontend._encoding_qualities("gzip;q=NaN") == {"gzip": 0.0}


def test_skill_pages_are_registered_in_react_router():
    import re

    router = Path(__file__).parents[1] / "ui/workspace/client/src/routes/index.tsx"
    source = router.read_text(encoding="utf-8")
    assert "import('~/components/Skills/layouts/SkillsView')" in source
    for route in ("skills", "skills/new", "skills/:skillId", "skills/:skillId/edit"):
        assert re.search(r"path: '" + re.escape(route) + r"',\s*lazy: loadSkillsView", source), route


def test_only_safe_get_paths_are_public():
    assert frontend.is_public_frontend("/c/new", "GET")
    assert frontend.is_public_frontend("/assets/app.js", "HEAD")
    assert not frontend.is_public_frontend("/c/new", "POST")
    assert not frontend.is_public_frontend("/api/ui/settings", "GET")
    assert not frontend.is_public_frontend("/mcp", "GET")


@pytest.mark.asyncio
async def test_packaged_editor_assets_are_public_and_revalidate(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    editor = bundle / "monaco" / "vs"
    editor.mkdir(parents=True)
    (editor / "loader.js").write_text("self.hosted = true", encoding="utf-8")
    (editor / "loader.js.map").write_text("private", encoding="utf-8")
    monkeypatch.setattr(frontend, "bundled_frontend", lambda: bundle)
    app = Starlette(routes=frontend.frontend_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/monaco/vs/loader.js")
        assert response.status_code == 200 and response.text == "self.hosted = true"
        assert response.headers["cache-control"] == "no-cache"
        assert frontend.is_public_frontend("/monaco/vs/loader.js", "GET")
        assert not frontend.is_public_frontend("/monaco/vs/loader.js", "POST")
        assert (await client.get("/monaco/vs/loader.js.map")).status_code == 404
        assert (await client.get("/monaco/vs/.env")).status_code == 404
        assert (await client.get("/monaco/vs/missing.js")).status_code == 404


@pytest.mark.asyncio
async def test_oauth_result_pages_render_publicly_without_login(tmp_path, monkeypatch):
    from local_shell_mcp.settings import get_settings

    bundle = tmp_path / "oauth-ui"
    bundle.mkdir()
    (bundle / "index.html").write_text("<title>Action OAuth</title>", encoding="utf-8")
    monkeypatch.setattr(frontend, "bundled_frontend", lambda: bundle)
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "oauth")
    get_settings.cache_clear()
    try:
        app = Starlette(routes=frontend.frontend_routes())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="https://chat.example.org", follow_redirects=False) as client:
            for uri in ("/oauth/success?serverName=Example", "/oauth/error?error=invalid_state"):
                response = await client.get(uri)
                assert response.status_code == 200 and "Action OAuth" in response.text
                assert response.headers["Cache-Control"] == "no-store"
            assert (await client.get("/oauth/authorize")).status_code == 404
            assert (await client.get("/oauth/success/private")).status_code == 404
            assert (await client.get("/c/new")).status_code == 303
            assert (await client.get("/skills/deployment:code-humanizer")).status_code == 303
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_pwa_assets_are_public_without_login(tmp_path, monkeypatch):
    from local_shell_mcp.settings import get_settings

    bundle = tmp_path / "bundle"
    assets = bundle / "assets"
    assets.mkdir(parents=True)
    (bundle / "index.html").write_text("<title>LSM</title>")
    (bundle / "manifest.webmanifest").write_text('{"name": "local-shell-mcp"}')
    for script in ("sw.js", "sw-heal.js", "registerSW.js"):
        (bundle / script).write_text("// service worker")
    source = Path(__file__).parents[1] / "ui/workspace/client/public/assets"
    for icon in ("icon-192x192.png", "icon-512x512.png", "maskable-icon.png"):
        (assets / icon).write_bytes((source / icon).read_bytes())
    monkeypatch.setattr(frontend, "bundled_frontend", lambda: bundle)
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "oauth")
    get_settings.cache_clear()
    app = Starlette(routes=frontend.frontend_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://chat.example.org") as client:
        assert (await client.get("/")).status_code == 303
        for method in ("GET", "HEAD"):
            response = await client.request(method, "/manifest.webmanifest")
            assert response.status_code == 200
            assert response.headers["content-type"] == "application/manifest+json"
            assert response.headers["cache-control"] == "no-cache"
        for script in ("sw.js", "sw-heal.js", "registerSW.js"):
            response = await client.get("/" + script)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-cache"
        for icon in ("icon-192x192.png", "icon-512x512.png", "maskable-icon.png"):
            response = await client.get("/assets/" + icon)
            assert response.status_code == 200
            assert response.headers["content-type"] == "image/png"
            assert response.content == (source / icon).read_bytes()
        assert (await client.get("/assets/missing-pwa-icon.png")).status_code == 404
        assert (await client.post("/manifest.webmanifest")).status_code == 404


def test_pwa_icon_dimensions():
    from PIL import Image

    assets = Path(__file__).parents[1] / "ui/workspace/client/public/assets"
    for name, size in (
        ("favicon-16x16.png", 16),
        ("favicon-32x32.png", 32),
        ("apple-touch-icon-180x180.png", 180),
        ("icon-192x192.png", 192),
        ("icon-512x512.png", 512),
        ("maskable-icon.png", 512),
    ):
        with Image.open(assets / name) as image:
            assert image.format == "PNG"
            assert image.size == (size, size)
            if name == "maskable-icon.png":
                assert image.convert("RGBA").getchannel("A").getextrema() == (255, 255)


def test_localized_webui_uses_lsm_brand():
    import json

    locales = Path(__file__).resolve().parents[1] / "ui/workspace/client/src/locales"
    for path in locales.glob("*/translation.json"):
        translations = json.loads(path.read_text(encoding="utf-8"))
        assert all("librechat" not in value.casefold() for value in translations.values()
                   if isinstance(value, str)), path
