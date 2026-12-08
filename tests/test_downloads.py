import os
import time

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from local_shell_mcp.downloads import (
    _content_disposition,
    create_share_link,
    download_routes,
    revoke_share_link,
)
from local_shell_mcp.settings import get_settings
from local_shell_mcp.tools import build_mcp

pytestmark = pytest.mark.usefixtures("legacy_file_state_backend")

def _reset(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL", "https://files.example.test")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_JWT_SECRET", "x" * 32)
    get_settings.cache_clear()

def test_create_share_link_serves_file(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")

    link = create_share_link("hello.txt", ttl_s=60, filename="result.txt", max_downloads=2)

    assert link["url"].startswith("https://files.example.test/download/")
    app = Starlette(routes=download_routes())
    response = TestClient(app).get(link["url"])

    assert response.status_code == 200
    assert response.text == "hello"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert "result.txt" in response.headers["content-disposition"]
    assert link["inline"] is False

def test_create_share_link_can_render_inline(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "preview.png").write_bytes(b"not-a-real-png")

    link = create_share_link("preview.png", ttl_s=60, filename="preview", inline=True)
    client = TestClient(Starlette(routes=download_routes()))

    get_response = client.get(link["url"])
    head_response = client.head(link["url"])

    assert link["inline"] is True
    assert link["media_type"] == "image/png"
    assert get_response.status_code == 200
    assert get_response.headers["content-type"] == "image/png"
    assert get_response.headers["content-disposition"].startswith("inline;")
    assert get_response.headers["content-security-policy"] == "sandbox"
    assert get_response.headers["x-content-type-options"] == "nosniff"
    assert head_response.status_code == 200
    assert head_response.headers["content-disposition"].startswith("inline;")
    assert head_response.headers["content-security-policy"] == "sandbox"

def test_inline_link_uses_display_filename_as_mime_fallback(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "preview").write_bytes(b"not-a-real-png")

    link = create_share_link("preview", ttl_s=60, filename="plot.png", inline=True)
    response = TestClient(Starlette(routes=download_routes())).get(link["url"])

    assert link["media_type"] == "image/png"
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"

def test_share_link_expires_and_can_be_revoked(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")

    link = create_share_link("hello.txt", ttl_s=1)
    token = link["token"]
    assert revoke_share_link(token)["revoked"] is True

    app = Starlette(routes=download_routes())
    assert TestClient(app).get(link["url"]).status_code == 404

    link = create_share_link("hello.txt", ttl_s=1)
    time.sleep(1.05)
    assert TestClient(app).get(link["url"]).status_code == 410

def test_final_download_removes_snapshot(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")
    link = create_share_link("hello.txt", ttl_s=60, max_downloads=1)
    client = TestClient(Starlette(routes=download_routes()))
    snapshot_dir = tmp_path / ".state" / "downloads"

    assert list(snapshot_dir.glob("*.bin"))
    assert client.get(link["url"]).text == "hello"
    assert not list(snapshot_dir.glob("*.bin"))
    assert client.get(link["url"]).status_code == 410

def test_share_link_download_limit(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")
    link = create_share_link("hello.txt", ttl_s=60, max_downloads=1)
    client = TestClient(Starlette(routes=download_routes()))

    assert client.get(link["url"]).status_code == 200
    assert client.get(link["url"]).status_code == 410

@pytest.mark.asyncio
async def test_file_link_tools_are_registered(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    tools = {tool.name: tool for tool in await build_mcp().list_tools()}

    assert {"link_create", "link_list", "link_revoke"} <= tools.keys()
    assert tools["link_create"].inputSchema["properties"]["inline"]["default"] is False

def test_share_link_cannot_be_retargeted_outside_workspace(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    source = tmp_path / "hello.txt"
    source.write_text("hello", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("outside-secret", encoding="utf-8")
    link = create_share_link("hello.txt", ttl_s=60)

    source.unlink()
    try:
        source.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available in this environment")

    response = TestClient(Starlette(routes=download_routes())).get(link["url"])

    assert response.status_code == 200
    assert response.text == "hello"
    assert "outside-secret" not in response.text

def test_download_audit_does_not_store_bearer_token(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUDIT_LOG_PATH", str(audit_path))
    get_settings.cache_clear()
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")

    link = create_share_link("hello.txt", ttl_s=60)
    TestClient(Starlette(routes=download_routes())).get(link["url"])
    raw = audit_path.read_text(encoding="utf-8")

    assert link["token"] not in raw
    assert "token_id" in raw
    if os.name != "nt":
        assert audit_path.stat().st_mode & 0o777 == 0o600

def test_share_link_is_bound_to_original_file_identity(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    source = tmp_path / "hello.txt"
    source.write_text("original", encoding="utf-8")
    link = create_share_link("hello.txt", ttl_s=60)

    replacement = tmp_path / "replacement.txt"
    replacement.write_text("replacement-secret", encoding="utf-8")
    os.replace(replacement, source)

    response = TestClient(Starlette(routes=download_routes())).get(link["url"])

    assert response.status_code == 200
    assert response.text == "original"
    assert "replacement-secret" not in response.text

def test_share_link_serves_creation_snapshot_after_in_place_rewrite(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    source = tmp_path / "hello.txt"
    source.write_text("original", encoding="utf-8")
    link = create_share_link("hello.txt", ttl_s=60)

    source.write_text("new-secret", encoding="utf-8")
    response = TestClient(Starlette(routes=download_routes())).get(link["url"])

    assert response.status_code == 200
    assert response.text == "original"
    assert "new-secret" not in response.text

def test_content_disposition_strips_header_injection_characters():
    disposition = _content_disposition('evil\r\nSet-Cookie: a.bin\\quote"name')

    assert "\r" not in disposition
    assert "\n" not in disposition
    assert "\\" not in disposition.split("filename*=", 1)[0]
    assert 'filename="evilSet-Cookie: a.binquotename"' in disposition
    assert "filename*=UTF-8''evil%0D%0ASet-Cookie%3A%20a.bin%5Cquote%22name" in disposition


def test_download_filename_strips_header_control_characters(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")
    link = create_share_link("hello.txt", ttl_s=60, filename="safe\r\nInjected: value.txt")

    response = TestClient(Starlette(routes=download_routes())).get(link["url"])
    disposition = response.headers["content-disposition"]

    assert response.status_code == 200
    assert "\r" not in disposition
    assert "\n" not in disposition
    assert "Injected: value.txt" in disposition

def test_corrupt_download_store_removes_unreachable_snapshots(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")
    create_share_link("hello.txt", ttl_s=60)
    snapshot_dir = tmp_path / ".state" / "downloads"
    store_path = tmp_path / ".state" / "downloads.json"
    assert list(snapshot_dir.glob("*.bin"))
    store_path.write_text("{broken", encoding="utf-8")

    from local_shell_mcp.downloads import list_share_links

    assert list_share_links()["links"] == []
    assert not list(snapshot_dir.glob("*.bin"))

def test_missing_download_store_prunes_orphan_snapshots(tmp_path, monkeypatch):
    _reset(tmp_path, monkeypatch)
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")
    create_share_link("hello.txt", ttl_s=60)
    snapshot_dir = tmp_path / ".state" / "downloads"
    store_path = tmp_path / ".state" / "downloads.json"
    assert list(snapshot_dir.glob("*.bin"))
    store_path.unlink()

    from local_shell_mcp.downloads import list_share_links

    assert list_share_links()["links"] == []
    assert not list(snapshot_dir.glob("*.bin"))
    assert store_path.is_file()
