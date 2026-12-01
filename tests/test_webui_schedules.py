"""Scheduled chat state, cadence, claim and ownership regression tests."""
from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui import schedule_routes
from local_shell_mcp.webui.agents import AgentRepository
from local_shell_mcp.webui.storage import WorkspaceRepository


@pytest.fixture
def state(tmp_path, monkeypatch):
    from local_shell_mcp.settings import get_settings

    monkeypatch.setenv('LOCAL_SHELL_MCP_AUTH_MODE', 'none')
    monkeypatch.setenv('LOCAL_SHELL_MCP_WORKSPACE_ROOT', str(tmp_path))
    monkeypatch.setenv('LOCAL_SHELL_MCP_STATE_DIR', str(tmp_path / '.local-shell-mcp'))
    get_settings.cache_clear()
    db = SQLiteDatabase(tmp_path)
    repo = WorkspaceRepository(db)
    monkeypatch.setattr(schedule_routes, '_repo', lambda: repo)
    monkeypatch.setattr(schedule_routes, '_owner',
                        lambda request: request.headers.get('x-owner', 'alice'))
    agent = AgentRepository(db).create('alice', {
        'name': 'Timer', 'provider': 'openAI', 'model': 'mock-model',
    })
    app = Starlette(routes=schedule_routes.schedule_routes())
    yield app, repo, agent
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_schedule_create_retry_update_delete_and_owner(state, monkeypatch):
    app, repo, agent = state
    payload = {
        'name': 'Daily digest', 'prompt': 'Summarize this morning.',
        'agent_id': agent['id'], 'cadence': {'frequency': 'daily', 'hour': 9, 'minute': 0},
        'timezone': 'Asia/Singapore', 'target': 'new',
        'clientRequestId': 'test-create-1',
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        result = await c.post('/api/schedules', json=payload)
        assert result.status_code == 201, result.text
        schedule = result.json()
        sid = schedule['id']
        assert schedule['nextRunAt'] and schedule['configRevision'] == 0
        retry = await c.post('/api/schedules', json=payload)
        assert retry.json()['id'] == sid
        assert len((await c.get('/api/schedules')).json()['schedules']) == 1
        assert (await c.get('/api/schedules', headers={'x-owner': 'bob'})).json()['schedules'] == []
        assert (await c.patch('/api/schedules/' + sid, headers={'x-owner': 'bob'},
                              json={'name': 'other'})).status_code == 404
        assert (await c.patch('/api/schedules/' + sid, json={
            'expectedConfigRevision': 3, 'name': 'Wrong revision'})).status_code == 409
        changed = await c.patch('/api/schedules/' + sid, json={
            'expectedConfigRevision': 0, 'name': 'New digest',
        })
        assert changed.status_code == 200 and changed.json()['configRevision'] == 1

        async def simulated_dispatch(occurrence, database):
            occurrence_id, owner, _sid, _config, _due = occurrence
            schedule_routes._settle(database, occurrence_id, 'started',
                                    conversation_id='test-conversation', run_id='test-run')
        monkeypatch.setattr(schedule_routes, '_dispatch', simulated_dispatch)
        started = await c.post('/api/schedules/' + sid + '/run')
        assert started.status_code == 200 and started.json()['conversationId'] == 'test-conversation'
        assert (await c.post('/api/schedules/' + sid + '/run')).status_code == 409
        assert len((await c.get('/api/schedules/' + sid)).json()['inFlight']) == 1
        assert (await c.delete('/api/schedules/' + sid)).status_code == 200
        assert (await c.get('/api/schedules/' + sid)).status_code == 404


def test_cadences_and_restart_persistence(state):
    _, repo, agent = state
    assert schedule_routes.next_run({'frequency': 'cron', 'expression': '*/15 * * * *'},
                                    'UTC', after_ms=1795426200000) > 1795426200000
    with pytest.raises(HTTPException):
        schedule_routes.next_run({'frequency': 'cron', 'expression': 'not cron'},
                                 'UTC', after_ms=1795426200000)
    assert schedule_routes.next_run({'frequency': 'weekdays', 'hour': 9, 'minute': 0},
                                    'Asia/Singapore', after_ms=1795426200000) > 1795426200000
    assert SQLiteDatabase(repo.database.root).path == repo.database.path


@pytest.mark.asyncio
async def test_schedule_dispatch_creates_real_generation_and_settles(state, monkeypatch):
    from local_shell_mcp.webui import generation_routes
    from local_shell_mcp.webui.generations import GenerationStore
    from local_shell_mcp.webui.providers import ProviderConfig

    app, repo, agent = state
    store = GenerationStore(repo.database)
    monkeypatch.setattr(generation_routes, '_generation_store', lambda: store)
    import local_shell_mcp.webui.providers as providers
    monkeypatch.setattr(providers, 'provider_config',
                        lambda *args, **kwargs: ProviderConfig('openai', 'mock-model', 'http://mock', ''))
    dispatched = []

    async def fake_start(owner, generation, profile, selected_agent, **kwargs):
        dispatched.append((owner, generation, profile, selected_agent, kwargs))
        return True

    monkeypatch.setattr(generation_routes, '_start_task', fake_start)
    payload = {
        'name': 'Scheduled task', 'prompt': 'Generate a digest.',
        'agent_id': agent['id'], 'cadence': {'frequency': 'hourly', 'hour': 0, 'minute': 5},
        'timezone': 'Asia/Singapore', 'clientRequestId': 'schedule-real-1',
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        created = (await c.post('/api/schedules', json=payload)).json()
        started = await c.post('/api/schedules/' + created['id'] + '/run')
        assert started.status_code == 200, started.text
        assert len(dispatched) == 1
        owner, generation, _, _, kwargs = dispatched[0]
        from local_shell_mcp.oauth import ALL_OAUTH_SCOPES
        assert owner == 'alice' and kwargs['granted_scopes'] == frozenset(ALL_OAUTH_SCOPES)
        assert kwargs['mcp_enabled'] and kwargs['ask_user_enabled']
        assert kwargs['native_file_tools'] and kwargs['write_tools']
        assert repo.conversation('alice', generation.conversation_id)['title'] == 'New chat'
        # Claim retry does not execute the model twice.
        assert (await c.post('/api/schedules/' + created['id'] + '/run')).status_code == 409
        store.finish('alice', generation.run_id, status='complete', text='Digest')
        schedule_routes._refresh(repo.database)
        final = (await c.get('/api/schedules/' + created['id'])).json()
        assert final['runCount'] == 1 and final['failureCount'] == 0
        assert final['lastRun']['status'] == 'success'
        assert final['inFlight'] == []


def test_crashed_claim_is_recoverable_once(state):
    app, repo, agent = state
    import time

    from local_shell_mcp.webui.storage import _json, _now
    schedule_id = 'recover-schedule'
    occurrence_id = 'recover-once'
    config = {
        'name': 'Recovery', 'prompt': 'Hello', 'agent_id': agent['id'],
        'cadence': {'frequency': 'daily', 'hour': 12, 'minute': 0},
        'timezone': 'UTC',
    }
    timestamp = _now() - 200_000_000
    with repo.database.connect() as db:
        db.execute('INSERT INTO webui_schedules '
                   '(id,owner,request_id,config,enabled,next_run,created_at,updated_at) '
                   'VALUES(?,?,?,?,?,?,?,?)',
                   (schedule_id, 'alice', schedule_id, _json(config), 1,
                    int(time.time() * 1000), timestamp, timestamp))
        db.execute('INSERT INTO webui_schedule_runs '
                   '(id,owner,schedule_id,due_at,status,created_at,updated_at) '
                   "VALUES(?,?,?,?,?,?,?)",
                   (occurrence_id, 'alice', schedule_id, int(time.time() * 1000),
                    'claimed', timestamp, timestamp))
    recovered = schedule_routes._recover_claimed(repo.database)
    assert len(recovered) == 1 and recovered[0][0] == occurrence_id
    assert schedule_routes._recover_claimed(repo.database) == []


def test_schedule_cadence_validation_and_calendar_matches():
    from datetime import datetime

    from local_shell_mcp.webui.schedule_routes import _cron_field, _matches, _parse_cadence, _zone

    assert _cron_field('0,15-45/15', 0, 59) == {0, 15, 30, 45}
    assert _cron_field('0,7', 0, 7, weekday=True) == {0}
    assert _cron_field('*/20', 0, 59) == {0, 20, 40}
    for expression in ('*//2', '*/0', '99', '5-3', '1-6/99', ','):
        with pytest.raises((ValueError, TypeError)):
            _cron_field(expression, 0, 59)
    with pytest.raises(HTTPException):
        _zone('Mars/Alpha')
    with pytest.raises(HTTPException):
        _zone(99)
    for invalid in (
        [], {}, {'frequency': 'unknown'},
        {'frequency': 'daily', 'hour': 25, 'minute': 0},
        {'frequency': 'hourly', 'hour': 0, 'minute': None},
        {'frequency': 'weekly', 'hour': 9, 'minute': 0, 'daysOfWeek': []},
        {'frequency': 'weekly', 'hour': 9, 'minute': 0, 'daysOfWeek': ['Monday']},
        {'frequency': 'cron', 'expression': 42},
        {'frequency': 'cron', 'expression': '* * *'},
        {'frequency': 'cron', 'expression': '*/0 * * * *'},
        {'frequency': 'cron', 'expression': '* * * * 9'},
    ):
        with pytest.raises(HTTPException):
            _parse_cadence(invalid)
    monday = datetime(2026, 11, 23, 9, 0)
    sunday = datetime(2026, 11, 22, 9, 0)
    assert _matches(monday, _parse_cadence({
        'frequency': 'daily', 'hour': 9, 'minute': 0}))
    assert not _matches(sunday, _parse_cadence({
        'frequency': 'weekdays', 'hour': 9, 'minute': 0}))
    assert _matches(monday, _parse_cadence({
        'frequency': 'weekly', 'hour': 9, 'minute': 0, 'daysOfWeek': [1]}))
    assert not _matches(sunday, _parse_cadence({
        'frequency': 'weekly', 'hour': 9, 'minute': 0, 'daysOfWeek': [1]}))
    assert _matches(monday, _parse_cadence({
        'frequency': 'cron', 'expression': '0 9 * 11 1'}))
    assert _matches(monday, _parse_cadence({
        'frequency': 'cron', 'expression': '0 9 23 11 *'}))
    assert _matches(monday, _parse_cadence({
        'frequency': 'cron', 'expression': '0 9 24 11 1'}))
    assert not _matches(monday, _parse_cadence({
        'frequency': 'cron', 'expression': '0 8 * * *'}))


@pytest.mark.asyncio
async def test_schedule_rejects_invalid_create_update_and_origin(state):
    app, repo, agent = state
    valid = {
        'name': 'Daily test', 'prompt': 'Prompt', 'agent_id': agent['id'],
        'cadence': {'frequency': 'daily', 'hour': 9, 'minute': 0},
        'timezone': 'UTC', 'clientRequestId': 'invalid-test-id',
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        invalid = [
            ({'name': ''}, 400), ({'prompt': None}, 400),
            ({'name': 'n' * 257}, 400),
            ({'agent_id': 'missing'}, 404),
            ({'clientRequestId': ''}, 400),
            ({'clientRequestId': 3}, 400),
            ({'enabled': 1}, 400),
            ({'target': 'existing'}, 400),
            ({'file_ids': ['x'] * 11}, 400),
            ({'file_ids': [3]}, 400),
            ({'chatProjectId': 'unknown'}, 404),
            ({'timezone': 'unknown/timezone'}, 400),
            ({'cadence': {'frequency': 'cron', 'expression': 'bad'}}, 400),
        ]
        for patch, status in invalid:
            request = await c.post('/api/schedules', json={**valid, **patch})
            assert request.status_code == status, (patch, request.text)
        assert (await c.post('/api/schedules', json={},
                             headers={'origin': 'https://malicious.example'})).status_code == 403
        assert (await c.post('/api/schedules', json={})).status_code == 400
        created = await c.post('/api/schedules', json={**valid, 'enabled': False})
        assert created.status_code == 201
        sid = created.json()['id']
        assert not created.json()['enabled'] and created.json()['nextRunAt'] is None
        assert (await c.patch('/api/schedules/' + sid,
                              json={'agent_id': 'missing'})).status_code == 404
        assert (await c.patch('/api/schedules/' + sid,
                              json={'enabled': 'yes'})).status_code == 400
        enabled = await c.patch('/api/schedules/' + sid,
                                json={'enabled': True, 'expectedConfigRevision': 0})
        assert enabled.status_code == 200
        assert enabled.json()['nextRunAt']
        assert (await c.get('/api/schedules/not-found')).status_code == 404
        assert (await c.post('/api/schedules/not-found/run')).status_code == 404


@pytest.mark.asyncio
async def test_schedule_creation_has_no_count_quota(state):
    app, _, agent = state
    payload = {
        'name': 'Scheduled task', 'prompt': 'Prompt', 'agent_id': agent['id'],
        'cadence': {'frequency': 'daily', 'hour': 9, 'minute': 0},
        'timezone': 'UTC',
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        for index in range(30):
            created = await c.post('/api/schedules', json={
                **payload, 'clientRequestId': f'unlimited-{index}', 'enabled': index % 2 == 0,
            })
            assert created.status_code == 201, created.text
        listing = (await c.get('/api/schedules')).json()
        assert len(listing['schedules']) == 30
        assert 'maxPerUser' not in listing['limits']
        assert len([item for item in listing['schedules'] if item['enabled']]) == 15


def test_due_claim_terminal_settlement_and_disabled_recovery(state):
    import time

    from local_shell_mcp.webui.storage import _json, _now

    _, repo, agent = state
    config = {'name': 'Due', 'prompt': 'Prompt', 'agent_id': agent['id'],
              'cadence': {'frequency': 'hourly', 'hour': 0, 'minute': 0},
              'timezone': 'UTC'}
    ts = _now()
    with repo.database.connect() as db:
        db.execute('INSERT INTO webui_schedules '
                   '(id,owner,request_id,config,enabled,next_run,created_at,updated_at) '
                   'VALUES(?,?,?,?,?,?,?,?)',
                   ('due', 'alice', 'due', _json(config), 1,
                    int(time.time() * 1000) - 1000, ts, ts))
    claimed = schedule_routes._claim_due(repo.database)
    assert len(claimed) == 1
    assert schedule_routes._claim_due(repo.database) == []
    assert schedule_routes._claim_due(repo.database, manual=True) == []
    occurrence_id = claimed[0][0]
    schedule_routes._settle(repo.database, occurrence_id, 'error', error='bad_model')
    schedule_routes._settle(repo.database, occurrence_id, 'success')
    with repo.database.connect() as db:
        record = db.execute('SELECT * FROM webui_schedules WHERE id=?', ('due',)).fetchone()
        assert record['run_count'] == 1 and record['failure_count'] == 1
        db.execute('UPDATE webui_schedule_runs SET status=?,updated_at=? WHERE id=?',
                   ('claimed', ts - 200_000_000, occurrence_id))
        db.execute('UPDATE webui_schedules SET enabled=0 WHERE id=?', ('due',))
    assert schedule_routes._recover_claimed(repo.database) == []
    with repo.database.connect() as db:
        recovered = db.execute('SELECT status FROM webui_schedule_runs WHERE id=?',
                               (occurrence_id,)).fetchone()
        assert recovered['status'] == 'interrupted'


@pytest.mark.asyncio
async def test_schedule_worker_start_stop_and_dispatch_rejection(state, monkeypatch):
    import asyncio

    _, repo, agent = state
    await schedule_routes.start_schedule_worker(repo.database)
    await asyncio.sleep(0.03)
    await schedule_routes.start_schedule_worker(repo.database)  # idempotent lifecycle
    await schedule_routes.shutdown_schedule_worker()

    # These preflight failures must not start the provider or a native tool.
    await schedule_routes._dispatch(
        ('missing-agent', 'alice', 'missing', {
            'agent_id': 'does-not-exist', 'prompt': 'Prompt',
        }, 0), repo.database,
    )
    await schedule_routes._dispatch(
        ('missing-project', 'alice', 'missing', {
            'agent_id': agent['id'], 'prompt': 'Prompt', 'chatProjectId': 'deleted',
        }, 0), repo.database,
    )
    assert schedule_routes._WORKER is None


@pytest.mark.parametrize('delay', [-1, 1.5, True, None, 525601])
def test_continuous_rejects_invalid_delay(delay):
    with pytest.raises(HTTPException):
        schedule_routes._validate_cadence_interval(
            {'frequency': 'continuous', 'delayMinutes': delay})


@pytest.mark.asyncio
@pytest.mark.parametrize('delay', [0, 3])
async def test_continuous_rearms_from_persisted_completion(state, monkeypatch, delay):
    from local_shell_mcp.webui import generation_routes, providers
    from local_shell_mcp.webui.generations import GenerationStore
    from local_shell_mcp.webui.providers import ProviderConfig

    app, repo, agent = state
    store = GenerationStore(repo.database)
    monkeypatch.setattr(generation_routes, '_generation_store', lambda: store)
    monkeypatch.setattr(providers, 'provider_config',
                        lambda *args, **kwargs: ProviderConfig('openai', 'mock-model', 'http://mock', ''))
    dispatched = []

    async def fake_start(owner, generation, *args, **kwargs):
        dispatched.append(generation)
        return True

    monkeypatch.setattr(generation_routes, '_start_task', fake_start)
    payload = {
        'name': 'Continuous', 'prompt': 'Continue', 'agent_id': agent['id'],
        'cadence': {'frequency': 'continuous', 'delayMinutes': delay},
        'timezone': 'UTC', 'clientRequestId': 'continuous',
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        created = await c.post('/api/schedules', json=payload)
        assert created.status_code == 201, created.text
        sid = created.json()['id']
        claims = schedule_routes._claim_due(repo.database)
        assert len(claims) == 1
        await schedule_routes._dispatch(claims[0], repo.database)
        assert schedule_routes._claim_due(repo.database) == []
        assert (await c.get('/api/schedules/' + sid)).json()['nextRunAt'] is None
        generation = dispatched[0]
        store.finish('alice', generation.run_id, status='complete', text='Done')
        with repo.database.connect() as db:
            finished = db.execute('SELECT terminal_at FROM runs WHERE id=?',
                                  (generation.run_id,)).fetchone()[0] // 1000
            # Artifact edits update the run without changing model completion.
            db.execute('UPDATE runs SET updated_at=updated_at+300000000 WHERE id=?',
                       (generation.run_id,))
        # A fresh database instance simulates the scheduler observing completion
        # after a restart, long after the model actually finished.
        reopened = SQLiteDatabase(repo.database.root)
        schedule_routes._refresh(reopened)
        schedule_routes._refresh(reopened)
        expected = finished + delay * 60_000
        row = schedule_routes._find('alice', sid, reopened)
        assert row['next_run'] == expected and row['run_count'] == 1
        monkeypatch.setattr(schedule_routes.time, 'time', lambda: (expected - 1) / 1000)
        assert schedule_routes._claim_due(reopened) == []
        monkeypatch.setattr(schedule_routes.time, 'time', lambda: (expected + 1) / 1000)
        second = schedule_routes._claim_due(reopened)
        assert len(second) == 1 and second[0][0] != claims[0][0]
        assert schedule_routes._claim_due(reopened) == []

        # An active occurrence adopts a delay edit only upon completion.
        edited = await c.patch('/api/schedules/' + sid, json={
            'cadence': {'frequency': 'continuous', 'delayMinutes': 7},
        })
        assert edited.status_code == 200 and edited.json()['nextRunAt'] is None
        schedule_routes._settle(reopened, second[0][0], 'success')
        row = schedule_routes._find('alice', sid, reopened)
        with reopened.connect() as db:
            second_finished = db.execute(
                'SELECT updated_at FROM webui_schedule_runs WHERE id=?',
                (second[0][0],),
            ).fetchone()[0] // 1000
        assert row['next_run'] == second_finished + 7 * 60_000

        # Editing a waiting schedule anchors its new delay to the same completion.
        edited = await c.patch('/api/schedules/' + sid, json={
            'cadence': {'frequency': 'continuous', 'delayMinutes': 9},
        })
        assert edited.status_code == 200
        assert schedule_routes._find('alice', sid, reopened)['next_run'] == row['next_run'] + 120_000

        # Pausing an active task prevents it from rearming on completion.
        # Manual requests have an independent one-minute duplicate guard.
        with reopened.connect() as db:
            db.execute('UPDATE webui_schedule_runs SET created_at=0 WHERE schedule_id=?', (sid,))
        third = schedule_routes._claim_due(reopened, owner='alice', sid=sid, manual=True)
        assert len(third) == 1
        paused = await c.patch('/api/schedules/' + sid, json={'enabled': False})
        assert paused.status_code == 200
        schedule_routes._settle(reopened, third[0][0], 'success')
        assert schedule_routes._find('alice', sid, reopened)['next_run'] is None
        assert schedule_routes._claim_due(reopened) == []
        enabled = await c.patch('/api/schedules/' + sid, json={'enabled': True})
        assert enabled.status_code == 200
        assert len(schedule_routes._claim_due(reopened)) == 1


@pytest.mark.asyncio
async def test_continuous_failure_has_retry_floor(state):
    app, repo, agent = state
    payload = {
        'name': 'Continuous', 'prompt': 'Continue', 'agent_id': agent['id'],
        'cadence': {'frequency': 'continuous', 'delayMinutes': 0},
        'timezone': 'UTC', 'clientRequestId': 'continuous-failure',
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        created = await c.post('/api/schedules', json=payload)
        sid = created.json()['id']
        claim, = schedule_routes._claim_due(repo.database)
        before = schedule_routes._now() // 1000
        schedule_routes._settle(repo.database, claim[0], 'error', error='test failure')
        row = schedule_routes._find('alice', sid, repo.database)
        assert row['failure_count'] == 1
        assert row['next_run'] >= before + 300_000
        assert schedule_routes._claim_due(repo.database) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['new', 'reuse', 'existing'])
async def test_schedule_conversation_targets(state, monkeypatch, target):
    import time

    from local_shell_mcp.webui import generation_routes, providers
    from local_shell_mcp.webui.generations import GenerationStore
    from local_shell_mcp.webui.providers import ProviderConfig

    app, repo, agent = state
    store = GenerationStore(repo.database)
    monkeypatch.setattr(generation_routes, '_generation_store', lambda: store)
    monkeypatch.setattr(providers, 'provider_config',
                        lambda *args, **kwargs: ProviderConfig('openai', 'mock-model', 'http://mock', ''))
    started = []

    async def start(owner, generation, *args, **kwargs):
        from local_shell_mcp.oauth import ALL_OAUTH_SCOPES
        assert kwargs['granted_scopes'] == frozenset(ALL_OAUTH_SCOPES)
        started.append(generation)
        return True

    monkeypatch.setattr(generation_routes, '_start_task', start)
    existing = repo.create_conversation('alice', {'title': 'Existing'})['conversationId']
    other = repo.create_conversation('bob', {'title': 'Private'})['conversationId']
    payload = {
        'name': 'Recurring', 'prompt': 'Continue', 'agent_id': agent['id'],
        'cadence': {'frequency': 'continuous', 'delayMinutes': 0},
        'timezone': 'UTC', 'target': target, 'clientRequestId': 'targets',
    }
    if target == 'existing':
        payload['targetConversationId'] = existing

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as client:
        if target == 'existing':
            denied = await client.post('/api/schedules', json={**payload, 'targetConversationId': other})
            assert denied.status_code == 404
            missing = await client.post('/api/schedules', json={**payload, 'targetConversationId': None})
            assert missing.status_code == 400
        created = await client.post('/api/schedules', json=payload)
        assert created.status_code == 201, created.text
        sid = created.json()['id']
        occurrence = schedule_routes._claim_due(repo.database)[0]
        await schedule_routes._dispatch(occurrence, repo.database)
        first = started[0]
        if target == 'existing':
            assert first.conversation_id == existing
        if target == 'reuse':
            bound = (await client.get('/api/schedules/' + sid)).json()
            assert bound['reuseConversationId'] == first.conversation_id
        assert not schedule_routes._claim_due(repo.database)
        store.finish('alice', first.run_id, status='complete', text='Done')
        schedule_routes._refresh(repo.database)
        # Restart the repository and edit unrelated fields. Binding must survive.
        db = SQLiteDatabase(repo.database.root)
        patched = await client.patch('/api/schedules/' + sid, json={'name': 'Renamed'})
        assert patched.status_code == 200
        if target != 'new':
            manual, _ = store.begin('alice', {'text': 'Human turn',
                                             'conversationId': first.conversation_id}, agent)
            assert not schedule_routes._claim_due(db)
            store.finish('alice', manual.run_id, status='complete', text='Human response')
        with db.connect() as conn:
            conn.execute('UPDATE webui_schedules SET next_run=? WHERE id=?',
                         (int(time.time() * 1000) - 1, sid))
        second = schedule_routes._claim_due(db)[0]
        await schedule_routes._dispatch(second, db)
        assert len(started) == 2
        if target == 'new':
            assert started[1].conversation_id != first.conversation_id
        else:
            assert started[1].conversation_id == first.conversation_id
            messages = repo.messages('alice', first.conversation_id)['messages']
            assert [m['text'] for m in messages] == [
                'Continue', 'Done', 'Human turn', 'Human response', 'Continue']
            assert messages[-1]['parentMessageId'] == messages[-2]['messageId']
        store.finish('alice', started[1].run_id, status='complete', text='Done again')
        schedule_routes._refresh(db)
        final = (await client.get('/api/schedules/' + sid)).json()
        assert final['runCount'] == 2 and final['failureCount'] == 0
        assert (await client.delete('/api/schedules/' + sid)).status_code == 200
        assert repo.conversation('alice', first.conversation_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize('mcp_enabled,agent_level,expected_level', [
    (True, 'read', 'read'), (False, 'read', 'read'),
    (True, 'write', 'write'), (False, 'none', 'none'), (False, 'inherit', 'read'),
])
async def test_scheduled_model_uses_live_tool_permissions(
    state, monkeypatch, mcp_enabled, agent_level, expected_level,
):
    import asyncio

    from local_shell_mcp.webui import generation_routes, nested_mcp, providers
    from local_shell_mcp.webui.generations import GenerationStore
    from local_shell_mcp.webui.providers import ModelToolCall, ProviderConfig

    app, repo, _ = state
    store = GenerationStore(repo.database)
    monkeypatch.setattr(generation_routes, '_database', lambda: repo.database)
    monkeypatch.setattr(providers, 'provider_config',
                        lambda *args, **kwargs: ProviderConfig('openai', 'mock-model', 'http://mock', ''))
    for module in ('routes', 'misc_routes', 'machine_permissions'):
        monkeypatch.setattr(f'local_shell_mcp.webui.{module}._repo', lambda: repo)
    monkeypatch.setattr('local_shell_mcp.webui.machine_permissions._registered_defaults',
                        lambda: {'local': 'write'})
    agent = AgentRepository(repo.database).create('alice', {
        'name': 'QQBot', 'provider': 'openAI', 'model': 'mock-model',
        'machine_default_permission': agent_level, 'machine_permissions': {}, 'mcp_servers': None,
    })
    cid = repo.create_conversation('alice', {'title': 'Existing chat'})['conversationId']
    repo.save_setting('alice', 'conversation.permissions.' + cid, {'mcp': mcp_enabled})
    # Ordinary chat denies access entirely. The scheduled Agent's explicit
    # policy takes precedence, or inherits global defaults only when requested.
    repo.save_setting('alice', 'agent.machine_policy.global', {'local': 'read'})
    repo.save_setting('alice', 'agent.machine_policy.conversation.' + cid, {'local': 'none'})
    repo.save_setting('alice', 'approval.mode', 'automatic')
    called = []
    model_tool_lists = []

    async def external(owner, conversation_id, name, arguments, *, scopes):
        assert owner == 'alice' and conversation_id == cid
        assert {'shell:read', 'shell:execute'}.issubset(scopes)
        called.append(name)
        return 'external-result'

    async def model(profile, history, *, tools, **kwargs):
        names = {tool['function']['name'] for tool in tools}
        model_tool_lists.append(names)
        assert ('file_read' in names) == (expected_level != 'none')
        assert ('run_shell' in names) == (expected_level == 'write')
        assert ('file_write' in names) == (expected_level == 'write')
        assert 'ask_user_question' in names
        count = sum(message.get('role') == 'tool' for message in history)
        if expected_level == 'write':
            if count == 0:
                yield ModelToolCall('write', 'file_write', {'path': 'scheduled-write.txt', 'content': 'ok'})
                return
            count -= 1
        mcp_names = {'mcp_tool_search', 'mcp_tool_inspect', 'mcp_tool_call'}
        if not mcp_enabled:
            assert not names.intersection(mcp_names)
            yield 'Done'
            return
        assert mcp_names.issubset(names)
        if count == 0:
            yield ModelToolCall('search', 'mcp_tool_search', {'query': 'echo'})
        elif count == 1:
            yield ModelToolCall('call', 'mcp_tool_call', {'name': 'test:echo', 'arguments': {}})
        else:
            assert 'external-result' in history[-1]['content']
            yield 'Done'

    monkeypatch.setattr(nested_mcp, '_invoke_registered', external)
    monkeypatch.setattr(generation_routes, 'stream_model_with_tools', model)
    payload = {'name': 'QQ', 'prompt': 'Start', 'agent_id': agent['id'],
               'cadence': {'frequency': 'continuous', 'delayMinutes': 0}, 'timezone': 'UTC',
               'target': 'existing', 'targetConversationId': cid, 'clientRequestId': 'live-tools'}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://test') as client:
            assert (await client.post('/api/schedules', json=payload)).status_code == 201
        occurrence, = schedule_routes._claim_due(repo.database)
        await schedule_routes._dispatch(occurrence, repo.database)
        tasks = list(generation_routes._TASKS.values())
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), 30)
        generation = store.latest('alice', cid)
        assert generation.status == 'complete', store.events('alice', generation.run_id)[-1]
        assert model_tool_lists
        from local_shell_mcp.settings import get_settings
        written = get_settings().workspace_root / 'scheduled-write.txt'
        if expected_level == 'write':
            assert written.read_text() == 'ok'
        else:
            assert not written.exists()
        assert called == (['mcp_tool_search', 'mcp_tool_call'] if mcp_enabled else [])
        with repo.database.connect() as db:
            assert db.execute("SELECT json_extract(state,'$.askUserEnabled') FROM runs WHERE id=?",
                              (generation.run_id,)).fetchone()[0] == 1
    finally:
        await generation_routes.shutdown_generations()


@pytest.mark.asyncio
async def test_schedule_scope_grant_is_durable_and_cannot_be_supplied_by_client(state, monkeypatch):
    from local_shell_mcp.settings import get_settings
    from local_shell_mcp.webui import generation_routes, providers
    from local_shell_mcp.webui.generations import GenerationStore
    from local_shell_mcp.webui.providers import ProviderConfig

    app, repo, agent = state
    monkeypatch.setenv('LOCAL_SHELL_MCP_AUTH_MODE', 'oauth')
    get_settings.cache_clear()
    monkeypatch.setattr(generation_routes, '_request_grant',
                        lambda request: (set(request.headers.get('x-scopes', '').split()), 1))
    store = GenerationStore(repo.database)
    monkeypatch.setattr(generation_routes, '_generation_store', lambda: store)
    monkeypatch.setattr(providers, 'provider_config',
                        lambda *args, **kwargs: ProviderConfig('openai', 'mock-model', 'http://mock', ''))
    started = []

    async def start(owner, generation, profile, selected_agent, **kwargs):
        started.append((generation, kwargs))
        return True

    monkeypatch.setattr(generation_routes, '_start_task', start)
    payload = {'name': 'Authorized', 'prompt': 'Run', 'agent_id': agent['id'],
               'cadence': {'frequency': 'continuous', 'delayMinutes': 0}, 'timezone': 'UTC',
               'clientRequestId': 'scope-test', 'executionScopes': ['shell:execute', 'remote:use']}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as client:
        created = await client.post('/api/schedules', json=payload, headers={'x-scopes': 'shell:read'})
        assert created.status_code == 201, created.text
        sid = created.json()['id']
        assert created.json()['executionScopes'] == ['shell:read']
        # The worker starts without a browser, cookie or access-token expiry.
        occurrence, = schedule_routes._claim_due(repo.database)
        await schedule_routes._dispatch(occurrence, repo.database)
        generation, kwargs = started[0]
        assert kwargs['granted_scopes'] == {'shell:read'}
        assert kwargs.get('grant_expires') is None and kwargs.get('webui_cookie') is None
        store.finish('alice', generation.run_id, status='complete', text='Done')
        schedule_routes._refresh(repo.database)
        # A narrower principal cannot trigger a stronger saved grant.
        with repo.database.connect() as db:
            db.execute('UPDATE webui_schedule_runs SET created_at=0 WHERE schedule_id=?', (sid,))
        response = await client.post('/api/schedules/' + sid + '/run')
        assert response.status_code == 403, response.text
        # Editing under a narrower grant changes future authorization; the
        # caller cannot smuggle additional privileges into the JSON.
        changed = await client.patch('/api/schedules/' + sid, json={'executionScopes': ['shell:execute']})
        assert changed.status_code == 200 and changed.json()['executionScopes'] == []
        # An authenticated owner can reauthorize a legacy schedule with Run.
        with repo.database.connect() as db:
            db.execute("UPDATE webui_schedules SET config=json_remove(config,'$.executionScopes') WHERE id=?", (sid,))
        response = await client.post('/api/schedules/' + sid + '/run', headers={'x-scopes': 'shell:read shell:execute'})
        assert response.status_code == 200, response.text
        assert started[-1][1]['granted_scopes'] == {'shell:read', 'shell:execute'}
        saved = (await client.get('/api/schedules/' + sid)).json()
        assert saved['executionScopes'] == ['shell:execute', 'shell:read']


def test_schedule_permission_namespace_is_case_sensitive(state):
    from local_shell_mcp.webui.generations import GenerationStore
    from local_shell_mcp.webui.machine_permissions import scheduled_agent_permissions

    _, repo, agent = state
    store = GenerationStore(repo.database)
    agent_id = agent['id']
    ordinary, _ = store.begin('alice', {'text': 'ordinary', 'clientRequestId': 'SCHEDULE:browser'}, agent)
    assert not scheduled_agent_permissions(repo.database, 'alice', ordinary.run_id, agent_id)
    with pytest.raises(ValueError, match='Internal schedule'):
        store.begin('alice', {'text': 'forged', 'clientRequestId': 'schedule:browser'}, agent)
    with repo.database.connect() as db:
        internal, _ = store.begin('alice', {'text': 'scheduled', 'clientRequestId': 'schedule:controller'},
                                  agent, _connection=db)
    assert scheduled_agent_permissions(repo.database, 'alice', internal.run_id, agent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [-1, 1001, True, 1.5, '5', None])
async def test_continuous_rejects_invalid_failure_limit(state, limit):
    app, _, agent = state
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        response = await c.post('/api/schedules', json={
            'name': 'Continuous', 'prompt': 'Continue', 'agent_id': agent['id'],
            'cadence': {'frequency': 'continuous', 'delayMinutes': 0,
                        'maxConsecutiveFailures': limit},
            'timezone': 'UTC', 'clientRequestId': 'bad-limit',
        })
        assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [None, 0, 2])
async def test_continuous_consecutive_failure_limit(state, limit):
    app, repo, agent = state
    cadence = {'frequency': 'continuous', 'delayMinutes': 0}
    if limit is not None:
        cadence['maxConsecutiveFailures'] = limit
    threshold = 5 if limit is None else limit
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        created = await c.post('/api/schedules', json={
            'name': 'Continuous', 'prompt': 'Continue', 'agent_id': agent['id'],
            'cadence': cadence, 'timezone': 'UTC', 'clientRequestId': 'failure-limit',
        })
        assert created.status_code == 201, created.text
        sid = created.json()['id']

        def settle(status):
            with repo.database.connect() as db:
                db.execute('UPDATE webui_schedules SET next_run=1 WHERE id=? AND enabled=1', (sid,))
            occurrence, = schedule_routes._claim_due(repo.database)
            schedule_routes._settle(repo.database, occurrence[0], status)
            # Duplicate settlement must never count twice.
            schedule_routes._settle(repo.database, occurrence[0], status)

        settle('error')
        assert schedule_routes._find('alice', sid, repo.database)['consecutive_failure_count'] == 1
        settle('success')
        assert schedule_routes._find('alice', sid, repo.database)['consecutive_failure_count'] == 0
        settle('error')
        settle('interrupted')
        assert schedule_routes._find('alice', sid, repo.database)['consecutive_failure_count'] == 0
        for _ in range(threshold or 6):
            settle('error')

        reopened = SQLiteDatabase(repo.database.root)
        row = schedule_routes._find('alice', sid, reopened)
        assert row['consecutive_failure_count'] == (threshold or 6)
        assert row['failure_count'] == (threshold or 6) + 3
        result = (await c.get('/api/schedules/' + sid)).json()
        assert result['consecutiveFailureCount'] == row['consecutive_failure_count']
        if threshold:
            assert result['enabled'] is False
            assert result['disabledReason'] == 'too_many_failures'
            assert result['nextRunAt'] is None
            assert schedule_routes._claim_due(reopened) == []
            enabled = await c.patch('/api/schedules/' + sid, json={'enabled': True})
            assert enabled.status_code == 200
            assert enabled.json()['enabled'] is True
            assert enabled.json()['consecutiveFailureCount'] == 0
            assert enabled.json()['failureCount'] == row['failure_count']
            assert 'disabledReason' not in enabled.json()
            assert len(schedule_routes._claim_due(reopened)) == 1
        else:
            assert result['enabled'] is True
            assert 'disabledReason' not in result
            assert result['nextRunAt'] is not None


@pytest.mark.asyncio
async def test_continuous_limit_counts_actual_generation_failure(state, monkeypatch):
    from local_shell_mcp.webui import generation_routes, providers
    from local_shell_mcp.webui.generations import GenerationStore
    from local_shell_mcp.webui.providers import ProviderConfig

    app, repo, agent = state
    store = GenerationStore(repo.database)
    monkeypatch.setattr(generation_routes, '_generation_store', lambda: store)
    monkeypatch.setattr(providers, 'provider_config',
                        lambda *args, **kwargs: ProviderConfig('openai', 'mock-model', 'http://mock', ''))
    dispatched = []

    async def start(owner, generation, *args, **kwargs):
        dispatched.append(generation)
        return True

    monkeypatch.setattr(generation_routes, '_start_task', start)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as c:
        created = await c.post('/api/schedules', json={
            'name': 'Continuous', 'prompt': 'Continue', 'agent_id': agent['id'],
            'cadence': {'frequency': 'continuous', 'delayMinutes': 0, 'maxConsecutiveFailures': 2},
            'timezone': 'UTC', 'clientRequestId': 'provider-error-limit',
        })
        assert created.status_code == 201
        sid = created.json()['id']
        for index in range(2):
            with repo.database.connect() as db:
                db.execute('UPDATE webui_schedules SET next_run=1 WHERE id=? AND enabled=1', (sid,))
            occurrence, = schedule_routes._claim_due(repo.database)
            await schedule_routes._dispatch(occurrence, repo.database)
            assert len(dispatched) == index + 1
            generation = dispatched[-1]
            store.finish('alice', generation.run_id, status='error', text='', error='Provider unavailable')
            schedule_routes._refresh(repo.database)
            schedule_routes._refresh(repo.database)
            result = (await c.get('/api/schedules/' + sid)).json()
            assert result['consecutiveFailureCount'] == index + 1
            assert result['enabled'] is (index == 0)
        assert result['disabledReason'] == 'too_many_failures'
        assert result['nextRunAt'] is None
        assert schedule_routes._claim_due(repo.database) == []
