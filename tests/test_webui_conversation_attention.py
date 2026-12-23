"""Failed runs and parked human actions are attention states, not ordinary news."""
import httpx
import pytest
from starlette.applications import Starlette

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui import conversation_routes
from local_shell_mcp.webui.ask_user_tools import build_ask_user_payload
from local_shell_mcp.webui.generations import GenerationStore
from local_shell_mcp.webui.storage import WorkspaceRepository

OWNER = 'alice'


def _client(db, monkeypatch):
    repo = WorkspaceRepository(db)
    monkeypatch.setattr(conversation_routes, '_repo', lambda: repo)
    monkeypatch.setattr(conversation_routes, '_owner', lambda request: request.headers['x-owner'])
    app = Starlette(routes=conversation_routes.conversation_routes())
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                             headers={'x-owner': OWNER})


def _marker(db, conversation_id):
    with db.connect() as conn:
        return conn.execute('SELECT unread_marker FROM conversations WHERE id=?',
                            (conversation_id,)).fetchone()[0]


@pytest.mark.asyncio
async def test_failed_and_interrupted_runs_get_a_distinct_marker(tmp_path, monkeypatch):
    """A failed run must not look like a completed answer that viewing clears."""
    db = SQLiteDatabase(tmp_path / 'state')
    store = GenerationStore(db)
    async with _client(db, monkeypatch) as client:
        for status in ('complete', 'error', 'interrupted'):
            run, _ = store.begin(OWNER, {'text': 'Hello'})
            assert store.finish(OWNER, run.run_id, status=status, text='Answer')
            prefix = 'run:' if status == 'complete' else 'fail:'
            assert _marker(db, run.conversation_id) == prefix + run.run_id
            # An explicit mark-read is still honoured for every state.
            cleared = await client.post('/api/convos/unread',
                                        json={'conversationId': run.conversation_id,
                                              'unread': False,
                                              'expected': prefix + run.run_id})
            assert cleared.json()['marker'] is None


@pytest.mark.asyncio
async def test_parked_question_raises_and_answering_retires_it(tmp_path, monkeypatch):
    """A parked question waits on the user, so it must be visible as attention."""
    db = SQLiteDatabase(tmp_path / 'state')
    store = GenerationStore(db)
    run, _ = store.begin(OWNER, {'text': 'Hello'})
    pending = {'actionId': 'action_1', 'streamId': run.conversation_id,
               'conversationId': run.conversation_id, 'runId': run.run_id,
               'responseMessageId': run.response_message_id,
               'createdAt': 1, 'namespace': '',
               'payload': build_ask_user_payload({'question': 'Which one?'}, 'call_1')}
    assert store.pause_for_question(OWNER, run.run_id, pending, [], '')
    assert _marker(db, run.conversation_id) == f'ask:{run.run_id}:action_1'

    # Answering resolves the pause and retires exactly that marker.
    store.answer_question(OWNER, run.run_id, 'action_1', {'answer': 'This one'})
    assert _marker(db, run.conversation_id) is None


@pytest.mark.asyncio
async def test_a_newer_interrupt_survives_an_older_claim(tmp_path, monkeypatch):
    """A stale claim must never clear the marker a newer pause raised."""
    db = SQLiteDatabase(tmp_path / 'state')
    store = GenerationStore(db)
    run, _ = store.begin(OWNER, {'text': 'Hello'})
    first = {'actionId': 'action_1', 'streamId': run.conversation_id,
             'conversationId': run.conversation_id, 'runId': run.run_id,
             'responseMessageId': run.response_message_id,
             'createdAt': 1, 'namespace': '',
             'payload': build_ask_user_payload({'question': 'Which one?'}, 'call_1')}
    assert store.pause_for_question(OWNER, run.run_id, first, [], '')
    # The run resumes and parks again on a second question before the first
    # claim's cleanup can run: the newer marker must not be retired.
    with db.connect() as conn:
        conn.execute("UPDATE conversations SET unread_marker=? WHERE id=?",
                     (f'ask:{run.run_id}:action_2', run.conversation_id))
    with db.connect() as conn:
        from local_shell_mcp.webui.generations import _retire_attention

        _retire_attention(conn, run.conversation_id, f'ask:{run.run_id}:action_1')
    assert _marker(db, run.conversation_id) == f'ask:{run.run_id}:action_2'


@pytest.mark.asyncio
async def test_a_manual_mark_survives_every_pause(tmp_path, monkeypatch):
    """The user's own mark always wins over anything a run writes."""
    db = SQLiteDatabase(tmp_path / 'state')
    store = GenerationStore(db)
    async with _client(db, monkeypatch) as client:
        run, _ = store.begin(OWNER, {'text': 'Hello'})
        manual = (await client.post('/api/convos/unread',
                                    json={'conversationId': run.conversation_id,
                                          'unread': True})).json()['marker']
        pending = {'actionId': 'action_1', 'streamId': run.conversation_id,
                   'conversationId': run.conversation_id, 'runId': run.run_id,
                   'responseMessageId': run.response_message_id,
                   'createdAt': 1, 'namespace': '',
                   'payload': build_ask_user_payload({'question': 'Which one?'}, 'call_1')}
        # A pause leaves the user's own mark untouched.
        assert store.pause_for_question(OWNER, run.run_id, pending, [], '')
        assert _marker(db, run.conversation_id) == manual
        # A terminal run keeps it manual too (finish() re-stamps it with the run
        # id so a stale acknowledgment cannot clear it); it must never become
        # an auto-acknowledgeable run/fail marker.
        assert store.finish(OWNER, run.run_id, status='error', text='', error='boom')
        assert _marker(db, run.conversation_id).startswith('manual:')
