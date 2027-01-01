"""Exercise the real JavaScript metadata adapter against an offline fixture."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / 'src/local_shell_mcp/webui/provider_plugins/host.mjs'
FIXTURE = ROOT / 'tests/fixtures/provider_plugins/acme.mjs'
RUNTIME = shutil.which('bun') or shutil.which('node')
# Unlike the runtime's 30-second per-RPC timeout, this watchdog includes
# cold process startup, every request in the batch, pipe I/O, and shutdown.
RPC_BATCH_TIMEOUT_S = 60


@unittest.skipUnless(RUNTIME, 'requires Bun or Node')
class ProviderPluginMetadataTest(unittest.TestCase):
    def rpc(self, *requests, fixture=FIXTURE):
        messages = [{'id': 0, 'method': 'init', 'params': {'entry': str(fixture)}}]
        messages.extend({'id': i, 'method': method, 'params': params}
                        for i, (method, params) in enumerate(requests, 1))
        result = subprocess.run([RUNTIME, str(HOST)], input=''.join(json.dumps(msg) + '\n' for msg in messages),
                                text=True, capture_output=True, check=True, timeout=RPC_BATCH_TIMEOUT_S)
        frames = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([frame['id'] for frame in frames], list(range(len(messages))))
        return frames

    def test_metadata(self):
        frame, = self.rpc()
        provider, = frame['result']
        self.assertEqual(provider['id'], 'acme')
        self.assertEqual([m['type'] for m in provider['methods']], ['api', 'oauth', 'oauth'])
        model, = provider['models']
        self.assertEqual((model['id'], model['context'], model['output']), ('coder', 200000, 32000))

    def test_seed_only_missing_v1_models(self):
        source = {'name': 'OpenAI', 'npm': '@ai-sdk/openai', 'api': 'https://api.openai.com/v1',
                  'models': {'coder': {'id': 'coder', 'limit': {'context': 128000}}}}
        _, seeded, discovered = self.rpc(
            ('seedCatalog', {'sources': {'openai': source, 'undeclared': source}}),
            ('discover', {'provider': 'openai', 'auth': {
                'type': 'oauth', 'access': 'fixture-access', 'refresh': 'fixture-refresh',
                'expires': 4102444800000,
            }}),
            fixture=FIXTURE.with_name('auth-only.mjs'),
        )
        provider, = seeded['result']
        self.assertEqual(provider['id'], 'openai')
        self.assertFalse(provider['needsCatalog'])
        model, = discovered['result']['models']
        self.assertEqual((model['id'], model['npm'], model['api'], model['context']),
                         ('coder', '@ai-sdk/openai', 'https://account.example.invalid/v1', 128000))
        _, seeded = self.rpc(('seedCatalog', {'sources': {'acme': source}}))
        model, = seeded['result'][0]['models']
        self.assertEqual(model['apiId'], 'wire-coder')

    def test_prompts(self):
        def question(answers):
            return ('prompt', {'provider': 'acme', 'method': 0, 'answers': answers})
        _, first, invalid, team, password, done, hidden = self.rpc(
            question({}), question({'region': 'unknown'}), question({'region': 'global', 'team': 'bad'}),
            question({'region': 'global', 'team': 't-demo'}),
            question({'region': 'global', 'team': 't-demo', 'secret': 'not-returned'}),
            question({'region': 'local', 'team': 't-demo'}),
        )
        self.assertEqual(first['result']['question']['key'], 'region')
        self.assertTrue(invalid['result']['invalid'])
        self.assertEqual(team['result']['question']['key'], 'team')
        self.assertTrue(team['result']['invalid'])
        self.assertEqual(password['result']['question']['type'], 'password')
        self.assertEqual(done['result'], {'complete': True})
        self.assertEqual(hidden['result'], {'complete': True})
        self.assertNotIn('not-returned', json.dumps(done))

    def test_fetch_exceptions_return_only_known_codes(self):
        requests = [('fetch', {'provider': 'acme', 'auth': {'type': 'api', 'key': 'private-fixture'},
                               'url': 'https://api.acme.example/v1/responses', 'httpMethod': 'POST',
                               'body': '{"input":"private prompt"}', 'wireModel': model})
                    for model in ('reset', 'invalid', 'opaque')]
        _, *frames = self.rpc(*requests)
        self.assertEqual(frames, [{'id': index, 'error': {'code': code}}
                                  for index, code in enumerate(('network', 'validation', 'fetch'), 1)])

    def test_unsupported_rpc_is_rejected(self):
        _, frame = self.rpc(('fetch', {}))
        self.assertIn('error', frame)


class ModelChannelMetadataTest(unittest.TestCase):
    def test_projection(self):
        from local_shell_mcp.webui.provider_plugins import model_channel_metadata
        model = {'id': 'alias', 'apiId': 'real-model', 'npm': '@ai-sdk/openai',
                 'api': 'https://example.org/v1/', 'context': 200000, 'output': 32000}
        self.assertEqual(model_channel_metadata(model), {
            'provider': 'openai-responses', 'base_url': 'https://example.org/v1',
            'model': 'alias', 'wire_model': 'real-model', 'context_window': 200000,
            'max_output_tokens': 32000,
        })

    def test_reject_unknown_sdk_and_credential_urls(self):
        from local_shell_mcp.webui.provider_plugins import model_channel_metadata
        base = {'id': 'test', 'npm': '@ai-sdk/openai-compatible', 'api': 'https://example.org/v1'}
        for changes in ({'npm': 'unknown'}, {'api': 'https://user:secret@example.org/v1'},
                        {'api': 'http://example.org/v1'}, {'api': 'https://example.org/v1?key=secret'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                model_channel_metadata({**base, **changes})


@unittest.skipUnless(RUNTIME, 'requires Bun or Node')
class PluginRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import os
        import tempfile
        from unittest.mock import patch
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch('local_shell_mcp.webui.provider_plugins.packages.root',
                                return_value=Path(directory) / 'state'))
        manifest = Path(directory) / 'plugins.json'
        manifest.write_text(json.dumps({'acme': str(FIXTURE)}))
        self.enterContext(patch.dict(os.environ, {
            'LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST': str(manifest),
            'LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN': RUNTIME,
        }))

    async def test_auth_discovery_and_stream(self):
        from local_shell_mcp.webui.provider_plugins.runtime import open_plugin
        from local_shell_mcp.webui.providers import ModelUsage, ProviderConfig, stream_model
        async with open_plugin('acme') as (host, _):
            auth = await host.call('apiKey', {
                'provider': 'acme', 'method': 0, 'answers': {'region': 'local'},
                'key': 'fixture-secret',
            })
            self.assertEqual(auth, {'type': 'api', 'key': 'fixture-secret', 'metadata': {'region': 'local'}})
            catalog = await host.call('discover', {'provider': 'acme', 'auth': auth})
            self.assertEqual(catalog['models'][0]['apiId'], 'wire-coder')
            self.assertEqual(await host.call('usage', {'provider': 'acme', 'auth': auth}),
                             {'used': 3, 'total': 100})
        config = ProviderConfig('openai', 'coder', 'https://api.acme.example/v1/chat/completions',
                                'fixture-secret', plugin={
                                    'plugin': 'acme', 'provider': 'acme', 'auth': auth,
                                    'wire_model': 'wire-coder',
                                })
        events = [event async for event in stream_model(config, [{'role': 'user', 'content': 'test'}])]
        self.assertEqual(''.join(event for event in events if isinstance(event, str)), 'hello world')
        usage = next(event for event in events if isinstance(event, ModelUsage))
        self.assertIsNotNone(usage)
        self.assertNotIn("plugin=", repr(config))

    async def test_summary_reasoning_fallback_overrides_plugin_body(self):
        from local_shell_mcp.webui.provider_plugins.runtime import open_plugin
        from local_shell_mcp.webui.providers import ProviderConfig, stream_model

        async with open_plugin('acme') as (host, _):
            auth = await host.call('apiKey', {
                'provider': 'acme', 'method': 0, 'answers': {'region': 'local'},
                'key': 'fixture-secret',
            })
        config = ProviderConfig('openai', 'reasoning-probe', 'https://api.acme.example/v1/chat/completions',
                                'fixture-secret', plugin={
                                    'plugin': 'acme', 'provider': 'acme', 'auth': auth,
                                    'wire_model': 'reasoning-probe',
                                })
        events = [event async for event in stream_model(
            config, [{'role': 'user', 'content': 'test'}], disable_reasoning=True)]
        sent = json.loads(next(event for event in events if isinstance(event, str)))
        self.assertEqual(sent['reasoning_effort'], 'none')
        self.assertEqual(sent['reasoning'], {'enabled': True})
        self.assertEqual(sent['thinking'], {'type': 'enabled'})

    async def test_runtime_seeds_auth_only_plugin(self):
        from unittest.mock import AsyncMock, patch

        from local_shell_mcp.webui.provider_plugins import model_channel_metadata
        from local_shell_mcp.webui.provider_plugins.runtime import open_entry
        source = {'npm': '@ai-sdk/openai', 'api': 'https://api.openai.com/v1',
                  'models': {'coder': {'id': 'coder', 'limit': {'context': 128000}}}}
        with patch('local_shell_mcp.webui.model_metadata.plugin_provider_sources',
                   new=AsyncMock(return_value={'openai': source})) as get:
            async with open_entry(FIXTURE.with_name('auth-only.mjs')) as (host, catalog):
                get.assert_awaited_once_with(['openai'])
                self.assertEqual(catalog[0]['models'][0]['id'], 'coder')
                auth = {'type': 'oauth', 'access': 'fixture-access', 'refresh': 'fixture-refresh',
                        'expires': 4102444800000}
                discovered = await host.call('discover', {'provider': 'openai', 'auth': auth})
                self.assertEqual(model_channel_metadata(discovered['models'][0])['base_url'],
                                 'https://account.example.invalid/v1')

    async def test_unapproved_plugin_rejected(self):
        from local_shell_mcp.webui.provider_plugins.runtime import PluginError, open_plugin
        with self.assertRaises(PluginError):
            async with open_plugin('not-approved'):
                self.fail('unapproved entry executed')
