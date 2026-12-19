from __future__ import annotations

from fastapi.testclient import TestClient

from local_shell_mcp.http_app import build_http_app
from local_shell_mcp.settings import get_settings


def _configure_http(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.delenv("LOCAL_SHELL_MCP_DISABLE_LOCAL", raising=False)
    get_settings.cache_clear()


def test_http_status_and_auth_routes(tmp_path, monkeypatch):
    _configure_http(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "oauth")
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST", "false")
    get_settings.cache_clear()
    client = TestClient(build_http_app())

    assert client.get("/healthz").status_code == 200
    assert client.get("/version").status_code == 401
    assert client.post("/tools/tree", json={"cwd": "."}).status_code == 401


def test_http_file_mutation_completes(tmp_path, monkeypatch):
    _configure_http(tmp_path, monkeypatch)

    response = TestClient(build_http_app()).post(
        "/tools/write_file", json={"path": "target.txt", "content": "done"}
    )

    assert response.status_code == 200
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "done"
