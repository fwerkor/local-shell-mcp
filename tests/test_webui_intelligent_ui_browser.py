"""Exercise assistant-only sandbox rendering through React, SSE and saved messages."""
import asyncio
import socket

import pytest
from conftest import poll_until_deadline
from starlette.applications import Starlette

from local_shell_mcp.main import _with_oauth_routes
from local_shell_mcp.settings import get_settings
from local_shell_mcp.webui import generation_routes
from local_shell_mcp.webui.intelligent_ui import INTELLIGENT_UI

APP = """```lsmui Lab
<style>.panels{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px}</style>
<div class="panels">
<label><input id="check" type="checkbox">Done</label>
<label>Rate<input id="rate" type="range" min="1" max="9" value="3"></label>
</div>
<svg viewBox="0 0 100 24"><circle cx="18" cy="12" r="6"/></svg>
<canvas width="210" height="60"></canvas>
<output id="result">Pending</output>
<button id="add">Count</button><button id="reply">Draft result</button>
<script>
const slider = document.getElementById("rate");
let score = lsm.state ?? 0;
const ctx = document.querySelector("canvas").getContext("2d");
function update() {
  ctx.clearRect(0, 0, 210, 60);
  ctx.fillRect(5, 5, slider.value * 10, 10);
  document.querySelector("circle").setAttribute("cx", slider.value * 10);
  document.getElementById("result").textContent = (slider.value * 2) + "/" + score;
}
slider.addEventListener("input", update);
document.getElementById("add").addEventListener("click", () => { lsm.save(++score); update(); });
document.getElementById("reply").addEventListener("click", () => lsm.reply("Reviewed " + score));
update();
</script>
```"""


@pytest.mark.asyncio
async def test_inline_app_stream_state_and_opt_out(tmp_path, monkeypatch):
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
    finish = asyncio.Event()
    requests = []

    async def generate(profile, messages, **kwargs):
        enabled = any("```lsmui" in str(m["content"]) for m in messages if m["role"] == "system")
        requests.append(enabled)
        if not enabled:
            yield "Plain reply"
            return
        yield "Let us try it.\n\n" + APP[:-3]
        await asyncio.wait_for(finish.wait(), timeout=25)
        example = INTELLIGENT_UI.split("```lsmui ", 1)[1].split("```", 1)[0]
        yield "```\n\n```lsmui " + example + "```\n\nReady."

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", generate)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(_with_oauth_routes(Starlette()), host="127.0.0.1", port=port,
                                          lifespan="on", log_level="error", access_log=False))
    task = asyncio.create_task(server.serve())
    browser = None
    try:
        for _ in poll_until_deadline():
            if server.started:
                break
            if task.done():
                raise RuntimeError("WebUI server stopped")
            await asyncio.sleep(0.05)
        assert server.started
        async with playwright.async_playwright() as manager:
            try:
                browser = await manager.chromium.launch(headless=True)
            except playwright.Error as exc:
                if "Executable doesn't exist" in str(exc):
                    pytest.skip("Chromium is not installed")
                raise
            page = await browser.new_page(viewport={"width": 1280, "height": 900}, locale="en-US")
            page.set_default_timeout(12000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(f"http://127.0.0.1:{port}/c/new", wait_until="domcontentloaded")
            selector = page.get_by_test_id("model-selector-button")
            await selector.click()
            await page.locator("#model-search").fill("mock-test-model")
            await page.get_by_text("mock-test-model", exact=True).first.click()
            await selector.get_by_text("mock-test-model", exact=True).wait_for()
            composer = page.locator("textarea").first
            await composer.fill("Show an interactive lab")
            await page.locator('button[type="submit"]').first.click()
            frame = page.frame_locator('iframe[title="Lab"]')
            await frame.get_by_text("Pending", exact=True).wait_for()
            assert await frame.locator("main").get_attribute("inert") is not None
            finish.set()
            await page.get_by_text("Ready.", exact=True).first.wait_for()
            await frame.get_by_text("6/0", exact=True).wait_for()
            await frame.get_by_label("Done").check()
            await frame.get_by_label("Rate").press("ArrowRight")
            await frame.get_by_text("Count", exact=True).click()
            await frame.get_by_text("8/1", exact=True).wait_for()
            assert await frame.locator("circle").get_attribute("cx") == "40"
            assert await frame.locator("canvas").evaluate(
                "(c) => c.getContext('2d').getImageData(40, 8, 1, 1).data[3] === 255")
            await composer.fill("Draft")
            await frame.get_by_text("Draft result", exact=True).click()
            insert = page.get_by_role("button", name="Add to message")
            await insert.wait_for()
            assert await composer.input_value() == "Draft"
            await insert.click()
            assert await composer.input_value() == "Draft\nReviewed 1"
            assert requests == [True]
            example = page.frame_locator('iframe[title="Split a bill"]')
            await example.get_by_text("20.00", exact=True).wait_for()
            await example.get_by_label("People").fill("4")
            await example.get_by_text("15.00", exact=True).wait_for()
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.reload()
            await frame.get_by_text("8/1", exact=True).wait_for()
            assert await frame.get_by_label("Done").is_checked()
            assert await frame.locator("body").evaluate("(e) => e.scrollWidth <= e.clientWidth + 1")
            region = page.get_by_role("region", name="Lab", exact=True)
            await region.get_by_role("button", name="Stop", exact=True).click()
            await frame.get_by_text("Pending", exact=True).wait_for()
            await region.get_by_role("button", name="Run Code", exact=True).click()
            await frame.get_by_text("8/1", exact=True).wait_for()
            await region.get_by_role("button", name="Reset", exact=True).click()
            await frame.get_by_text("6/0", exact=True).wait_for()
            assert not await frame.get_by_label("Done").is_checked()
            response = await page.request.patch(f"http://127.0.0.1:{port}/api/user/preferences",
                                                data={"intelligentUI": False})
            assert response.ok
            await page.reload()
            await frame.get_by_text("Pending", exact=True).wait_for()
            assert not await region.get_by_role("button", name="Stop", exact=True).count()
            await composer.fill("Check disabled")
            await page.locator('button[type="submit"]').first.click()
            await page.get_by_text("Plain reply", exact=True).first.wait_for()
            assert requests == [True, False]
            assert not errors, errors
    finally:
        finish.set()
        if browser is not None:
            await browser.close()
        server.should_exit = True
        await asyncio.wait_for(task, timeout=15)
        get_settings.cache_clear()
