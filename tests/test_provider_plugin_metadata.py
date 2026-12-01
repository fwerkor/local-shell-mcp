"""Exercise the real JavaScript metadata adapter against an offline fixture."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / 'src/local_shell_mcp/webui/provider_plugins/host.mjs'
FIXTURE = ROOT / 'tests/fixtures/provider_plugins/acme.mjs'
RUNTIME = shutil.which('bun') or shutil.which('node')


@unittest.skipUnless(RUNTIME, 'requires Bun or Node')
class ProviderPluginMetadataTest(unittest.TestCase):
    def rpc(self, *requests):
        messages = [{'id': 0, 'method': 'init', 'params': {'entry': str(FIXTURE)}}]
        messages.extend({'id': i, 'method': method, 'params': params}
                        for i, (method, params) in enumerate(requests, 1))
        result = subprocess.run([RUNTIME, str(HOST)], input=''.join(json.dumps(msg) + '\n' for msg in messages),
                                text=True, capture_output=True, check=True, timeout=10)
        frames = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([frame['id'] for frame in frames], list(range(len(messages))))
        return frames

    def test_metadata(self):
        frame, = self.rpc()
        provider, = frame['result']
        self.assertEqual(provider['id'], 'acme')
        self.assertEqual([m['type'] for m in provider['methods']], ['api', 'oauth'])
        model, = provider['models']
        self.assertEqual((model['id'], model['context'], model['output']), ('coder', 200000, 32000))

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
