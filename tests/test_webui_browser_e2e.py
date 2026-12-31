"""Real Chromium-to-React-to-Python-to-SQLite streaming-chat regression.

The browser dependency is optional at Controller startup. CI's browser matrix
installs it; source-only unit-test environments skip this integration test.
"""

from __future__ import annotations

import asyncio
import socket

import pytest
from conftest import poll_until_deadline
from starlette.applications import Starlette

from local_shell_mcp.main import _with_oauth_routes
from local_shell_mcp.settings import get_settings
from local_shell_mcp.webui import generation_routes


@pytest.mark.asyncio
@pytest.mark.parametrize("with_attachment", [False, True])
async def test_real_react_chat_uses_native_python_streaming_and_sqlite(tmp_path, monkeypatch, with_attachment):
    playwright = pytest.importorskip("playwright.async_api")
    import uvicorn

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_UI_ENABLED", "true")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "false")
    monkeypatch.setenv("LOCAL_SHELL_MCP_MODEL_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("LOCAL_SHELL_MCP_MODEL", "mock-test-model")
    monkeypatch.delenv("LOCAL_SHELL_MCP_STATE_BACKEND", raising=False)
    get_settings.cache_clear()

    async def generated_tokens(profile, messages, **_kwargs):
        assert profile.model == "mock-test-model"
        if with_attachment:
            import json
            from pathlib import Path
            content = messages[-1]["content"]
            text_blocks = ([part["text"] for part in content if part["type"] == "text"]
                           if isinstance(content, list) else [content])
            text = next(part for part in text_blocks
                        if "Controller attachments (use authorized LSM file tools):" in part)
            prompt, descriptors = text.split("Controller attachments (use authorized LSM file tools):\n")
            assert "Verify Python streaming works." in prompt
            uploaded = json.loads(descriptors)[0]
            assert uploaded["machine"] == "local"
            assert Path(uploaded["path"]).read_text() == "Actual original React upload"
            assert any("Actual original React upload" in part for part in text_blocks)
        else:
            assert messages[-1]["content"] == "Verify Python streaming works."
        for chunk in ("Hello ", "from ", "the mocked model."):
            await asyncio.sleep(0.01)
            yield chunk

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", generated_tokens)
    app = _with_oauth_routes(Starlette())
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as port_probe:
        port_probe.bind(("127.0.0.1", 0))
        port = port_probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                          lifespan="on", log_level="error", access_log=False))
    task = asyncio.create_task(server.serve())
    browser = None
    try:
        for _ in poll_until_deadline():
            if server.started:
                break
            if task.done():
                raise RuntimeError("WebUI test server exited prematurely")
            await asyncio.sleep(0.05)
        assert server.started
        async with playwright.async_playwright() as manager:
            try:
                browser = await manager.chromium.launch(headless=True)
            except playwright.Error as exc:
                if "Executable doesn't exist" in str(exc):
                    pytest.skip("Optional Chromium executable is not installed in this CI job")
                raise
            page = await browser.new_page(viewport={"width": 1280, "height": 800})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(f"http://127.0.0.1:{port}/c/new", wait_until="domcontentloaded")
            # The retained React selector deliberately starts with no model
            # selected. Pick the configured model through the actual UI; an
            # implicit default would bypass the model selection contract.
            selector = page.get_by_test_id("model-selector-button")
            await selector.click(timeout=15_000)
            await page.locator("#model-search").fill("mock-test-model")
            await page.get_by_text("mock-test-model", exact=True).first.click()
            await selector.get_by_text("mock-test-model", exact=True).wait_for(timeout=15_000)
            if with_attachment:
                async with page.expect_response(lambda response: response.request.method == "POST" and
                                                response.url.endswith("/api/files")) as uploaded:
                    await page.locator('input[type="file"]').first.set_input_files({
                        "name": "original-react.txt", "mimeType": "text/plain",
                        "buffer": b"Actual original React upload"})
                response = await uploaded.value
                assert response.status == 200, await response.text()
                await page.get_by_text("original-react.txt", exact=True).first.wait_for(timeout=10000)
            await page.locator("textarea").first.fill("Verify Python streaming works.")
            await page.locator('button[type="submit"]').first.click()
            await page.get_by_text("Hello from the mocked model.", exact=True).first.wait_for(timeout=15_000)
            assert not errors, errors
            assert "/c/" in page.url
            from local_shell_mcp.sqlite_store import shared_database

            db = shared_database(get_settings().state_dir.resolve())
            with db.connect() as connection:
                messages = connection.execute("SELECT role,text FROM messages ORDER BY created_at").fetchall()
                assert any(row["role"] == "user" and row["text"] == "Verify Python streaming works." for row in messages)
                assert any(row["role"] == "assistant" and row["text"] == "Hello from the mocked model." for row in messages)
                statuses = [row[0] for row in connection.execute("SELECT status FROM runs").fetchall()]
                assert "complete" in statuses
    finally:
        if browser is not None:
            await browser.close()
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_real_react_machine_permission_scopes_and_inheritance(tmp_path, monkeypatch):
    """Verify the user can edit global, project and chat machine permissions."""
    playwright = pytest.importorskip("playwright.async_api")
    import httpx
    import uvicorn

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_UI_ENABLED", "true")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "false")
    get_settings.cache_clear()
    app = _with_oauth_routes(Starlette())
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                          lifespan="on", log_level="error", access_log=False))
    task = asyncio.create_task(server.serve())
    browser = None
    try:
        for _ in poll_until_deadline():
            if server.started:
                break
            if task.done():
                raise RuntimeError("The WebUI server stopped early")
            await asyncio.sleep(0.05)
        assert server.started
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as http:
            created = await http.post("/api/projects", json={"name": "Project defaults"})
            assert created.status_code == 201, created.text
            project_id = created.json()["id"]
            chat = await http.post("/api/convos", json={"title": "Permission test", "projectId": project_id})
            assert chat.status_code == 201
            conversation_id = chat.json()["conversationId"]
            async with playwright.async_playwright() as manager:
                try:
                    browser = await manager.chromium.launch(headless=True)
                except playwright.Error as exc:
                    if "Executable doesn't exist" in str(exc):
                        pytest.skip("Optional Chromium executable is unavailable")
                    raise
                page = await browser.new_page(viewport={"width": 1366, "height": 820})
                failures = []
                page.on("pageerror", lambda error: failures.append(str(error)))
                await page.goto(f"http://127.0.0.1:{port}/c/{conversation_id}",
                                wait_until="domcontentloaded")
                # The composer popup is labelled in the UI's own language and
                # exposes machine access as segmented buttons, not a <select>.
                selector = page.get_by_role("button", name="Tools Options", exact=True)
                await selector.wait_for(timeout=15_000)
                await page.set_viewport_size({"width": 1000, "height": 480})
                await selector.click()
                dialog = page.get_by_role("dialog", name="Tool Library")
                await dialog.wait_for()
                bounds = await dialog.bounding_box()
                assert bounds and bounds["y"] >= 0 and bounds["y"] + bounds["height"] <= 480
                assert bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 1000
                await page.get_by_role("button", name="Current chat", exact=True).click()
                await page.get_by_role("button", name="local Read only").wait_for(timeout=10_000)
                await page.get_by_role("group", name="Permission scope").get_by_role("button", name="Global defaults", exact=True).click()
                await page.get_by_role("button", name="local Read only").click()
                for _ in poll_until_deadline():
                    if (await http.get("/api/lsm/permissions/defaults")).json().get("machines", {}).get("local") == "read":
                        break
                    await asyncio.sleep(0.03)
                assert (await http.get("/api/lsm/permissions/defaults")).json()["machines"]["local"] == "read"
                await page.get_by_role("group", name="Permission scope").get_by_role("button", name="Project defaults", exact=True).click()
                await page.get_by_role("button", name="local Read/write").click()
                for _ in poll_until_deadline():
                    if (await http.get(f"/api/lsm/permissions/projects/{project_id}")).json().get("machines", {}).get("local") == "write":
                        break
                    await asyncio.sleep(0.03)
                assert (await http.get(f"/api/lsm/permissions/projects/{project_id}")).json()["machines"]["local"] == "write"
                await page.get_by_role("group", name="Permission scope").get_by_role("button", name="Current chat", exact=True).click()
                await page.get_by_role("button", name="local None").click()
                for _ in poll_until_deadline():
                    if (await http.get(f"/api/lsm/preferences/{conversation_id}")).json().get("machines", {}).get("local") == "none":
                        break
                    await asyncio.sleep(0.03)
                applied = (await http.get(f"/api/lsm/preferences/{conversation_id}")).json()
                assert applied["machines"]["local"] == "none"
                assert applied["effective"]["local"] == "none"
                assert failures == [], failures
    finally:
        if browser:
            await browser.close()
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        get_settings.cache_clear()
