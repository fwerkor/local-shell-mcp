"""Offline lifecycle and failure contracts for installed provider plugins."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from local_shell_mcp.webui.provider_plugins import (
    accounts,
    flows,
    model_channel_metadata,
    packages,
    runtime,
)


@pytest.fixture
def plugin_state(tmp_path, monkeypatch):
    monkeypatch.setattr(packages, 'root', lambda: tmp_path)
    monkeypatch.delenv('LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST', raising=False)
    monkeypatch.delenv('LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN', raising=False)
    return tmp_path


@pytest.mark.parametrize('source', [None, '', '-package', './missing.mjs', 'x' * 2049, 'http://example.org/plugin', '/missing.mjs'])
def test_invalid_install_sources(source):
    with pytest.raises(ValueError):
        packages._source(source)


def test_supported_sources_and_metadata(plugin_state):
    local = plugin_state / 'plugin.mjs'
    local.touch()
    assert packages._source(str(local)) == (str(local), True)
    assert packages._source('@scope/plugin@1.2.3') == ('@scope/plugin@1.2.3', False)
    assert packages._source('git+https://example.org/org/plugin.git#main')[1] is False
    model = {'id': 'local', 'npm': '@ai-sdk/openai-compatible', 'api': 'http://localhost:8000/v1'}
    assert model_channel_metadata(model)['wire_model'] == 'local'
    for changes in ({'api': None}, {'api': 'https://example.org/invalid path'}, {'id': ''}, {'apiId': 42}):
        with pytest.raises(ValueError):
            model_channel_metadata({**model, **changes})


async def test_command_checks_exit_status_and_timeout(plugin_state):
    await packages._command(sys.executable, '-c', 'pass', cwd=plugin_state)
    with pytest.raises(ValueError, match='installation failed'):
        await packages._command(sys.executable, '-c', 'raise SystemExit(1)', cwd=plugin_state)
    with pytest.raises(TimeoutError):
        await packages._command(sys.executable, '-c', 'import time; time.sleep(10)', cwd=plugin_state, timeout=0.1)


async def test_bun_installation_checks_actual_runtime(plugin_state, monkeypatch):
    monkeypatch.setattr(packages.shutil, 'which', lambda name: None)
    with pytest.raises(ValueError, match='Bun or npm'):
        await packages.ensure_bun()
    monkeypatch.setattr(packages.shutil, 'which', lambda name: 'npm' if name == 'npm' else None)
    command = AsyncMock()
    monkeypatch.setattr(packages, '_command', command)
    with pytest.raises(ValueError, match='Bun installation failed'):
        await packages.ensure_bun()
    command.assert_awaited_once_with(
        'npm', 'install', '--prefix', str(plugin_state / 'runtime'),
        '--no-audit', '--no-fund', 'bun@1.3.14', cwd=plugin_state / 'runtime',
    )
    assert json.loads((plugin_state / 'runtime/package.json').read_text()) == {'private': True}
    binary = plugin_state / 'runtime/node_modules/.bin' / ('bun.exe' if sys.platform == 'win32' else 'bun')
    binary.parent.mkdir(parents=True)
    binary.touch()
    assert await packages.ensure_bun() == str(binary)


async def test_registry_install_update_failure_and_cleanup(plugin_state, monkeypatch):
    monkeypatch.setenv('LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN', 'fixture-bun')

    async def install_command(*args, cwd, **kwargs):
        assert args[-1] == 'fixture-plugin'
        (cwd / 'package.json').write_text(json.dumps({'dependencies': {'fixture-plugin': '1.0'}}))

    @asynccontextmanager
    async def open_entry(entry, timeout, **kwargs):
        assert entry.is_file()
        assert 'fixture-plugin' in entry.read_text()
        yield None, [{'id': 'fixture'}]

    monkeypatch.setattr(packages, '_command', install_command)
    monkeypatch.setattr(runtime, 'open_entry', open_entry)
    identity = await packages.install('fixture-plugin')
    old = packages.installed()[identity]
    with pytest.raises(ValueError, match='already installed'):
        await packages.install('fixture-plugin')
    with pytest.raises(ValueError, match='Unknown installed'):
        await packages.install('fixture-plugin', plugin_id='wrong')
    assert await packages.install('fixture-plugin', plugin_id=identity) == identity
    updated = packages.installed()[identity]
    assert updated['directory'] != old['directory']
    assert packages.entries()[identity] == Path(updated['entry'])
    active = plugin_state / 'storage' / hashlib.sha256(identity.encode()).hexdigest()
    orphan = plugin_state / 'storage' / ('a' * 64)
    active.mkdir(parents=True)
    orphan.mkdir()
    packages.cleanup()
    assert active.exists() and not orphan.exists()
    assert not Path(old['directory']).exists() and Path(updated['directory']).exists()

    async def bad_install(*args, cwd, **kwargs):
        (cwd / 'package.json').write_text('{}')

    monkeypatch.setattr(packages, '_command', bad_install)
    with pytest.raises(ValueError, match='identify installed package'):
        await packages.install('fixture-plugin', plugin_id=identity)
    assert packages.installed()[identity] == updated
    assert list(plugin_state.glob('package-*')) == [Path(updated['directory'])]
    await packages.remove(identity)
    with pytest.raises(ValueError, match='Unknown installed'):
        await packages.remove(identity)
    packages.cleanup()
    assert not active.exists() and not Path(updated['directory']).exists()


@pytest.mark.parametrize('auth', [None, {'type': 'unknown'}, {'type': 'api', 'key': ''},
                                  {'type': 'oauth', 'access': '', 'refresh': '', 'expires': 0},
                                  {'type': 'oauth', 'access': 'a', 'refresh': 'r', 'expires': True}])
def test_invalid_credentials(auth):
    with pytest.raises(ValueError, match='Invalid plugin credentials'):
        accounts.validate_auth(auth)


def test_legacy_credentials_and_channel_lock():
    auth = {'type': 'api', 'key': 'fixture'}
    assert accounts.unseal({'auth': auth}) == auth
    lock = accounts.channel_lock('fixture')
    assert accounts.channel_lock('fixture') is lock


@pytest.mark.parametrize('manifest', [[], {'': '/missing'}, {'test': 42}, {'test': 'relative.mjs'}])
def test_invalid_development_manifest(plugin_state, monkeypatch, manifest):
    path = plugin_state / 'manifest.json'
    path.write_text(json.dumps(manifest))
    monkeypatch.setenv('LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST', str(path))
    with pytest.raises(ValueError):
        runtime.registry()


async def test_flow_errors_and_cancellation(monkeypatch):
    @asynccontextmanager
    async def unavailable(*args):
        raise ValueError('fixture failure')
        yield  # pragma: no cover

    monkeypatch.setattr(flows, 'open_plugin', unavailable)
    with pytest.raises(ValueError, match='could not start'):
        await flows.start('fixture', {}, lambda *_: 'unused')
    with pytest.raises(ValueError, match='expired'):
        flows.status('missing')
    loop = asyncio.get_running_loop()
    flow = flows.Flow(float('inf'), loop.create_future(), loop.create_future(), descriptor={'method': 'code'})
    monkeypatch.setattr(flows, '_flows', {'pending': flow})
    monkeypatch.setattr(flows, '_MAX_FLOWS', 1)
    with pytest.raises(ValueError, match='Too many pending'):
        await flows.start('fixture', {}, lambda *_: 'unused')
    with pytest.raises(ValueError, match='Invalid authorization code'):
        flows.submit('pending', ' ')
    flows.submit('pending', ' code ')
    assert flow.code.result() == 'code'
    with pytest.raises(ValueError, match='not waiting'):
        flows.submit('pending', 'code')
    flow.expires = 0
    with pytest.raises(ValueError, match='expired'):
        flows.get('pending')
    await flows.shutdown()


@pytest.mark.parametrize("stage", ["callback", "discovery", "save"])
async def test_flow_failure_reports_stage_without_secrets(monkeypatch, caplog, stage):
    class Host:
        async def call(self, method, params):
            if method == "authorize":
                return {"method": "code"}
            if (stage, method) in {("callback", "callback"), ("discovery", "discover")}:
                raise ValueError("private-test-credential")
            return {}

    @asynccontextmanager
    async def plugin(*args):
        yield Host(), []

    def save(*args):
        raise ValueError("private-test-credential")

    monkeypatch.setattr(flows, "_flows", {})
    monkeypatch.setattr(flows, "open_plugin", plugin)
    result = await flows.start("fixture", {"provider": "fixture"}, save)
    identity = result["flow"]
    flow = flows.get(identity)
    flows.submit(identity, "private-test-code")
    await flow.task
    expected = {"state": "failed", "name": None, "error": stage}
    assert flows.status(identity) == expected
    assert flows.status(identity) == expected  # A lost poll response is retryable.
    assert flow.code.result() is None
    assert "private-test" not in caplog.text
    await flows.shutdown()


@pytest.mark.parametrize('raw', [b'', b'not json', b'{"id":2,"result":{}}', b'{"id":1,"event":"auth","auth":{}}'])
async def test_runtime_rejects_bad_frames(raw):
    process = runtime.Process(SimpleNamespace(stdout=SimpleNamespace(readline=AsyncMock(return_value=raw))), 1)
    process.id = 1
    with pytest.raises(runtime.PluginError):
        await process.receive()


@pytest.fixture
def account_repo(plugin_state, monkeypatch):
    from local_shell_mcp.sqlite_store import SQLiteDatabase
    from local_shell_mcp.webui.storage import WorkspaceRepository

    repo = WorkspaceRepository(SQLiteDatabase(plugin_state / 'db'))
    monkeypatch.setattr(accounts, '_repo', lambda: repo)
    return repo


def test_credential_rotation_is_atomic(account_repo):
    name = 'Fixture'
    key = accounts._CHANNEL_PREFIX + name
    auth = {'type': 'api', 'key': 'old-fixture-key'}
    updated = {'type': 'api', 'key': 'new-fixture-key'}
    binding = {'identity': 'generation-1', 'plugin': 'fixture', 'provider': 'fixture', 'auth': auth}
    with pytest.raises(ValueError, match='no longer exists'):
        accounts.load(name)
    with pytest.raises(ValueError, match='no longer exists'):
        accounts.save_auth(name, binding.copy(), updated)
    with pytest.raises(ValueError, match='unavailable'):
        accounts.unseal({'credentials': 'invalid-fixture'})
    account_repo.save_setting(accounts._OWNER, key, {'provider_plugin': binding})
    with pytest.raises(ValueError, match='channel changed'):
        accounts.save_auth(name, {**binding, 'identity': 'stale'}, updated)
    stale = binding.copy()
    accounts.save_auth(name, binding, updated)
    assert 'auth' not in binding
    assert accounts.unseal(binding) == updated
    assert accounts.load(name)['provider_plugin'] == binding
    with pytest.raises(ValueError, match='credentials changed'):
        accounts.save_auth(name, stale, auth)
    assert accounts.unseal(accounts.load(name)['provider_plugin']) == updated


async def test_open_account_rejects_stale_snapshot_and_persists_refresh(account_repo, monkeypatch):
    name = 'Fixture'
    auth = {'type': 'api', 'key': 'fixture'}
    binding = {'identity': 'generation-1', 'plugin': 'fixture', 'provider': 'fixture', 'auth': auth}
    account_repo.save_setting(accounts._OWNER, accounts._CHANNEL_PREFIX + name, {'provider_plugin': binding})
    host = SimpleNamespace()

    @asynccontextmanager
    async def open_plugin(plugin, timeout):
        assert plugin == 'fixture'
        yield host, []

    monkeypatch.setattr(runtime, 'open_plugin', open_plugin)
    with pytest.raises(ValueError, match='channel changed'):
        async with accounts.open_account(name, expected={**binding, 'identity': 'stale'}):
            pytest.fail('stale snapshot accepted')
    lock = accounts.channel_lock(name)
    assert not lock.locked()
    async with accounts.open_account(name, expected=binding) as (opened, _, _, original):
        assert original == auth and opened is host and lock.locked()
        host.on_auth({'type': 'api', 'key': 'rotated-fixture'})
        host.release_account_lock()
        assert not lock.locked()
    assert accounts.unseal(accounts.load(name)['provider_plugin'])['key'] == 'rotated-fixture'


async def test_runtime_start_and_stream_error_contracts(plugin_state, monkeypatch):
    monkeypatch.setattr(packages, 'bun_path', lambda: None)
    with pytest.raises(runtime.PluginError, match='require Bun'):
        async with runtime.open_entry(plugin_state / 'missing.mjs'):
            pytest.fail('runtime started without Bun')
    monkeypatch.setattr(packages, 'bun_path', lambda: str(plugin_state / 'missing-bun'))
    with pytest.raises(runtime.PluginError, match='Could not start'):
        async with runtime.open_entry(plugin_state / 'missing.mjs'):
            pytest.fail('missing executable started')
    process = runtime.Process(SimpleNamespace(stdin=SimpleNamespace(write=lambda _: None, drain=AsyncMock(side_effect=OSError))), 1)
    with pytest.raises(runtime.PluginError, match='request failed'):
        await process.send('init', {})
    process.send = AsyncMock()
    process.receive = AsyncMock(return_value={'id': 1, 'event': 'head'})
    with pytest.raises(runtime.PluginError, match='Invalid provider plugin response'):
        await process.call('init', {})
    for frame in ({'event': 'unknown'}, {'event': 'chunk', 'data': 'invalid base64!'}):
        host = SimpleNamespace(receive=AsyncMock(return_value=frame))
        context = SimpleNamespace(__aexit__=AsyncMock())
        stream = runtime.PluginStream(host, context)
        import httpx

        with pytest.raises(httpx.ReadError):
            async for _ in stream:
                pytest.fail('invalid stream emitted data')
        await stream.aclose()
        context.__aexit__.assert_awaited_once()


@pytest.mark.parametrize('code,expected,retry', [
    ('network', 'network', True), ('timeout', 'timeout', True), ('validation', 'validation', False),
    ('fetch', 'fetch', False), ('loader', 'loader', False), ('private-fixture', 'operation', False),
    (['private-fixture'], 'operation', False), (None, 'operation', False), ('pipe', 'operation', False),
])
async def test_rpc_failure_is_classified_once_without_plugin_text(code, expected, retry, caplog):
    from local_shell_mcp.webui.agent_runtime import _retryable_model_error
    from local_shell_mcp.webui.error_diagnostics import generation_failure

    frame = {'id': 0, 'error': {'code': code, 'message': 'private-fixture', 'path': ['private-fixture']}}
    stdout = SimpleNamespace(readline=AsyncMock(return_value=json.dumps(frame).encode()))
    with pytest.raises(runtime.PluginError) as caught:
        await runtime.Process(SimpleNamespace(stdout=stdout), 1).receive()
    error = caught.value
    assert error.code == expected and error.__cause__ is None
    assert _retryable_model_error(error) is retry
    report = generation_failure(error, 'run')
    assert 'plugin code: ' + expected in report and 'code=' + expected in caplog.text
    assert 'private-fixture' not in report + caplog.text
    assert 'unexpected generation error' not in report


@pytest.mark.parametrize('failure,code', [(TimeoutError, 'timeout'), (OSError, 'pipe')])
async def test_rpc_read_failure_is_transient(failure, code):
    stdout = SimpleNamespace(readline=AsyncMock(side_effect=failure))
    with pytest.raises(runtime.PluginError) as caught:
        await runtime.Process(SimpleNamespace(stdout=stdout), 1).receive()
    assert caught.value.code == code and caught.value.retryable
