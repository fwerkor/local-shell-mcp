"""Exercise V2 transforms, forms, persistence and real HTTP streaming offline."""
import json
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/provider_plugins/v2.mjs"
RUNTIME = shutil.which("bun") or shutil.which("node")


@unittest.skipUnless(RUNTIME, "requires Bun or Node")
class ProviderPluginV2Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import os

        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.directory / "plugins.json"
        self.manifest.write_text(json.dumps({"v2": str(FIXTURE)}))
        self.enterContext(patch.dict(os.environ, {
            "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST": str(self.manifest),
            "LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN": RUNTIME,
        }))
        self.enterContext(patch("local_shell_mcp.webui.provider_plugins.packages.root",
                                return_value=self.directory / "state"))

    async def test_transforms_form_and_oauth_refresh(self):
        from local_shell_mcp.webui.provider_plugins.runtime import open_plugin

        async with open_plugin("v2") as (host, providers):
            provider, = providers
            self.assertEqual((provider["id"], provider["version"]), ("v2", 2))
            model, = provider["models"]
            self.assertEqual(model["npm"], "@ai-sdk/openai-compatible")
            self.assertEqual((model["id"], model["apiId"], model["context"]), ("alias", "wire-v2", 99000))
            self.assertEqual([m["type"] for m in provider["methods"]], ["api", "oauth", "oauth"])
            params = {"provider": "v2", "method": 1, "answers": {}}
            first = await host.call("prompt", params)
            self.assertEqual(first["question"]["default"], "global")
            params["answers"] = {"region": "global", "count": "99"}
            invalid = await host.call("prompt", params)
            self.assertTrue(invalid["invalid"])
            params["answers"]["count"] = "3"
            question = await host.call("prompt", params)
            self.assertEqual(question["question"]["type"], "multiselect")
            params["answers"]["features"] = ["not-an-option"]
            self.assertTrue((await host.call("prompt", params))["invalid"])
            params["answers"]["features"] = ["a", "b"]
            self.assertEqual((await host.call("prompt", params))["question"]["default"], "true")
            params["answers"]["enabled"] = "true"
            self.assertEqual(await host.call("prompt", params), {"complete": True})
            auth = await host.call("authorize", params)
            self.assertEqual(auth["method"], "code")
            credentials = await host.call("callback", {"code": "fixture-v2"})
            self.assertEqual(credentials["methodID"], "browser")
            rotated = []
            host.on_auth = rotated.append
            catalog = await host.call("discover", {"provider": "v2", "auth": credentials})
            self.assertEqual(rotated[0]["access"], "renewed-v2")
            self.assertEqual(rotated[0]["refresh"], "rotated-v2")
            self.assertEqual({m["id"]: m["context"] for m in catalog["models"]},
                             {"alias": 149000, "account": 40000})
        async with open_plugin("v2") as (host, _):
            device = await host.call("authorize", {"provider": "v2", "method": 2, "answers": {}})
            self.assertEqual(device["method"], "auto")
            self.assertEqual((await host.call("callback", {}))["access"], "device-v2")
        storage = list((self.directory / "state/storage").glob("*/*.json"))
        values = {data["key"]: data["value"] for path in storage
                  if (data := json.loads(path.read_text()))}
        self.assertGreaterEqual(values["visits"], 3)
        self.assertTrue(values["cleanup"])

    async def test_qoder_waits_for_the_signed_in_account_catalog(self):
        from local_shell_mcp.webui.provider_plugins.runtime import PluginError, open_entry

        async with open_entry(FIXTURE.with_name("async-qoder-v2.mjs"), timeout=5) as (host, initial):
            self.assertEqual(initial[0]["models"][0]["id"], "ultimate")
            params = {"provider": "qoder-cn", "auth": {
                "type": "oauth", "access": "fixture", "refresh": "", "expires": 0}}
            catalog = await host.call("discover", params)
            self.assertEqual([model["id"] for model in catalog["models"]], ["qmodel_latest", "dmodel"])
            params["auth"]["access"] = "fallback"
            with self.assertRaises(PluginError):
                await host.call("discover", params)

    async def test_http_hooks_and_wire_alias(self):
        from local_shell_mcp.webui.provider_plugins.runtime import PluginTransport

        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, dict(self.headers), body))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"v2"}}]}\n\ndata: [DONE]\n\n')

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}/v1"
        entry = self.directory / "entry.mjs"
        entry.write_text(f"import {{ makePlugin }} from {json.dumps(FIXTURE.as_uri())};\n"
                         f"export default makePlugin({json.dumps(base)});\n")
        self.manifest.write_text(json.dumps({"v2": str(entry)}))
        binding = {"plugin": "v2", "provider": "v2", "model": "alias",
                   "wire_model": "wire-v2", "auth": {"type": "api", "key": "test-key"},
                   "session_id": "fixture-session"}
        async with (httpx.AsyncClient(transport=PluginTransport(binding, "openai", 10)) as client,
                    client.stream("POST", base + "/chat/completions", json={"model": "alias", "stream": True}) as response):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["x-fixture-response"], "yes")
            self.assertIn(b'"content":"v2"', await response.aread())
        path, raw_headers, body = seen[0]
        headers = {k.lower(): v for k, v in raw_headers.items()}
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(body["model"], "wire-v2")
        self.assertEqual(body["fixture"], "model")
        self.assertEqual(headers["authorization"], "Bearer test-key")
        self.assertEqual(headers["x-fixture-provider"], "provider")
        self.assertEqual(headers["x-fixture-model"], "model")
        self.assertEqual(headers["x-fixture-session"], "fixture-session")
        self.assertEqual(headers["x-fixture-credential"], "key")
        self.assertEqual(headers["x-fixture-http"], "request")
        self.assertEqual(headers["x-sdk-fetch"], "wrapped")
        self.assertEqual(headers["x-sdk-option"], "yes")

    async def test_v2_pat_form_masks_bridge_string(self):
        from local_shell_mcp.webui.provider_plugins.runtime import open_entry

        entry = self.directory / "entry.mjs"
        entry.write_text("""
          export default {id: 'demo', async setup(ctx) {
            await ctx.integration.transform(editor => {
              editor.method.update({integrationID: 'demo',
                method: {type: 'oauth', id: 'pat', label: 'Token',
                  form: [{type: 'string', key: 'pat', required: true}]},
                async authorize({pat}) {
                  if (pat !== 'fixture') throw Error();
                  return {mode: 'auto', url: 'https://example.invalid',
                    callback: Promise.resolve({type: 'oauth', methodID: 'pat',
                      access: 'fake', refresh: '', expires: 0})};
                }
              });
            });
          }};
        """)
        async with open_entry(entry) as (host, _):
            params = {"provider": "demo", "method": 0, "answers": {}}
            self.assertEqual((await host.call("prompt", params))["question"]["type"], "password")
            params["answers"]["pat"] = "fixture"
            self.assertEqual((await host.call("authorize", params))["method"], "auto")
            self.assertEqual((await host.call("callback", {}))["access"], "fake")

    async def test_qoder_pat_diagnostics(self):
        from local_shell_mcp.webui.provider_plugins import flows

        entry = self.directory / 'pat.mjs'
        self.manifest.write_text(json.dumps({'v2': str(entry)}))
        entry.write_text("""
          export default {id: 'demo', async setup(ctx) {
            await ctx.integration.transform(editor => {
              editor.method.update({integrationID: 'qoder-cn',
                method: {type: 'oauth', id: 'pat', label: 'Token',
                  form: [{type: 'string', key: 'pat', required: true}]},
                async authorize({pat}) {
                  return {mode: 'auto', url: 'https://example.invalid',
                    callback: Promise.reject(Object.assign(Error('private ' + pat),
                      {status: pat === 'fixture' ? 403 : 500}))};
                }
              });
            });
          }};
        """)
        for value, expected in [(' fixture ', 'pat_rejected'), ('other', 'pat_exchange')]:
            params = {'provider': 'qoder-cn', 'method': 0, 'answers': {'pat': value}}
            result = await flows.start('v2', params, lambda *_: 'unused')
            identity = result['flow']
            self.addAsyncCleanup(flows.cancel, identity)
            await flows.get(identity).task
            self.assertEqual(flows.status(identity), {'state': 'failed', 'name': None, 'error': expected})
