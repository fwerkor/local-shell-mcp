from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
TUI_NAME = "local-shell-mcp-tui.exe" if os.name == "nt" else "local-shell-mcp-tui"
TUI_PATH = ROOT / "ui" / "dist" / TUI_NAME


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_health(port: int, process: subprocess.Popen[str], timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    url = f"http://127.0.0.1:{port}/healthz"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise RuntimeError(
                f"UI smoke server exited with {process.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}"
            )
        try:
            with urllib.request.urlopen(url, timeout=1) as response:  # noqa: S310
                if response.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError):
            time.sleep(0.1)
    raise TimeoutError(f"Server did not become healthy within {timeout_s}s: {url}")


def run_browser(port: int) -> None:
    origin = f"http://127.0.0.1:{port}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        try:
            # No intermediate Open WebUI button: the initial request enters LSM OAuth.
            page.goto(origin + "/ui")
            page.wait_for_url("**/oauth/authorize**")
            expect(page.get_by_role("button", name="Approve access", exact=True)).to_be_visible()
            assert page.evaluate("fetch('/api/ui/bootstrap').then(r => r.status)") == 401
            page.get_by_role("button", name="Approve access", exact=True).click()
            page.wait_for_url("**/c/new", timeout=30_000)
            expect(page.locator("#root")).not_to_be_empty(timeout=30_000)
            # The former pages are now panels in a single workspace.
            page.goto(origin + "/control/workspace")
            expect(page.get_by_role("tree")).to_be_visible(timeout=20_000)
            for name in ("Terminals", "Jobs", "Sessions", "Audit", "Machines"):
                panel = page.get_by_role("tab", name=name, exact=True)
                expect(panel).to_be_visible()
                panel.click()
                expect(panel).to_have_attribute("aria-selected", "true")
            expect(page.get_by_role("button", name="Open desktop", exact=True)).to_be_visible()
            assert page.locator("#application").count() == 0
            assert page.locator('iframe[src^="/ui"]').count() == 0
            # The legacy file route is still a compatible workspace entry.
            page.goto(origin + "/control/files")
            entry = page.get_by_role("treeitem", name="mouse-second.txt", exact=True)
            expect(entry).to_be_visible(timeout=20_000)
            entry.click()
            editor = page.locator(".monaco-editor .view-lines")
            expect(editor).to_contain_text("second", timeout=20_000)
            editor.click()
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.insert_text("React workspace smoke edited this file")
            save = page.get_by_role("button", name="Save", exact=True)
            expect(save).to_be_enabled()
            save.click()
            expect(save).to_be_disabled(timeout=20_000)
            page.reload()
            page.get_by_role("treeitem", name="mouse-second.txt", exact=True).click()
            expect(page.locator(".monaco-editor .view-lines")).to_contain_text(
                "React workspace smoke edited this file", timeout=20_000
            )
            # Exercise the browser renderer with synthetic, deterministic frame data.
            # No physical display, remote machine or user application is involved.
            first = io.BytesIO()
            Image.new("RGB", (320, 200), "white").save(first, "JPEG")
            delta = io.BytesIO()
            Image.new("RGB", (16, 16), "blue").save(delta, "PNG")
            acknowledgements = []

            def display_socket(ws):
                metadata = {"type": "frame", "image": True, "ttl_s": 25,
                            "bounds": {"x": 0, "y": 0, "width": 320, "height": 200},
                            "coordinate_input": False}

                def receive(message):
                    if not isinstance(message, str):
                        return
                    packet = json.loads(message)
                    if packet.get("type") != "frame-ack":
                        return
                    acknowledgements.append(packet["frame_id"])
                    if packet["frame_id"] == 1:
                        ws.send(json.dumps({**metadata, "observation_id": "fixture-2", "frame_id": 2,
                                            "patch": {"base_id": 1, "x": 10, "y": 10, "width": 16, "height": 16}}))
                        ws.send(delta.getvalue())

                ws.on_message(receive)
                ws.send(json.dumps({"type": "ready"}))
                ws.send(json.dumps({**metadata, "observation_id": "fixture-1", "frame_id": 1}))
                ws.send(first.getvalue())

            page.route("**/api/lsm/controller/gui/windows**", lambda route: route.fulfill(json={
                "ok": True, "data": {"available": True, "windows": [{"window_id": "fixture", "title": "Synthetic desktop"}]}
            }))
            page.route_web_socket("**/ws/desktop?**", display_socket)
            page.get_by_role("button", name="Open desktop", exact=True).click()
            page.get_by_role("button", name="Synthetic desktop", exact=True).click()
            surface = page.get_by_role("img", name="Desktop window frame")
            expect(surface).to_be_visible(timeout=20_000)
            page.wait_for_function("""() => {
                const c = document.querySelector('canvas[aria-label="Desktop window frame"]');
                if (!c || c.width !== 320 || c.height !== 200) return false;
                const ctx = c.getContext('2d');
                const inside = ctx.getImageData(12, 12, 1, 1).data;
                const outside = ctx.getImageData(100, 100, 1, 1).data;
                return inside[0] === 0 && inside[1] === 0 && inside[2] === 255 && outside[0] > 245;
            }""", timeout=20_000)
            assert acknowledgements == [1, 2]
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(origin + "/control/workspace")
            expect(page.get_by_role("button", name="Toggle file tree", exact=True)).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
            assert not errors, errors
        finally:
            browser.close()


