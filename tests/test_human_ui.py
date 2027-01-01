from __future__ import annotations

import base64
import importlib.util
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.websockets import WebSocket

import local_shell_mcp.audit as audit_module
from local_shell_mcp.audit import audit, query_audit, suppress_audit
from local_shell_mcp.auth import Principal
from local_shell_mcp.http_app import build_http_app
from local_shell_mcp.human_ui import (
    UI_FULL_SCOPES,
    UI_MAX_COLUMNS,
    UI_MAX_ROWS,
    _authorize_websocket,
    _bounded_int,
    _idle_timeout_remaining,
    _logical_session_subject,
    _normalize_file_entries,
    _parent_path,
    _path_name,
    _split_tui_command,
    _UnixPtyProcess,
    _validate_tui_api_base,
    _WindowsPtyProcess,
    api_files,
    ui_asset,
)
from local_shell_mcp.oauth import issue_access_token, public_base_url
from local_shell_mcp.remote import execute_worker_tool
from local_shell_mcp.session_runtime import get_session_runtime_manager
from local_shell_mcp.settings import get_settings
from local_shell_mcp.ui_security import UI_LOCAL_TOKEN_HEADER, issue_ui_local_token

pytestmark = pytest.mark.usefixtures("legacy_file_state_backend")

def _configure(tmp_path, monkeypatch, *, auth_mode: str = "none") -> None:
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", auth_mode)
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "false")
    get_settings.cache_clear()


def test_trusted_local_ui_maps_logical_session_subject_for_listing_and_creation(
    tmp_path, monkeypatch
):
    _configure(tmp_path, monkeypatch, auth_mode="none")
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/ui/logical-sessions",
            "headers": [],
            "query_string": b"",
        }
    )
    request.state.principal = Principal(
        email=None,
        subject="native-controller",
        claims={"auth": "native-tui"},
    )

    assert _logical_session_subject(request) is None
    assert _logical_session_subject(request, create=True) == "anonymous"

    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    assert _logical_session_subject(request, create=True) == "local-user"

    fallback_settings = type("FallbackSettings", (), {"auth_mode": "custom"})()
    monkeypatch.setattr("local_shell_mcp.human_ui.get_settings", lambda: fallback_settings)
    assert _logical_session_subject(request, create=True) == "local-mcp-client"

def test_ui_gui_dependency_bootstrap_requires_execute_scope(monkeypatch):
    import local_shell_mcp.human_ui as human_ui

    read_only = Principal(
        email=None,
        subject="reader",
        claims={"auth": "oauth", "scope": "shell:read remote:use"},
    )
    execute = Principal(
        email=None,
        subject="operator",
        claims={"auth": "oauth", "scope": "shell:read shell:execute remote:use"},
    )
    request = object()

    monkeypatch.setattr(human_ui, "_request_principal", lambda _request: read_only)
    assert human_ui._ui_principal_allows(request, "shell:execute") is False

    monkeypatch.setattr(human_ui, "_request_principal", lambda _request: execute)
    assert human_ui._ui_principal_allows(request, "shell:execute") is True

def test_webui_logical_sessions_api_ignores_unknown_status_in_counts(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)

    class Manager:
        def list_sessions(self, *, subject):
            assert subject == "anonymous"
            return [{"session_id": "s_archived", "status": "archived", "recent_activity": []}]

    monkeypatch.setattr(
        "local_shell_mcp.human_ui.get_session_runtime_manager", lambda: Manager()
    )
    response = TestClient(build_http_app()).get("/api/ui/logical-sessions")

    assert response.status_code == 200
    assert response.json()["data"]["counts"] == {
        "active": 0,
        "completed": 0,
        "cancelled": 0,
        "stale": 0,
        "total": 1,
    }