def main() -> int:
    port = free_port()
    with tempfile.TemporaryDirectory(prefix="local-shell-mcp-ui-smoke-") as temp_dir:
        workspace = Path(temp_dir) / "workspace"
        state_dir = Path(temp_dir) / "state"
        workspace.mkdir()
        (workspace / "mouse-first.txt").write_text("first", encoding="utf-8")
        (workspace / "mouse-second.txt").write_text("second", encoding="utf-8")
        state_dir.mkdir()
        now = time.time()
        audit_records = [
            {
                "ts": now - 21,
                "event": "mcp_tool_call_start",
                "call_id": "audit-old-call",
                "tool": "audit-old-tool",
                "machine": "local",
                "arguments": {"keyword_args": {"command": "audit-old-input"}},
            },
            {
                "ts": now - 20,
                "event": "mcp_tool_call_end",
                "call_id": "audit-old-call",
                "tool": "audit-old-tool",
                "machine": "local",
                "ok": True,
                "result": {"detail": "audit-old-detail"},
            },
            {
                "ts": now - 11,
                "event": "mcp_tool_call_start",
                "call_id": "audit-new-call",
                "tool": "audit-new-tool",
                "machine": "local",
                "arguments": {"keyword_args": {"command": "audit-new-input"}},
            },
            {
                "ts": now - 10,
                "event": "mcp_tool_call_end",
                "call_id": "audit-new-call",
                "tool": "audit-new-tool",
                "machine": "local",
                "ok": True,
                "result": {"detail": "audit-new-detail"},
            },
        ]
        (state_dir / "audit.jsonl").write_text(
            "\n".join(json.dumps(record) for record in audit_records) + "\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": str(ROOT / "src"),
                "LOCAL_SHELL_MCP_HOST": "127.0.0.1",
                "LOCAL_SHELL_MCP_PORT": str(port),
                "LOCAL_SHELL_MCP_MODE": "mcp",
                "LOCAL_SHELL_MCP_WORKSPACE_ROOT": str(workspace),
                "LOCAL_SHELL_MCP_STATE_DIR": str(state_dir),
                "LOCAL_SHELL_MCP_AUTH_MODE": "oauth",
                "LOCAL_SHELL_MCP_AUTH_BYPASS_LOCALHOST": "false",
                "LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN": "",
                "LOCAL_SHELL_MCP_OAUTH_JWT_SECRET": "0123456789abcdef" * 4,
                "LOCAL_SHELL_MCP_REMOTE_ENABLED": "false",
                "LOCAL_SHELL_MCP_UI_WALLPAPER": "none",
                "LOCAL_SHELL_MCP_UI_TUI_COMMAND": str(TUI_PATH),
            }
        )
        if os.getenv("LOCAL_SHELL_MCP_COVERAGE") == "1":
            env["COVERAGE_PROCESS_START"] = str(ROOT / "pyproject.toml")
            env["COVERAGE_FILE"] = str(ROOT / ".coverage")
            env["PYTHONPATH"] = os.pathsep.join(
                item
                for item in (str(ROOT), str(ROOT / "src"), env.get("PYTHONPATH", ""))
                if item
            )
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "local_shell_mcp.main", "--mode", "mcp", "--no-remote"],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            wait_for_health(port, process)
            run_browser(port)
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if process.returncode not in {0, -15}:
            stdout, stderr = process.communicate()
            raise RuntimeError(
                f"UI smoke server stopped with {process.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}"
            )

    print("Human UI browser smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