def test_webui_logical_sessions_api_is_principal_scoped(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    manager = get_session_runtime_manager()
    own = manager.manage(
        "anonymous", action="start", label="WebUI task", objective="Inspect durable work"
    )
    manager.manage(
        "anonymous",
        action="report",
        session_id=own["session_id"],
        summary="Checkpoint saved",
        findings=["Session is visible"],
        next="Open details",
        blockers=[],
    )
    private = manager.manage("other-user", action="start", label="Private task")
    client = TestClient(build_http_app())

    listing = client.get("/api/ui/logical-sessions")

    assert listing.status_code == 200
    payload = listing.json()["data"]
    assert payload["counts"] == {"active": 1, "completed": 0, "cancelled": 0, "stale": 0, "total": 1}
    assert [item["session_id"] for item in payload["sessions"]] == [own["session_id"]]
    assert payload["sessions"][0]["recent_activity"] == []

    detail = client.get(
        "/api/ui/logical-sessions/detail", params={"session_id": own["session_id"]}
    )
    assert detail.status_code == 200
    detail_payload = detail.json()["data"]
    assert detail_payload["progress"]["summary"] == "Checkpoint saved"
    assert detail_payload["progress"]["findings"] == ["Session is visible"]
    assert detail_payload["recent_activity"][-1]["type"] == "session.reported"

    hidden = client.get(
        "/api/ui/logical-sessions/detail", params={"session_id": private["session_id"]}
    )
    assert hidden.status_code == 404

def test_webui_logical_session_lifecycle_accepts_preentered_prompt(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(build_http_app())

    created = client.post(
        "/api/ui/logical-sessions/start",
        json={"label": "Prepared task", "prompt": "Review the next PR and report risks."},
    )
    assert created.status_code == 200
    session = created.json()["data"]
    session_id = session["session_id"]
    assert session["objective"] == "Review the next PR and report risks."
    assert session["recent_activity"][-1]["actor"] == "human"

    cancelled = client.post(
        "/api/ui/logical-sessions/cancel", json={"session_id": session_id}
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["status"] == "cancelled"
    assert cancelled.json()["data"]["recent_activity"][-1]["actor"] == "human"

    deleted = client.post(
        "/api/ui/logical-sessions/delete", json={"session_id": session_id}
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"] == {"session_id": session_id, "deleted": True}

def test_webui_logical_session_finish_updates_bound_live_workspace(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(build_http_app())
    created = client.post(
        "/api/ui/logical-sessions/start",
        json={"objective": "Finish this prepared task."},
    )
    assert created.status_code == 200
    session_id = created.json()["data"]["session_id"]

    published: list[tuple[str, str, str, dict[str, str]]] = []

    class Channel:
        live_id = "live-session"

    class LiveManager:
        def active_for_logical_session(self, requested_session_id, *, subject):
            assert requested_session_id == session_id
            assert subject == "anonymous"
            return Channel()

        def publish_channel(self, live_id, event_type, *, actor, data):
            published.append((live_id, event_type, actor, data))

    monkeypatch.setattr(
        "local_shell_mcp.human_ui.get_live_channel_manager", lambda: LiveManager()
    )

    finished = client.post(
        "/api/ui/logical-sessions/finish", json={"session_id": session_id}
    )

    assert finished.status_code == 200
    assert finished.json()["data"]["status"] == "completed"
    assert published == [
        (
            "live-session",
            "session.updated",
            "human",
            {"session_id": session_id, "action": "finish"},
        )
    ]

def test_webui_logical_session_actions_validate_requests(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(build_http_app())

    unsupported = client.post("/api/ui/logical-sessions/resume", json={})
    assert unsupported.status_code == 400
    assert "Unsupported logical session action" in unsupported.text

    non_object = client.post("/api/ui/logical-sessions/start", json=[])
    assert non_object.status_code == 400
    assert "JSON object required" in non_object.text

    missing_id = client.post("/api/ui/logical-sessions/finish", json={})
    assert missing_id.status_code == 400
    assert "session_id is required" in missing_id.text

def test_webui_logical_session_api_reports_missing_context_and_runtime_errors(
    tmp_path, monkeypatch
):
    _configure(tmp_path, monkeypatch)
    client = TestClient(build_http_app())

    missing_detail = client.get("/api/ui/logical-sessions/detail")
    assert missing_detail.status_code == 404
    assert "session_id is required" in missing_detail.text

    monkeypatch.setattr(
        "local_shell_mcp.human_ui._logical_session_subject",
        lambda request, *, create=False: None if create else "anonymous",
    )
    denied_start = client.post("/api/ui/logical-sessions/start", json={})
    assert denied_start.status_code == 400
    assert "Unable to determine logical session principal" in denied_start.text

    class BrokenManager:
        def get(self, *args, **kwargs):  # noqa: ANN002, ANN003, ARG002
            raise RuntimeError("session store unavailable")

        def list_sessions(self, *, subject):  # noqa: ARG002
            raise RuntimeError("session list unavailable")

    monkeypatch.setattr(
        "local_shell_mcp.human_ui.get_session_runtime_manager", lambda: BrokenManager()
    )
    broken_detail = client.get(
        "/api/ui/logical-sessions/detail", params={"session_id": "s_missing"}
    )
    assert broken_detail.status_code == 400
    assert "session store unavailable" in broken_detail.text

    broken_list = client.get("/api/ui/logical-sessions")
    assert broken_list.status_code == 400
    assert "session list unavailable" in broken_list.text

def test_retired_browser_assets_are_not_packaged():
    assets = Path(__file__).parents[1] / "src/local_shell_mcp/ui_static"
    assert not (assets / "index.html").exists()
    assert not (assets / "web.js").exists()
    assert not (assets / "web.css").exists()
    # The MCP embedded client remains independent of the retired browser UI.
    assert (assets / "live-workspace.html").is_file()

def test_ui_assets_reject_symlinks_outside_asset_root(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-secret", encoding="utf-8")
    link = assets / "escape.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available in this environment")
    monkeypatch.setattr("local_shell_mcp.human_ui._assets_dir", lambda: assets)

    app = Starlette(routes=[Route("/assets/{path:path}", ui_asset)])
    response = TestClient(app).get("/assets/escape.txt")

    assert response.status_code == 404
    assert "outside-secret" not in response.text

@pytest.mark.asyncio
async def test_local_file_api_does_not_block_event_loop(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    event_loop_thread = threading.get_ident()

    def slow_list(*args, **kwargs):  # noqa: ANN002, ANN003
        assert threading.get_ident() != event_loop_thread
        return []

    monkeypatch.setattr("local_shell_mcp.human_ui.list_dir", slow_list)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/ui/files",
        "raw_path": b"/api/ui/files",
        "query_string": b"machine=local&path=.",
        "headers": [],
        "client": ("127.0.0.1", 4242),
        "server": ("127.0.0.1", 8765),
    }
    request = Request(scope)
    response = await api_files(request)
    assert response.status_code == 200

def test_human_file_api_has_three_pane_directory_payload(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    (tmp_path / "folder").mkdir()
    (tmp_path / "alpha.txt").write_text("alpha", encoding="utf-8")

    client = TestClient(build_http_app())
    response = client.get("/api/ui/files", params={"machine": "local", "path": "."})

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["machine"] == "local"
    assert payload["path"] == "."
    assert [entry["name"] for entry in payload["entries"]][:2] == [".state", "folder"]
    assert any(entry["name"] == "alpha.txt" and entry["type"] == "file" for entry in payload["entries"])

def test_human_file_api_renders_image_preview(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    (tmp_path / "pixel.png").write_bytes(png)

    client = TestClient(build_http_app())
    response = client.get(
        "/api/ui/files/preview",
        params={"machine": "local", "path": "pixel.png", "columns": 20, "rows": 8},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["kind"] == "image"
    assert payload["mime_type"] == "image/png"
    assert (payload["width"], payload["height"]) == (1, 1)
    assert (payload["cell_width"], payload["cell_height"]) == (2, 1)
    assert len(base64.b64decode(payload["rgba"])) == 4

def test_editor_content_reads_the_complete_bounded_file(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    content = "\n".join(f"line-{index}" for index in range(350))
    (tmp_path / "long.txt").write_bytes(content.encode("utf-8"))
    client = TestClient(build_http_app(), client=("127.0.0.1", 4242))

    response = client.get(
        "/api/ui/files/content",
        params={"machine": "local", "path": "long.txt"},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["truncated"] is False
    assert payload["content"] == content
    assert "line-349" in payload["content"]

@pytest.mark.parametrize(("suffix", "status"), [(b"\xff", 400), ("\ufffd".encode(), 200)])
def test_editor_distinguishes_invalid_bytes_from_literal_replacement_character(
    tmp_path, monkeypatch, suffix, status
):
    from local_shell_mcp.fs_ops import BINARY_CHECK_BYTES

    _configure(tmp_path, monkeypatch)
    path = tmp_path / "mixed.txt"
    original = b"a" * (BINARY_CHECK_BYTES + 16) + suffix
    path.write_bytes(original)
    client = TestClient(build_http_app())

    response = client.get("/api/ui/files/content", params={"path": path.name})

    assert response.status_code == status
    if status == 200:
        assert response.json()["data"]["content"].encode("utf-8") == original
    else:
        assert "UTF-8" in response.json()["message"]


def test_editor_rejects_stale_save_and_preserves_newer_file(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    path = tmp_path / "shared.txt"
    path.write_text("opened", encoding="utf-8")
    path.chmod(0o640)
    client = TestClient(build_http_app())

    loaded = client.get(
        "/api/ui/files/content",
        params={"machine": "local", "path": "shared.txt"},
    ).json()["data"]
    path.write_text("changed by MCP", encoding="utf-8")

    conflict = client.post(
        "/api/ui/files/write",
        json={
            "machine": "local",
            "path": "shared.txt",
            "content": "human edit",
            "overwrite": True,
            "expected_sha256": loaded["sha256"],
        },
    )

    assert conflict.status_code == 409
    assert "reload before saving" in conflict.json()["message"]
    assert path.read_text(encoding="utf-8") == "changed by MCP"

    current = client.get(
        "/api/ui/files/content",
        params={"machine": "local", "path": "shared.txt"},
    ).json()["data"]
    saved = client.post(
        "/api/ui/files/write",
        json={
            "machine": "local",
            "path": "shared.txt",
            "content": "merged edit",
            "overwrite": True,
            "expected_sha256": current["sha256"],
        },
    )
    assert saved.status_code == 200
    assert path.read_text(encoding="utf-8") == "merged edit"
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o640
    assert not list(tmp_path.glob(".shared.txt.*.tmp"))

def test_editor_refuses_files_larger_than_the_read_limit(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_FILE_READ_BYTES", "64")
    get_settings.cache_clear()
    original = "0123456789" * 20
    (tmp_path / "too-large.txt").write_text(original, encoding="utf-8")
    client = TestClient(build_http_app())

    response = client.get(
        "/api/ui/files/content",
        params={"machine": "local", "path": "too-large.txt"},
    )

    assert response.status_code == 400
    assert "editor read limit" in response.json()["message"]
    assert (tmp_path / "too-large.txt").read_text(encoding="utf-8") == original

def test_file_manager_rejects_workspace_escape_and_recursive_self_copy(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.txt").write_text("data", encoding="utf-8")
    client = TestClient(build_http_app())

    escaped = client.post(
        "/api/ui/files/mkdir",
        json={"machine": "local", "path": "../escaped"},
    )
    recursive = client.post(
        "/api/ui/files/copy",
        json={"machine": "local", "path": "source", "destination": "source/nested"},
    )

    assert escaped.status_code == 400
    assert "escapes workspace" in escaped.json()["message"]
    assert recursive.status_code == 400
    assert "inside the source directory" in recursive.json()["message"]
    assert not (tmp_path.parent / "escaped").exists()
    assert not (source / "nested").exists()

@pytest.mark.asyncio
async def test_remote_human_file_action_keeps_worker_workspace_policy(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="escapes workspace"):
        await execute_worker_tool(
            "human_file_action",
            {"_human": True, "action": "touch", "path": "../escaped.txt"},
        )

    result = await execute_worker_tool(
        "human_file_action",
        {"_human": True, "action": "touch", "path": "safe.txt"},
    )
    assert result["path"] == "safe.txt"
    assert (tmp_path / "safe.txt").is_file()

def test_ui_path_rejects_reserved_and_ambiguous_mounts(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    for value in ["/", "/api/ui", "/oauth/panel", "/ui/../mcp", "ui"]:
        monkeypatch.setenv("LOCAL_SHELL_MCP_UI_PATH", value)
        get_settings.cache_clear()
        with pytest.raises(ValueError):
            get_settings()

    monkeypatch.setenv("LOCAL_SHELL_MCP_UI_PATH", "/operator/console/")
    get_settings.cache_clear()
    assert get_settings().ui_path == "/operator/console"

def test_remotes_api_honors_disabled_server_configuration(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "false")
    get_settings.cache_clear()
    client = TestClient(build_http_app())

    listing = client.get("/api/ui/remotes")
    invite = client.post("/api/ui/remotes", json={"name": "disabled"})
    rename = client.post(
        "/api/ui/remotes/rename",
        json={"machine": "missing", "new_name": "other"},
    )
    reset = client.post("/api/ui/remotes/reset", json={"machine": "missing"})

    assert listing.status_code == 200
    assert listing.json()["data"]["enabled"] is False
    assert invite.status_code == 400
    assert rename.status_code == 400
    assert reset.status_code == 400
    assert "disabled" in invite.json()["message"]


def test_terminal_api_rejects_invalid_line_count(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(build_http_app())

    response = client.get(
        "/api/ui/terminals/read",
        params={"machine": "local", "session_id": "missing", "lines": "many"},
    )

    assert response.status_code == 400
    assert response.json()["message"] == "lines must be an integer"

def test_windows_tui_command_parser_preserves_backslashes_and_quotes():
    assert _split_tui_command(
        r'D:\a\local-shell-mcp\ui\dist\local-shell-mcp-tui.exe',
        windows=True,
    ) == [r'D:\a\local-shell-mcp\ui\dist\local-shell-mcp-tui.exe']
    assert _split_tui_command(
        r'"D:\Program Files\local-shell-mcp-tui.exe" --flag',
        windows=True,
    ) == [r'D:\Program Files\local-shell-mcp-tui.exe', "--flag"]

def test_pyinstaller_entry_quotes_embedded_tui_paths():
    entry_path = Path(__file__).resolve().parents[1] / "scripts" / "pyinstaller-entry.py"
    spec = importlib.util.spec_from_file_location("pyinstaller_entry", entry_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    posix_path = Path("/tmp/local shell mcp/local-shell-mcp-tui")
    windows_path = Path(r"C:\Users\Jane Doe\local-shell-mcp-tui.exe")
    assert _split_tui_command(module._format_tui_command(posix_path, windows=False), windows=False) == [
        str(posix_path)
    ]
    assert _split_tui_command(module._format_tui_command(windows_path, windows=True), windows=True) == [
        str(windows_path)
    ]

def test_terminal_dimensions_are_clamped_to_safe_limits():
    assert _bounded_int("2", default=120, minimum=20, maximum=500, label="cols") == 20
    assert _bounded_int("99999", default=120, minimum=20, maximum=500, label="cols") == 500
    assert (
        _bounded_int(
            "1200", default=120, minimum=20, maximum=UI_MAX_COLUMNS, label="cols"
        )
        == 1200
    )
    assert (
        _bounded_int("400", default=36, minimum=8, maximum=UI_MAX_ROWS, label="rows")
        == 400
    )
    with pytest.raises(ValueError, match="cols must be an integer"):
        _bounded_int("wide", default=120, minimum=20, maximum=500, label="cols")

def test_human_file_mutations_are_not_audited(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(build_http_app())

    response = client.post(
        "/api/ui/files/write",
        json={"machine": "local", "path": "manual.txt", "content": "human"},
    )

    assert response.status_code == 200
    assert (tmp_path / "manual.txt").read_text(encoding="utf-8") == "human"
    audit_path = tmp_path / "audit.jsonl"
    assert not audit_path.exists() or audit_path.read_text(encoding="utf-8") == ""

def test_suppress_audit_context_excludes_manual_activity(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)

    audit("mcp_tool_call_start", tool="list_files", machine="worker-a")
    with suppress_audit():
        audit("shell_send", session="manual")
    audit("mcp_tool_call_end", tool="list_files", ok=True, machine="worker-a")

    records = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [record["event"] for record in records] == [
        "mcp_tool_call_start",
        "mcp_tool_call_end",
    ]

def test_audit_storage_remains_valid_under_concurrent_trim_and_append(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_AUDIT_LOG_BYTES", "3000")
    get_settings.cache_clear()

    def write(index: int) -> None:
        audit("mcp_tool_call_end", tool="read_file", index=index, detail="x" * 80)

    with ThreadPoolExecutor(max_workers=12) as executor:
        list(executor.map(write, range(240)))

    path = tmp_path / "audit.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert records
    assert all(record["event"] == "mcp_tool_call_end" for record in records)
    assert path.stat().st_size < 5000
    assert not list(tmp_path.glob(".audit.jsonl.*.tmp"))

def test_audit_large_payloads_are_previewed_and_loaded_on_demand(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_AUDIT_TAIL_BYTES", "200000")
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_AUDIT_LOG_BYTES", "200000")
    get_settings.cache_clear()
    large_input = "input:" + "x" * 30_000
    large_output = "output:" + "y" * 40_000

    audit(
        "mcp_tool_call_start",
        call_id="large-call",
        tool="write_file",
        arguments={"keyword_args": {"content": large_input}},
    )
    audit(
        "mcp_tool_call_end",
        call_id="large-call",
        tool="write_file",
        ok=True,
        result={"stdout": large_output},
    )

    raw_records = [
        json.loads(line)
        for line in get_settings().audit_log_path.read_text(encoding="utf-8").splitlines()
    ]
    assert "$local_shell_mcp_audit_payload" in raw_records[0]["arguments"]
    assert "$local_shell_mcp_audit_payload" in raw_records[1]["result"]
    assert large_input not in get_settings().audit_log_path.read_text(encoding="utf-8")
    assert len(list((get_settings().audit_log_path.parent / "audit-payloads").glob("*.json.gz"))) == 2

    client = TestClient(build_http_app())
    listing = client.get("/api/ui/audit").json()["data"]["entries"][0]
    assert listing["id"] == "call:large-call"
    assert listing["tool"] == "write_file"
    assert listing["status"] == "success"
    assert listing["detail_revision"] == 2
    assert "input" not in listing
    assert "output" not in listing

    detail = client.get(
        "/api/ui/audit/detail", params={"id": listing["id"]}
    ).json()["data"]
    assert detail["input"]["content"] == large_input
    assert detail["output"]["stdout"] == large_output

def test_audit_trim_prunes_unreferenced_payload_files(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_AUDIT_LOG_BYTES", "3500")
    get_settings.cache_clear()

    audit("large_event", payload="z" * 30_000)
    payloads = list((get_settings().audit_log_path.parent / "audit-payloads").glob("*.json.gz"))
    assert len(payloads) == 1
    stale = time.time() - audit_module._AUDIT_PAYLOAD_PRUNE_GRACE_S - 1
    os.utime(payloads[0], (stale, stale))

    audit("small_event", value="kept" * 300)

    assert not payloads[0].exists()
    assert query_audit()["entries"][0]["event"] == "small_event"

def test_query_audit_pairs_calls_filters_compact_operations_and_hides_auth(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    path = tmp_path / "audit.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(record)
            for record in [
                {"ts": 5, "event": "auth_ok", "subject": "local-user"},
                {
                    "ts": 10,
                    "event": "mcp_tool_call_start",
                    "call_id": "files-call",
                    "tool": "read_file",
                    "machine": "worker-a",
                    "arguments": {"keyword_args": {"path": "a.txt"}},
                },
                {
                    "ts": 20,
                    "event": "mcp_tool_call_start",
                    "call_id": "shell-call",
                    "tool": "run_shell_tool",
                    "machine": "worker-b",
                    "arguments": {"keyword_args": {"command": "true"}},
                },
                {
                    "ts": 30,
                    "event": "mcp_tool_call_end",
                    "call_id": "shell-call",
                    "tool": "run_shell_tool",
                    "machine": "worker-b",
                    "ok": True,
                    "duration_ms": 12,
                    "result": {"ok": True, "message": "", "data": {"exit_code": 0}},
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = query_audit(node="worker-b", operation="shell", sort="asc")

    assert result["total_matched"] == 1
    entry = result["entries"][0]
    assert entry["id"] == "call:shell-call"
    assert entry["node"] == "worker-b"
    assert entry["operation"] == "shell"
    assert entry["paired"] is True
    assert entry["status"] == "success"
    assert entry["input"] == {"command": "true"}
    assert entry["output"]["data"]["exit_code"] == 0
    assert entry["duration_ms"] == 12
    assert all(item["event"] != "auth_ok" for item in query_audit()["entries"])


def test_audit_node_and_session_filters_are_exact(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    path = get_settings().audit_log_path
    path.write_text(
        "\n".join(
            [
                json.dumps({"ts": 1, "event": "shell_send", "machine": "worker-a", "session": "term"}),
                json.dumps({"ts": 2, "event": "shell_send", "machine": "worker-a2", "session": "term"}),
                json.dumps({"ts": 3, "event": "shell_send", "machine": "worker-a", "session": "term-extra"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = query_audit(node="worker-a", session="term")

    assert result["total_matched"] == 1
    assert result["entries"][0]["ts"] == 1

def test_webui_shell_is_public_but_api_remains_oauth_protected(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST", "false")
    get_settings.cache_clear()
    client = TestClient(build_http_app())

    page = client.get("/ui", follow_redirects=False)
    api = client.get("/api/ui/bootstrap")

    assert page.status_code == 307
    assert page.headers["location"] == "/c/new"
    assert api.status_code == 401

def test_scoped_ui_token_preserves_oauth_permissions(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST", "false")
    get_settings.cache_clear()
    token = issue_ui_local_token(email=None, subject="operator", scopes=("shell:read",))
    client = TestClient(build_http_app(), client=("127.0.0.1", 4242))

    response = client.get(
        "/api/ui/bootstrap",
        headers={UI_LOCAL_TOKEN_HEADER: token},
    )

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["machines"]["machines"][0]["name"] == "local"
    features = payload["features"]
    assert isinstance(features.pop("tui"), bool)
    assert features == {
        "remote": False, "wallpaper": "bing",
        "webui": False, "live_workspace": True,
    }

    forbidden = client.post(
        "/api/ui/remotes",
        headers={UI_LOCAL_TOKEN_HEADER: token},
        json={},
    )
    assert forbidden.status_code == 403
    assert "remote:use" in forbidden.json()["message"]

def test_native_tui_token_is_rejected_from_non_loopback_peer(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST", "false")
    get_settings.cache_clear()
    token = issue_ui_local_token(email=None, subject="operator", scopes=("shell:read",))
    client = TestClient(build_http_app(), client=("203.0.113.9", 4242))

    response = client.get(
        "/api/ui/bootstrap",
        headers={UI_LOCAL_TOKEN_HEADER: token},
    )

    assert response.status_code == 401

def test_human_ui_rejects_destructive_action_without_write_scope(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST", "false")
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_JWT_SECRET", "scope-test-secret-which-is-at-least-32-bytes")
    get_settings.cache_clear()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    token = issue_access_token(
        client_id="read-only",
        scope="shell:read",
        resource="http://testserver",
        issuer="http://testserver",
    )
    client = TestClient(build_http_app(), client=("203.0.113.9", 4242))

    response = client.post(
        "/api/ui/files/delete",
        headers={"Authorization": f"Bearer {token}"},
        json={"machine": "local", "path": "victim.txt"},
    )

    assert response.status_code == 403
    assert response.headers["www-authenticate"].startswith('Bearer error="insufficient_scope"')
    assert victim.read_text(encoding="utf-8") == "keep"

def test_native_tui_api_base_must_be_loopback():
    assert _validate_tui_api_base("http://127.0.0.1:8765/api/ui/") == (
        "http://127.0.0.1:8765/api/ui"
    )
    assert _validate_tui_api_base("https://localhost:8765/api/ui") == (
        "https://localhost:8765/api/ui"
    )
    assert _validate_tui_api_base("http://127.0.0.2:8765/api/ui") == (
        "http://127.0.0.2:8765/api/ui"
    )
    with pytest.raises(ValueError, match="loopback"):
        _validate_tui_api_base("https://control.example.com/api/ui")
    with pytest.raises(ValueError, match="loopback"):
        _validate_tui_api_base("http://127.0.0.1%2eevil.com:8765/api/ui")
    with pytest.raises(ValueError, match="loopback"):
        _validate_tui_api_base(r"http://evil.example\@localhost:8765/api/ui")

def _websocket_for_test(*, client_host: str = "127.0.0.1", protocols: list[str] | None = None) -> WebSocket:
    headers = [(b"host", b"control.example.com")]
    if protocols:
        headers.append((b"sec-websocket-protocol", ", ".join(protocols).encode()))
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "wss",
        "path": "/ui/ws",
        "raw_path": b"/ui/ws",
        "query_string": b"",
        "headers": headers,
        "client": (client_host, 4242),
        "server": ("control.example.com", 443),
        "subprotocols": protocols or [],
    }

    async def receive():
        return {"type": "websocket.disconnect"}

    async def send(message):  # noqa: ARG001
        return None

    return WebSocket(scope, receive, send)


def _bearer_protocol(token: str) -> str:
    encoded = base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")
    return f"bearer.{encoded}"

def test_websocket_requires_full_human_ui_scope_set(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_JWT_SECRET", "scope-test-secret-which-is-at-least-32-bytes")
    monkeypatch.setenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL", "https://control.example.com")
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN", "long-random-test-pin")
    get_settings.cache_clear()
    read_only = issue_access_token(
        client_id="read-only",
        scope="shell:read",
        resource="https://control.example.com",
        issuer="https://control.example.com",
    )
    full = issue_access_token(
        client_id="full-ui",
        scope=" ".join(UI_FULL_SCOPES),
        resource="https://control.example.com",
        issuer="https://control.example.com",
    )

    assert (
        _authorize_websocket(
            _websocket_for_test(
                client_host="203.0.113.9",
                protocols=["lsm-ui", _bearer_protocol(read_only)],
            )
        )
        is False
    )
    assert (
        _authorize_websocket(
            _websocket_for_test(
                client_host="203.0.113.9",
                protocols=["lsm-ui", _bearer_protocol(full)],
            )
        )
        is True
    )

def test_oauth_websocket_does_not_trust_loopback_reverse_proxy(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST", "true")
    get_settings.cache_clear()

    assert _authorize_websocket(_websocket_for_test(client_host="127.0.0.1")) is False

def test_none_auth_mode_allows_websocket_without_token(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="none")

    assert _authorize_websocket(_websocket_for_test(client_host="203.0.113.9")) is True

def test_websocket_origin_maps_to_http_oauth_resource(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    websocket = _websocket_for_test(client_host="203.0.113.9")

    assert public_base_url(websocket) == "https://control.example.com"

def test_http_localhost_bypass_is_not_inherited_by_reverse_proxy(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch, auth_mode="oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_MODE", "http")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST", "true")
    monkeypatch.setenv("LOCAL_SHELL_MCP_OAUTH_JWT_SECRET", "x" * 32)
    get_settings.cache_clear()
    client = TestClient(build_http_app(), client=("127.0.0.1", 4242))

    direct = client.get("/tools/skills_list", headers={"Host": "127.0.0.1:8765"})
    proxied = client.get(
        "/tools/skills_list",
        headers={
            "Host": "public.example.test",
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Proto": "https",
        },
    )

    assert direct.status_code == 200
    assert proxied.status_code == 401

def test_legacy_ui_token_path_is_ignored(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    token_path = tmp_path / ".state" / "ui" / "local-token"
    token_path.parent.mkdir(parents=True)
    legacy = "legacy-ui-token-abcdefghijklmnopqrstuvwxyz-0123456789"
    token_path.write_text(legacy, encoding="utf-8")

    token = issue_ui_local_token(email=None, subject="operator", scopes=("shell:read",))

    assert token != legacy
    assert token_path.read_text(encoding="utf-8") == legacy

def test_ui_token_creation_ignores_unusable_legacy_path(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    token_path = tmp_path / ".state" / "ui" / "local-token"
    token_path.mkdir(parents=True)

    token = issue_ui_local_token(email=None, subject="operator", scopes=("shell:read",))

    assert len(token) >= 32
    assert token_path.is_dir()

def test_terminal_idle_timeout_uses_latest_input_or_output_activity():
    assert _idle_timeout_remaining(100.0, 60.0, 130.0) == 30.0
    assert _idle_timeout_remaining(100.0, 60.0, 160.0) == 0.0
    assert _idle_timeout_remaining(150.0, 60.0, 160.0) == 50.0

@pytest.mark.asyncio
async def test_unix_pty_write_retries_short_writes(monkeypatch):
    process = _UnixPtyProcess.__new__(_UnixPtyProcess)
    process.master_fd = 123
    written = bytearray()

    attempts = 0
    waits = []

    def short_write(fd, data):
        nonlocal attempts
        assert fd == 123
        attempts += 1
        if attempts == 2:
            raise BlockingIOError
        count = min(2, len(data))
        written.extend(bytes(data[:count]))
        return count

    monkeypatch.setattr("local_shell_mcp.human_ui.os.write", short_write)
    monkeypatch.setattr(
        "local_shell_mcp.human_ui.select.select",
        lambda read, write, error, timeout: waits.append((read, write, error, timeout)),
    )
    await process.write(b"abcdef")
    assert bytes(written) == b"abcdef"
    assert waits == [([], [123], [], 0.1)]

@pytest.mark.asyncio
async def test_windows_pty_write_accepts_zero_from_async_pywinpty():
    process = _WindowsPtyProcess.__new__(_WindowsPtyProcess)
    calls = []

    class FakeProcess:
        def write(self, text):
            calls.append(text)
            return 0

    process.process = FakeProcess()
    await process.write(b"\x1bOR")

    assert calls == ["\x1bOR"]


def test_posix_listing_preserves_trailing_backslash_in_names():
    rows = _normalize_file_entries(
        [{"path": "docs/report\\", "type": "file"}, {"path": "docs/\\", "type": "dir"}],
        windows=False,
    )
    assert [row["name"] for row in rows] == ["\\", "report\\"]


def test_windows_worker_paths_use_windows_semantics():
    path = r"C:\Users\Alice\project\main.py"

    assert _path_name(path, windows=True) == "main.py"
    assert _parent_path(path, windows=True) == r"C:\Users\Alice\project"
    assert _parent_path("C:\\", windows=True) == "C:\\"
    assert _path_name("/home/alice/main.py", windows=False) == "main.py"
    assert _parent_path("/home/alice/main.py", windows=False) == "/home/alice"

    normalized = _normalize_file_entries(
        [
            {"path": r"C:\Users\Alice\.hidden", "type": "file"},
            {"path": r"C:\Users\Alice\folder", "type": "dir"},
        ],
        windows=True,
    )
    assert [entry["name"] for entry in normalized] == ["folder", ".hidden"]
    assert normalized[1]["hidden"] is True

def test_webui_remote_gui_windows_uses_bootstrap_safe_timeout(tmp_path, monkeypatch):
    import local_shell_mcp.human_ui as human_ui

    _configure(tmp_path, monkeypatch)
    calls = []

    async def dispatch(machine, local_call, remote_tool, remote_args, remote_timeout_s=None):
        del local_call
        calls.append((machine, remote_tool, remote_args, remote_timeout_s))
        return {"backend": "remote", "windows": [], "capabilities": {}}

    monkeypatch.setattr(human_ui, "_machine_dispatch", dispatch)
    client = TestClient(build_http_app())
    response = client.get("/api/ui/gui/windows", params={"machine": "node"})
    assert response.status_code == 200
    assert calls == [
        (
            "node",
            "gui_list",
            {"_allow_dependency_install": True},
            210,
        )
    ]

def test_webui_headless_desktop_reports_unavailable_without_http_error(tmp_path, monkeypatch):
    from local_shell_mcp.gui import GuiUnavailableError

    _configure(tmp_path, monkeypatch)

    class HeadlessGuiManager:
        async def list_windows(self):
            raise GuiUnavailableError(
                "No graphical Linux session was found; DISPLAY/WAYLAND_DISPLAY are unavailable"
            )

    monkeypatch.setattr(
        "local_shell_mcp.gui.get_gui_manager", lambda: HeadlessGuiManager()
    )
    client = TestClient(build_http_app())
    response = client.get("/api/ui/gui/windows", params={"machine": "local"})
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["machine"] == "local"
    assert payload["available"] is False
    assert payload["windows"] == []
    assert "DISPLAY/WAYLAND_DISPLAY" in payload["reason"]


def test_webui_remote_headless_desktop_reports_unavailable(tmp_path, monkeypatch):
    import local_shell_mcp.human_ui as human_ui

    _configure(tmp_path, monkeypatch)

    class FakeRemote:
        async def call(self, machine, tool, args, *, execution_timeout_s, rpc_timeout_s):
            assert machine == "node"
            assert tool == "gui_list"
            assert rpc_timeout_s == 210
            return {
                "ok": False,
                "message": "No graphical Linux session was found",
                "data": {
                    "status": "error",
                    "error_type": "GuiUnavailableError",
                    "message": "No graphical Linux session was found",
                },
            }

    monkeypatch.setattr(human_ui, "remote_manager", lambda: FakeRemote())
    response = TestClient(build_http_app()).get(
        "/api/ui/gui/windows", params={"machine": "node"}
    )
    assert response.status_code == 200
    assert response.json()["data"] == {
        "machine": "node",
        "available": False,
        "reason": "No graphical Linux session was found",
        "windows": [],
        "capabilities": {},
    }


def test_webui_gui_windows_frame_and_human_input(tmp_path, monkeypatch):
    import local_shell_mcp.human_ui as human_ui

    _configure(tmp_path, monkeypatch)
    calls = []
    discard_calls = []
    scope_calls = []

    def require_scopes(request, *scopes, machine=None):
        scope_calls.append((request.url.path, scopes, machine))

    monkeypatch.setattr(human_ui, "_require_ui_scopes", require_scopes)

    class FakeGuiManager:
        async def list_windows(self):
            return {
                "backend": "fake-native",
                "platform": "linux",
                "windows": [
                    {
                        "id": "window:1",
                        "title": "Demo",
                        "app": "Example",
                        "bounds": {"x": 20, "y": 30, "width": 320, "height": 180},
                    }
                ],
                "capabilities": {"coordinate_input": True},
            }

        async def discard_frame_observation(self, window_id, observation_id):
            discard_calls.append((window_id, observation_id))
            return {"observation_id": observation_id, "discarded": True}

        async def human_act(self, window_id, observation_id, bounds, actions):
            calls.append((window_id, observation_id, bounds, actions))
            return {
                "backend": "fake-native",
                "window_id": window_id,
                "human_control": True,
                "actions": [{"index": 0, "type": actions[0]["type"]}],
            }

    manager = FakeGuiManager()
    monkeypatch.setattr("local_shell_mcp.gui.get_gui_manager", lambda: manager)

    async def gui_frame_data(window_id, machine):
        assert window_id == "window:1"
        assert machine is None
        image = type("Image", (), {"data": b"fake-png", "mime_type": "image/png"})()
        return (
            {
                "backend": "fake-native",
                "observation_id": "obs-1",
                "observation_ttl_s": 30,
                "window": {
                    "id": "window:1",
                    "title": "Demo",
                    "bounds": {"x": 20, "y": 30, "width": 320, "height": 180},
                },
                "capabilities": {"coordinate_input": True},
            },
            image,
        )

    monkeypatch.setattr("local_shell_mcp.tools._gui_frame_data", gui_frame_data)
    client = TestClient(build_http_app())

    windows = client.get("/api/ui/gui/windows", params={"machine": "local"})
    assert windows.status_code == 200
    payload = windows.json()["data"]
    assert payload["machine"] == "local"
    assert payload["backend"] == "fake-native"
    assert payload["available"] is True
    assert payload["windows"][0]["id"] == "window:1"

    frame = client.get(
        "/api/ui/gui/frame",
        params={"machine": "local", "window_id": "window:1"},
    )
    assert frame.status_code == 200
    assert frame.content == b"fake-png"
    assert frame.headers["content-type"] == "image/png"
    assert frame.headers["cache-control"] == "no-store"
    assert frame.headers["x-lsm-gui-window-width"] == "320"
    assert frame.headers["x-lsm-gui-window-height"] == "180"
    assert frame.headers["x-lsm-gui-observation-id"] == "obs-1"
    assert frame.headers["x-lsm-gui-observation-ttl-s"] == "30"
    assert frame.headers["x-lsm-gui-coordinate-input"] == "1"
    assert (
        "/api/ui/gui/frame",
        ("shell:read", "shell:execute"),
        "local",
    ) in scope_calls

    discarded = client.post(
        "/api/ui/gui/frame/discard",
        json={
            "machine": "local",
            "window_id": "window:1",
            "observation_id": "obs-1",
        },
    )
    assert discarded.status_code == 200
    assert discarded.json()["data"]["discarded"] is True
    assert discard_calls == [("window:1", "obs-1")]
    assert (
        "/api/ui/gui/frame/discard",
        ("shell:read", "shell:execute"),
        "local",
    ) in scope_calls

    action = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "local",
            "window_id": "window:1",
            "observation_id": "obs-1",
            "bounds": {"x": 20, "y": 30, "width": 320, "height": 180},
            "actions": [{"type": "click", "x": 12, "y": 8}],
        },
    )
    assert action.status_code == 200
    assert action.json()["data"]["human_control"] is True
    assert calls == [
        (
            "window:1",
            "obs-1",
            {"x": 20, "y": 30, "width": 320, "height": 180},
            [{"type": "click", "x": 12, "y": 8}],
        )
    ]

def test_webui_gui_frame_and_action_respect_disable_local(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_DISABLE_LOCAL", "true")
    get_settings.cache_clear()

    frame_called = []
    action_called = []

    async def frame_data(*_args, **_kwargs):
        frame_called.append(True)
        raise AssertionError("local frame helper must not be reached")

    class Manager:
        async def human_act(self, *_args, **_kwargs):
            action_called.append(True)
            raise AssertionError("local GUI action backend must not be reached")

    monkeypatch.setattr("local_shell_mcp.tools._gui_frame_data", frame_data)
    monkeypatch.setattr("local_shell_mcp.gui.get_gui_manager", lambda: Manager())

    client = TestClient(build_http_app())
    frame = client.get(
        "/api/ui/gui/frame",
        params={"machine": "local", "window_id": "window:1"},
    )
    assert frame.status_code >= 400
    assert "Local access is disabled" in frame.json()["message"]
    assert frame_called == []

    action = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "local",
            "window_id": "window:1",
            "bounds": {"x": 0, "y": 0, "width": 100, "height": 100},
            "actions": [{"type": "click", "x": 1, "y": 1}],
        },
    )
    assert action.status_code >= 400
    assert "Local access is disabled" in action.json()["message"]
    assert action_called == []

def test_webui_gui_action_validates_human_payload(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(build_http_app())

    missing_observation = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "local",
            "window_id": "window:1",
            "bounds": {"x": 0, "y": 0, "width": 10, "height": 10},
            "actions": [{"type": "click", "x": 1, "y": 1}],
        },
    )
    assert missing_observation.status_code == 400
    assert "observation_id is required" in missing_observation.json()["message"]

    missing_bounds = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "local",
            "window_id": "window:1",
            "observation_id": "obs-1",
            "actions": [{"type": "click", "x": 1, "y": 1}],
        },
    )
    assert missing_bounds.status_code == 400
    assert "bounds is required" in missing_bounds.json()["message"]

    too_many = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "local",
            "window_id": "window:1",
            "observation_id": "obs-1",
            "bounds": {"x": 0, "y": 0, "width": 10, "height": 10},
            "actions": [{"type": "wait"}] * 9,
        },
    )
    assert too_many.status_code == 400
    assert "At most 8" in too_many.json()["message"]

def test_webui_gui_api_error_paths(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)

    class InvalidGuiManager:
        async def list_windows(self):
            return ["invalid"]

    monkeypatch.setattr(
        "local_shell_mcp.gui.get_gui_manager",
        lambda: InvalidGuiManager(),
    )
    client = TestClient(build_http_app())

    invalid_windows = client.get("/api/ui/gui/windows", params={"machine": "local"})
    assert invalid_windows.status_code >= 400
    assert "invalid payload" in invalid_windows.json()["message"]

    missing_window = client.get("/api/ui/gui/frame", params={"machine": "local"})
    assert missing_window.status_code == 400
    assert "window_id is required" in missing_window.json()["message"]

    async def failed_frame(*_args, **_kwargs):
        raise RuntimeError("capture failed")

    monkeypatch.setattr("local_shell_mcp.tools._gui_frame_data", failed_frame)
    failed_frame = client.get(
        "/api/ui/gui/frame",
        params={"machine": "local", "window_id": "window:1"},
    )
    assert failed_frame.status_code >= 400
    assert "capture failed" in failed_frame.json()["message"]

    async def missing_image(*_args, **_kwargs):
        raise RuntimeError("GUI backend returned no screenshot")

    monkeypatch.setattr("local_shell_mcp.tools._gui_frame_data", missing_image)
    no_image = client.get(
        "/api/ui/gui/frame",
        params={"machine": "local", "window_id": "window:1"},
    )
    assert no_image.status_code >= 400
    assert "no screenshot" in no_image.json()["message"]

    missing_action_window = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "local",
            "bounds": {"x": 0, "y": 0, "width": 10, "height": 10},
            "actions": [{"type": "click", "x": 1, "y": 1}],
        },
    )
    assert missing_action_window.status_code == 400
    assert "window_id is required" in missing_action_window.json()["message"]

    missing_actions = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "local",
            "window_id": "window:1",
            "observation_id": "obs-1",
            "bounds": {"x": 0, "y": 0, "width": 10, "height": 10},
            "actions": [],
        },
    )
    assert missing_actions.status_code == 400
    assert "non-empty list" in missing_actions.json()["message"]

def test_webui_gui_remote_human_action_dispatch(tmp_path, monkeypatch):
    import local_shell_mcp.human_ui as human_ui

    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "true")
    get_settings.cache_clear()
    calls = []

    async def remote_call(machine, tool, args, timeout_s=None):
        calls.append((machine, tool, args, timeout_s))
        return {
            "backend": "remote-gui",
            "window_id": args["window_id"],
            "human_control": True,
            "actions": [{"index": 0, "type": "click"}],
        }

    monkeypatch.setattr(human_ui, "_remote_call", remote_call)
    client = TestClient(build_http_app())
    bounds = {"x": 20, "y": 30, "width": 320, "height": 180}

    response = client.post(
        "/api/ui/gui/action",
        json={
            "machine": "desktop-node",
            "window_id": "window:1",
            "observation_id": "remote-obs",
            "bounds": bounds,
            "actions": [{"type": "click", "x": 10, "y": 11}],
        },
    )

    assert response.status_code == 200
    assert response.json()["data"]["human_control"] is True

    discarded = client.post(
        "/api/ui/gui/frame/discard",
        json={
            "machine": "desktop-node",
            "window_id": "window:1",
            "observation_id": "remote-obs",
        },
    )
    assert discarded.status_code == 200
    assert calls == [
        (
            "desktop-node",
            "gui_human_action",
            {
                "window_id": "window:1",
                "observation_id": "remote-obs",
                "bounds": bounds,
                "actions": [{"type": "click", "x": 10, "y": 11}],
            },
            210,
        ),
        (
            "desktop-node",
            "gui_frame_discard",
            {
                "window_id": "window:1",
                "observation_id": "remote-obs",
            },
            30,
        ),
    ]

def test_native_file_download_ticket_is_short_lived_and_binary_safe(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    from local_shell_mcp import human_ui

    data = bytes(range(256)) * 4000
    (tmp_path / "test weights.bin").write_bytes(data)
    client = TestClient(build_http_app())
    grant = client.post("/api/ui/files/download-ticket", json={
        "machine": "local", "path": "test weights.bin",
    })
    assert grant.status_code == 200, grant.text
    url = grant.json()["data"]["url"]
    response = client.get(url)
    assert response.status_code == 200, response.text
    assert response.content == data
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["Cache-Control"] == "private, no-store"
    partial = client.get(url, headers={"Range": "bytes=10-20"})
    assert partial.content == data[10:21]
    assert partial.headers["Cache-Control"] == "private, no-store"
    assert client.get("/api/ui/files/download/not-a-token").status_code == 404
    assert client.post("/api/ui/files/download-ticket", json={"machine": "local"}).status_code == 400
    (tmp_path / "directory").mkdir()
    assert client.post("/api/ui/files/download-ticket", json={
        "machine": "local", "path": "directory",
    }).status_code == 400
    (tmp_path / "test weights.bin").write_bytes(b"changed")
    assert client.get(url).status_code == 416

    ticket = url.rsplit("/", 1)[-1]
    with human_ui._UI_DOWNLOAD_LOCK:
        expires, machine, path, size, name = human_ui._UI_DOWNLOAD_GRANTS[ticket]
        human_ui._UI_DOWNLOAD_GRANTS[ticket] = (0, machine, path, size, name)
    assert client.get(url).status_code == 404

def test_file_upload_streams_binary_larger_than_http_json_limit(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_HTTP_REQUEST_BYTES", "1024")
    get_settings.cache_clear()
    client = TestClient(build_http_app())
    data = bytes(range(256)) * 16000
    response = client.post(
        "/api/ui/files/upload", params={"machine": "local", "path": "large.bin"},
        content=data, headers={"content-type": "application/octet-stream"},
    )
    assert response.status_code == 200, response.text
    assert (tmp_path / "large.bin").read_bytes() == data
    again = client.post(
        "/api/ui/files/upload", params={"machine": "local", "path": "large.bin"},
        content=b"different", headers={"content-type": "application/octet-stream"},
    )
    assert again.status_code == 409
    assert (tmp_path / "large.bin").read_bytes() == data
    assert not list(tmp_path.glob(".large.bin.local-shell-mcp-transfer-*.tmp"))

def test_native_file_download_ticket_enforces_machine_permissions(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    (tmp_path / "readable.txt").write_text("ok")
    from local_shell_mcp import human_ui

    read_only = Principal(email=None, subject="read", claims={"auth": "oauth", "scope": "shell:read"})
    deny = Principal(email=None, subject="none", claims={"auth": "oauth", "scope": ""})

    async def check(principal, machine):
        request = Request({"type": "http", "method": "POST", "path": "/api/ui/files/download-ticket", "headers": [], "query_string": b""},
                          receive=_read_request_body({"machine": machine, "path": "readable.txt"}))
        request.state.principal = principal
        return await human_ui.api_file_download_ticket(request)

    def build_body(data):
        payload = json.dumps(data).encode()
        emitted = False
        async def receive():
            nonlocal emitted
            if not emitted:
                emitted = True
                return {"type": "http.request", "body": payload, "more_body": False}
            return {"type": "http.disconnect"}
        return receive

    _read_request_body = build_body
    import asyncio
    assert asyncio.run(check(read_only, "local")).status_code == 200
    assert asyncio.run(check(deny, "local")).status_code == 403
    assert asyncio.run(check(read_only, "remote-a")).status_code == 403

def test_remote_download_chunks_verify_integrity(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    import asyncio
    import hashlib

    from local_shell_mcp import human_ui

    data = bytes(range(100)) * 400
    async def remote(_machine, _tool, args):
        start = args["offset"]
        chunk = data[start: start + args["chunk_size"]]
        return {"data_b64": base64.b64encode(chunk).decode(), "offset": start, "size": len(data),
                "bytes": len(chunk), "sha256": hashlib.sha256(chunk).hexdigest()}
    monkeypatch.setattr(human_ui, "_remote_call", remote)
    async def read():
        result = bytearray()
        async for chunk in human_ui._remote_ui_file_chunks("worker-a", "path", len(data), 10, len(data) - 12):
            result.extend(chunk)
        return bytes(result)
    assert asyncio.run(read()) == data[10:-11]

def test_web_file_list_skips_unneeded_parent_rpc(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    (tmp_path / "parent").mkdir()
    (tmp_path / "parent" / "child").mkdir()
    client = TestClient(build_http_app())
    result = client.get("/api/ui/files", params={
        "machine": "local", "path": "parent/child", "include_parent": "false", "max_entries": 5000,
    })
    assert result.status_code == 200
    assert result.json()["data"]["parent_entries"] == []
    assert result.json()["data"]["truncated"] is False

def test_web_file_list_marks_truncated_directories(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text(name)
    client = TestClient(build_http_app())
    result = client.get("/api/ui/files", params={
        "machine": "local", "path": ".", "include_parent": "false", "max_entries": 2,
    })
    assert result.status_code == 200
    assert result.json()["data"]["truncated"] is True
    assert len(result.json()["data"]["entries"]) == 2

def test_web_file_list_exact_page_is_not_truncated(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    folder = tmp_path / "page"
    folder.mkdir()
    for name in ("a.txt", "b.txt"):
        (folder / name).write_text(name)
    client = TestClient(build_http_app())
    result = client.get("/api/ui/files", params={
        "machine": "local", "path": "page", "include_parent": "false", "max_entries": 2,
    })
    assert result.status_code == 200
    payload = result.json()["data"]
    assert payload["truncated"] is False
    assert len(payload["entries"]) == 2

def test_directory_preview_reports_truncated_listings(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    folder = tmp_path / "preview"
    folder.mkdir()
    for index in range(101):
        (folder / f"file-{index:03d}.txt").write_text("x", encoding="utf-8")
    client = TestClient(build_http_app())
    result = client.get("/api/ui/files/preview", params={"machine": "local", "path": "preview"})
    assert result.status_code == 200
    payload = result.json()["data"]
    assert payload["kind"] == "directory"
    assert payload["truncated"] is True
    assert len(payload["entries"]) == 100

def test_directory_preview_exact_page_is_not_truncated(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    folder = tmp_path / "preview"
    folder.mkdir()
    (folder / "only.txt").write_text("x", encoding="utf-8")
    client = TestClient(build_http_app())
    result = client.get("/api/ui/files/preview", params={"machine": "local", "path": "preview"})
    assert result.status_code == 200
    payload = result.json()["data"]
    assert payload["truncated"] is False
    assert [entry["name"] for entry in payload["entries"]] == ["only.txt"]

@pytest.mark.parametrize(
    ("worker_page", "expected_count", "expected_truncated"),
    [
        ({"entries": ["a", "b"], "truncated": True}, 2, True),
        ({"entries": ["a", "b"], "truncated": False}, 2, False),
        ({"entries": ["a", "b", "c", "d"], "truncated": False}, 3, True),
        (["a", "b", "c"], 3, True),
        (["a", "b"], 2, False),
    ],
)
def test_web_remote_file_list_uses_worker_truncation(
    tmp_path, monkeypatch, worker_page, expected_count, expected_truncated
):
    from local_shell_mcp import human_ui

    _configure(tmp_path, monkeypatch)
    def rows(names):
        return [{"path": name, "type": "file"} for name in names]

    async def dispatch(machine, local, operation, args):
        assert machine == "remote-a"
        assert operation == "list_files"
        assert args["include_truncated"] is True
        assert args["max_entries"] == 4
        if isinstance(worker_page, dict):
            return {**worker_page, "entries": rows(worker_page["entries"])}
        return rows(worker_page)

    monkeypatch.setattr(human_ui, "_machine_dispatch", dispatch)
    monkeypatch.setattr(human_ui, "_machine_uses_windows_paths", lambda _: False)
    monkeypatch.setattr(human_ui, "_require_ui_scopes", lambda *a, **kw: None)
    client = TestClient(build_http_app())
    result = client.get("/api/ui/files", params={
        "machine": "remote-a", "path": ".", "include_parent": "false", "max_entries": 3,
    })
    assert result.status_code == 200
    payload = result.json()["data"]
    assert payload["windows_paths"] is False
    assert payload["truncated"] is expected_truncated
    assert len(payload["entries"]) == expected_count


@pytest.mark.asyncio
async def test_worker_list_page_opt_in_preserves_legacy_response(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_DIRECTORY_ENTRIES", "2")
    get_settings.cache_clear()
    folder = tmp_path / "page"
    folder.mkdir()
    for name in ("a", "b", "c"):
        (folder / name).touch()
    args = {"path": "page", "max_entries": 4, "_human": True}
    old = await execute_worker_tool("list_files", args)
    page = await execute_worker_tool("list_files", {**args, "include_truncated": True})
    assert isinstance(old, list)
    assert page == {"entries": old, "truncated": True}
    (folder / "c").unlink()
    page = await execute_worker_tool("list_files", {**args, "include_truncated": True})
    assert len(page["entries"]) == 2
    assert page["truncated"] is False


@pytest.mark.parametrize("unit", ["bytes", "ByTeS"])
def test_native_remote_file_download_grant_and_range(tmp_path, monkeypatch, unit):
    _configure(tmp_path, monkeypatch)
    import hashlib

    from local_shell_mcp import human_ui

    payload = bytes(range(256)) * 200

    async def dispatch(machine, local, operation, args):
        assert machine == "remote-a"
        assert operation == "transfer_stat"
        return {"type": "file", "size": len(payload), "path": args["path"]}

    remote_reads = []

    async def remote(machine, operation, args):
        assert machine == "remote-a"
        assert operation == "transfer_read_chunk"
        remote_reads.append(args["offset"])
        start = args["offset"]
        chunk = payload[start : start + args["chunk_size"]]
        return {
            "data_b64": base64.b64encode(chunk).decode(), "offset": start,
            "size": len(payload), "bytes": len(chunk),
            "sha256": hashlib.sha256(chunk).hexdigest(),
        }

    monkeypatch.setattr(human_ui, "_machine_dispatch", dispatch)
    monkeypatch.setattr(human_ui, "_remote_call", remote)
    client = TestClient(build_http_app())
    grant = client.post("/api/ui/files/download-ticket", json={"machine": "remote-a", "path": "data.bin"})
    assert grant.status_code == 200, grant.text
    url = grant.json()["data"]["url"]
    head = client.head(url)
    assert head.status_code == 200
    assert head.headers["Content-Length"] == str(len(payload))
    assert head.headers["Accept-Ranges"] == "bytes"
    assert remote_reads == []
    head_range = client.head(url, headers={"Range": f"{unit}=10-31"})
    assert head_range.status_code == 206
    assert head_range.headers["Content-Range"] == f"bytes 10-31/{len(payload)}"
    assert remote_reads == []
    full = client.get(url)
    assert full.status_code == 200
    assert full.content == payload
    partial = client.get(url, headers={"Range": "bytes=10-31"})
    assert partial.status_code == 206
    assert partial.content == payload[10:32]
    assert partial.headers["Content-Range"] == f"bytes 10-31/{len(payload)}"
    for response in (head, head_range, full, partial):
        assert response.headers["Cache-Control"] == "private, no-store"
    assert client.get(url, headers={"Range": "bytes=-11"}).content == payload[-11:]
    assert client.get(url, headers={"Range": "bytes=0-999999"}).content == payload
    for invalid_range in ("bytes=-0", "bytes=8-3", "bytes=--", "bytes=999999-"):
        assert client.get(url, headers={"Range": invalid_range}).status_code == 416

def test_native_remote_binary_upload_uses_bounded_chunks(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    from local_shell_mcp import human_ui

    data = bytes(range(256)) * 9000
    chunks = []
    finishes = []

    async def dispatch(machine, local, operation, args):
        assert machine == "remote-a"
        if operation == "transfer_begin_write":
            assert args["overwrite"] is False
            return {"transfer_id": "transfer-123"}
        if operation == "transfer_finish_write":
            finishes.append(args)
            return {"completed": True}
        raise AssertionError(operation)

    async def remote(machine, operation, args):
        assert machine == "remote-a"
        assert operation == "transfer_write_chunk"
        content = base64.b64decode(args["data_b64"])
        assert len(content) <= human_ui._UI_FILE_CHUNK
        chunks.append((args["offset"], content))
        return {"bytes": len(content)}

    monkeypatch.setattr(human_ui, "_machine_dispatch", dispatch)
    monkeypatch.setattr(human_ui, "_remote_call", remote)
    client = TestClient(build_http_app())
    response = client.post("/api/ui/files/upload", params={
        "machine": "remote-a", "path": "large.bin",
    }, content=data, headers={"Content-Type": "application/octet-stream"})
    assert response.status_code == 200, response.text
    assert b"".join(content for _, content in chunks) == data
    assert [offset for offset, _ in chunks] == [0, 1048576, 2097152]
    assert finishes[0]["expected_sha256"] == __import__("hashlib").sha256(data).hexdigest()


def test_workspace_job_endpoints(tmp_path, monkeypatch):
    from local_shell_mcp import human_ui

    _configure(tmp_path, monkeypatch)
    calls = []

    async def listing(**kwargs):
        calls.append(('list', kwargs))
        return {'jobs': [{'job_id': 'example'}]}

    async def tail(job_id, lines):
        calls.append(('tail', job_id, lines))
        return {'output': 'example output'}

    async def stop(job_id):
        calls.append(('stop', job_id))
        return {'job_id': job_id, 'status': 'stopped'}

    async def retry(job_id):
        calls.append(('retry', job_id))
        return {'job_id': 'new-job'}

    monkeypatch.setattr(human_ui, 'list_jobs', listing)
    monkeypatch.setattr(human_ui, 'tail_job', tail)
    monkeypatch.setattr(human_ui, 'stop_job', stop)
    monkeypatch.setattr(human_ui, 'retry_job', retry)
    with TestClient(build_http_app()) as client:
        prefix = '/api/ui/jobs'
        assert client.get(prefix, params={'limit': 10000, 'offset': -5}).json()['data']['jobs'] == [{'job_id': 'example'}]
        assert calls[-1] == ('list', {'include_finished': True, 'limit': 100, 'offset': 0})
        assert client.get(prefix, params={'limit': 'invalid'}).status_code == 400
        assert client.get(prefix + '/output', params={'job_id': 'example', 'lines': 10000}).json()['data']['output'] == 'example output'
        assert calls[-1] == ('tail', 'example', 1000)
        assert client.get(prefix + '/output').status_code == 400
        assert client.get(prefix + '/output', params={'job_id': 'example', 'lines': 'invalid'}).status_code == 400
        assert client.post(prefix + '/stop', json={'job_id': 'example'}).json()['data']['status'] == 'stopped'
        assert calls[-1] == ('stop', 'example')
        assert client.post(prefix + '/retry', json={'job_id': 'example'}).json()['data']['job_id'] == 'new-job'
        assert calls[-1] == ('retry', 'example')
        assert client.post(prefix + '/stop', json={}).status_code == 400
        assert client.post(prefix + '/unsupported', json={'job_id': 'example'}).status_code == 400
