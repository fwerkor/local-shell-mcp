"""Crash-safe SQLite generation continuation, approval and audit edge cases."""

from __future__ import annotations

import json

import pytest

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui import generations
from local_shell_mcp.webui.generation_actor_lease import ActorLease
from local_shell_mcp.webui.generations import GenerationStore


@pytest.fixture
def current_run(tmp_path):
    db = SQLiteDatabase(tmp_path / ".local-shell-mcp")
    store = GenerationStore(db)
    job, fresh = store.begin("alice", {"text": "A multi-step task"})
    assert fresh
    return db, store, job


def test_generation_event_validation(current_run):
    _, store, job = current_run
    with pytest.raises(ValueError, match="256 KiB"):
        store.append("alice", job.run_id, {"data": "A" * (257 * 1024)})
    with pytest.raises(KeyError):
        store.append("bob", job.run_id, {"event": "unauthorized"})
    assert store.events("bob", job.run_id) == []
    with pytest.raises(KeyError, match="Conversation not found"):
        store.history("bob", job.conversation_id)
    with pytest.raises(ValueError, match="terminal"):
        store.finish("alice", job.run_id, status="running")
    assert store.finish("alice", job.run_id, status="aborted")
    with pytest.raises(KeyError, match="not active"):
        store.append("alice", job.run_id, {"event": "after_abort"})
    assert not store.pause_for_question("alice", job.run_id, {}, [], "")


def test_long_generation_can_continue_and_finish_past_old_event_limit(current_run):
    db, store, job = current_run
    run_id = job.run_id
    thought = {"event": "on_reasoning_delta", "data": {
        "id": "thought-step", "delta": {"content": {"type": "think", "think": "x"}}}}
    # Seed a long stream in one transaction to avoid 30,000 fsyncs in CI.
    # Exercise each production writer at and beyond the former limit.
    with db.connect() as conn:
        conn.executemany("INSERT INTO generation_events(run_id,data) VALUES(?,?)",
                         ((run_id, json.dumps(thought)) for _ in range(29998)))
    last_before_limit = store.append("alice", run_id, thought)
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM generation_events WHERE run_id=?",
                            (run_id,)).fetchone()[0] == 30000
    next_thought = store.append("alice", run_id, thought)
    usage = {"usedTokens": 100, "maxTokens": 1000}
    usage_seq = store.record_context_usage("alice", run_id, usage)
    completion = {"event": "on_run_step_completed", "data": {"result": {
        "id": "tool-step", "tool_call": {"id": "call-1", "name": "example", "output": "done"}}}}
    tool_seq = store.append_tool_completion("alice", run_id, completion, "call-1", [])
    assert store.append_tool_completion("alice", run_id, completion, "call-1", []) == tool_seq
    answer = {"event": "on_message_delta", "data": {"id": "answer-step", "delta": {
        "content": {"type": "text", "text": "Done", "phase": "final_answer"}}}}
    answer_seq = store.append("alice", run_id, answer)
    assert store.events("alice", run_id, last_before_limit) == [
        (next_thought, thought), (usage_seq, {"event": "on_context_usage", "data": usage}),
        (tool_seq, completion), (answer_seq, answer)]
    snapshot, watermark = store.resume_snapshot("alice", run_id)
    assert watermark == answer_seq
    assert snapshot["aggregatedContent"][0] == {"type": "think", "think": "x" * 30000}
    assert store.finish("alice", run_id, status="complete", text="Done")
    terminal = store.events("alice", run_id, answer_seq)
    assert len(terminal) == 1 and terminal[0][1]["final"] is True
    assert store.latest("alice", job.conversation_id).status == "complete"


def test_invalid_ask_user_pause_and_recovery(current_run):
    db, store, job = current_run
    payload = {"actionId": "ask-1", "payload": {"type": "ask_user_question", "tool_call_id": "call-1"}}
    # SQLite continuation state is not a browser-event preview; it must not
    # impose a 512 KiB cap on valid model/tool history.
    assert store.pause_for_question("alice", job.run_id, payload,
                                   [{"role": "user", "content": "X" * 530000}], "partial")
    with pytest.raises(ValueError, match="Ask User"):
        with db.connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM runs WHERE id=?", (job.run_id,)).fetchone()[0])
            state["pendingAction"]["payload"]["type"] = "tool_approval"
            conn.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), job.run_id))
        store.answer_question("alice", job.run_id, "ask-1", "answer")
    with db.connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM runs WHERE id=?", (job.run_id,)).fetchone()[0])
        state["pendingAction"]["payload"]["type"] = "ask_user_question"
        state["resumeHistory"] = None
        conn.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), job.run_id))
    with pytest.raises(ValueError, match="continuation"):
        store.answer_question("alice", job.run_id, "ask-1", "answer")
    assert store.pending_action("alice", job.run_id) is not None


def test_tool_approval_validation_and_exactly_once_claim(current_run):
    db, store, job = current_run
    request = {"name": "mcp_tool_call", "arguments": {"name": "server:tool"},
               "tool_call_id": "call-42"}
    pending = {"actionId": "approval-1", "payload": {
        "type": "tool_approval", "action_requests": [request],
        "review_configs": [{"tool_call_id": "call-42", "action_name": "mcp_tool_call", "allowed_decisions": ["approve", "reject"]}],
    }}
    assert store.pause_for_approval("alice", job.run_id, pending, [], "partial answer")
    for decision, expected in [
        ([], "Every paused tool call"),

        ([{"decision": "approve", "tool_call_id": "other"}], "Invalid tool approval decisions"),
    ]:
        with pytest.raises(ValueError, match=expected):
            store.claim_approval("alice", job.run_id, "approval-1", decision)
    with pytest.raises(PermissionError, match="Decision not permitted"):
        store.claim_approval("alice", job.run_id, "approval-1", [
            {"decision": "maybe", "tool_call_id": "call-42"}])
    with pytest.raises(KeyError, match="No pending"):
        store.claim_approval("bob", job.run_id, "approval-1", [
            {"decision": "approve", "tool_call_id": "call-42"},
        ])
    with pytest.raises(ValueError, match="Stale"):
        store.claim_approval("alice", job.run_id, "outdated", [
            {"decision": "approve", "tool_call_id": "call-42"},
        ])
    with db.connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM runs WHERE id=?", (job.run_id,)).fetchone()[0])
        state["pendingAction"]["payload"]["type"] = "ask_user_question"
        conn.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), job.run_id))
    with pytest.raises(ValueError, match="Unexpected approval"):
        store.claim_approval("alice", job.run_id, "approval-1", [
            {"decision": "reject", "tool_call_id": "call-42"},
        ])
    with db.connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM runs WHERE id=?", (job.run_id,)).fetchone()[0])
        state["pendingAction"]["payload"]["type"] = "tool_approval"
        state["resumeHistory"] = None
        conn.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), job.run_id))
    with pytest.raises(ValueError, match="continuation"):
        store.claim_approval("alice", job.run_id, "approval-1", [
            {"decision": "reject", "tool_call_id": "call-42"},
        ])
    with db.connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM runs WHERE id=?", (job.run_id,)).fetchone()[0])
        state["resumeHistory"] = []
        conn.execute("UPDATE runs SET state=? WHERE id=?", (json.dumps(state), job.run_id))
    resumed, history, partial, batch = store.claim_approval(
        "alice", job.run_id, "approval-1", [{"decision": "reject", "tool_call_id": "call-42"}],
    )
    assert resumed.run_id == job.run_id
    assert history == []
    assert partial == "partial answer"
    assert batch.entries[0].call_id == request["tool_call_id"]
    assert batch.entries[0].tool_call().arguments == request["arguments"]
    assert batch.entries[0].decision == {"type": "reject"}
    with pytest.raises(KeyError, match="No pending"):
        store.claim_approval("alice", job.run_id, "approval-1", [
            {"decision": "reject", "tool_call_id": "call-42"},
        ])


@pytest.mark.parametrize(('payload', 'error'), [
    ({'text': 'task', 'conversationId': 123}, 'Invalid conversation id'),
    ({'text': 'task', 'clientRequestId': ''}, 'Invalid client request id'),
    ({'text': 'task', 'clientRequestId': 'x' * 161}, 'Invalid client request id'),
    ({'text': 'task', 'projectId': []}, 'Invalid project id'),
    ({'text': 'task', 'projectId': 'missing-project'}, 'Project not found'),
    ({'text': 'task', 'conversationId': 'no-such-conversation'}, 'Conversation not found'),
    ({'text': 'task', 'text2': None, 'projectId': None}, None),
])
def test_generation_creation_validates_boundaries_before_writing(current_run, payload, error):
    _, store, _ = current_run
    if error is None:
        result, fresh = store.begin('alice', payload)
        assert fresh and result.status == 'running'
        return
    with pytest.raises((ValueError, KeyError), match=error):
        store.begin('alice', payload)


def test_oauth_dispatch_requires_original_stage_and_durable_completion_proof(current_run):
    db, store, job = current_run
    with pytest.raises(ValueError, match='stage'):
        store.oauth_dispatch('alice', job.run_id, 'call-1', 'unrecognized')
    with pytest.raises(PermissionError, match='no longer active'):
        store.oauth_dispatch('other', job.run_id, 'call-1', 'completed')
    assert store.oauth_dispatch('alice', job.run_id, 'call-1', 'completed') is None

    with db.connect() as sql:
        state = json.loads(sql.execute('SELECT state FROM runs WHERE id=?', (job.run_id,)).fetchone()[0])
        state['oauthResume'] = {'stage': 'claimed', 'tool_call_id': 'call-1'}
        state['partialText'] = 'Saved prefix'
        state['resumeHistory'] = [{'role': 'user', 'content': 'initial'}]
        sql.execute('UPDATE runs SET state=? WHERE id=?', (json.dumps(state), job.run_id))

    store.oauth_dispatch('alice', job.run_id, 'another-call', 'dispatching')
    with pytest.raises(PermissionError, match='dispatch record'):
        store.oauth_dispatch('alice', job.run_id, 'call-1', 'completed')
    store.oauth_dispatch('alice', job.run_id, 'call-1', 'dispatching')
    with pytest.raises(PermissionError, match='clear unverified'):
        store.oauth_dispatch('alice', job.run_id, 'call-1', 'cleared')
    with pytest.raises(PermissionError, match='already dispatched'):
        store.oauth_dispatch('alice', job.run_id, 'call-1', 'dispatching')
    store.oauth_dispatch('alice', job.run_id, 'call-1', 'completed')
    with pytest.raises(PermissionError, match='dispatch record'):
        store.oauth_dispatch('alice', job.run_id, 'call-1', 'completed')
    store.append('alice', job.run_id, {'event': 'on_run_step_completed', 'data': {'result': {
        'tool_call': {'id': 'call-1', 'name': 'mcp_tool_call'},
    }}})
    # Durable tool evidence authorizes idempotent completion replay.
    store.oauth_dispatch('alice', job.run_id, 'call-1', 'completed')
    store.oauth_dispatch('alice', job.run_id, 'call-1', 'cleared')
    with db.connect() as sql:
        state = json.loads(sql.execute('SELECT state FROM runs WHERE id=?', (job.run_id,)).fetchone()[0])
    assert 'oauthResume' not in state and 'resumeHistory' not in state
    assert 'partialText' not in state


def test_tool_evidence_rejects_event_spoof_and_changed_execution_arguments(current_run):
    db, store, job = current_run
    with pytest.raises(ValueError, match='completed tool evidence'):
        store.append('alice', job.run_id, {'event': 'on_message_delta', 'data': {}},
                     full_arguments={'command': 'not executed'})
    event = {'event': 'on_run_step_completed', 'data': {'result': {'tool_call': {
        'id': 'call-42', 'name': 'run_shell', 'args': {'_truncated': True},
    }}}}
    store.append('alice', job.run_id, event, full_arguments={'command': 'echo trusted'})
    store.append('alice', job.run_id, event, full_arguments={'command': 'echo trusted'})
    with pytest.raises(ValueError, match='Cannot change completed tool arguments'):
        store.append('alice', job.run_id, event, full_arguments={'command': 'echo tampered'})
    with db.connect() as sql:
        state = json.loads(sql.execute('SELECT state FROM runs WHERE id=?', (job.run_id,)).fetchone()[0])
    assert state['completedToolArguments']['call-42']['arguments']['command'] == 'echo trusted'


@pytest.mark.parametrize('saved,expected', [
    ('', [{'type': 'tool_call', 'tool_call': {'id': 'tool-1'}}]),
    ('Left', [{'type': 'text', 'text': 'Left'}, {'type': 'tool_call', 'tool_call': {'id': 'tool-1'}}]),
    ('LeftR', [{'type': 'text', 'text': 'Left'}, {'type': 'tool_call', 'tool_call': {'id': 'tool-1'}},
               {'type': 'text', 'text': 'R'}]),
])
def test_content_rewind_preserves_tool_positions_and_only_checkpointed_text(saved, expected):
    pieces = [{'type': 'text', 'text': 'Left'},
              {'type': 'tool_call', 'tool_call': {'id': 'tool-1'}},
              {'type': 'text', 'text': 'Right is provisional'}]
    generations._rewind_uncheckpointed_text(pieces, saved)
    assert pieces == expected
    with pytest.raises(ValueError, match='checkpoint text'):
        generations._rewind_uncheckpointed_text(pieces, None)


def test_ordinary_restart_rewinds_abandoned_deltas_before_replacement(current_run):
    db, store, job = current_run

    def delta(text):
        return {'event': 'on_message_delta', 'data': {'delta': {
            'content': {'type': 'text', 'text': text},
        }}}

    store.append('alice', job.run_id, delta('Stable. '))
    store.append('alice', job.run_id, delta('Abandoned answer. '))
    lease = ActorLease.claim(db, 'alice', job.run_id)
    assert lease is not None
    try:
        assert store.rewind_running_to_checkpoint('alice', job.run_id, 'Stable. ', actor_lease=lease)
        assert not store.rewind_running_to_checkpoint('alice', job.run_id, 'Stable. ', actor_lease=lease)
        assert store.accumulated_text('alice', job.run_id) == 'Stable. '
        assert [part['text'] for part in store.resume_snapshot('alice', job.run_id)[0]['aggregatedContent']
                if part['type'] == 'text'] == ['Stable. ']
        store.append('alice', job.run_id, delta('Fresh answer. '), actor_lease=lease)
        assert store.accumulated_text('alice', job.run_id) == 'Stable. Fresh answer. '
        assert store.finish('alice', job.run_id, status='complete',
                            text='Stable. Fresh answer. ', actor_lease=lease)
        snapshot, _ = store.resume_snapshot('alice', job.run_id)
        assert snapshot['aggregatedContent'] == [
            {'type': 'text', 'text': 'Stable. Fresh answer. ', 'phase': 'final_answer'}]
        assert 'Abandoned answer.' not in str(store.history('alice', job.conversation_id))
    finally:
        lease.release()


def test_rewind_rejects_another_owners_run(current_run):
    db, store, job = current_run
    store.append('alice', job.run_id, {'event': 'on_message_delta', 'data': {
        'delta': {'content': {'type': 'text', 'text': 'Alice visible. '}}}})
    store.append('alice', job.run_id, {'event': 'on_message_delta', 'data': {
        'delta': {'content': {'type': 'text', 'text': 'Alice abandoned. '}}}})
    bob, _ = store.begin('bob', {'text': 'bob task'})
    alice_lease = ActorLease.claim(db, 'alice', job.run_id)
    bob_lease = ActorLease.claim(db, 'bob', bob.run_id)
    assert alice_lease is not None and bob_lease is not None
    try:
        with pytest.raises(KeyError, match='unauthorized'):
            store.rewind_running_to_checkpoint('bob', job.run_id, 'Alice visible. ', actor_lease=alice_lease)
        with pytest.raises(KeyError, match='unauthorized'):
            store.rewind_running_to_checkpoint('bob', job.run_id, '', actor_lease=bob_lease)
        assert store.accumulated_text('alice', job.run_id) == 'Alice visible. Alice abandoned. '
        assert store.accumulated_text('bob', job.run_id) == ''
    finally:
        alice_lease.release()
        bob_lease.release()


def test_rewind_rejects_bad_checkpoint_and_lost_actor_lease(current_run):
    db, store, job = current_run
    store.append('alice', job.run_id, {'event': 'on_message_delta', 'data': {
        'delta': {'content': {'type': 'text', 'text': 'Already shown'}}}})
    lease = ActorLease.claim(db, 'alice', job.run_id)
    assert lease is not None
    with pytest.raises(ValueError, match='prefix'):
        store.rewind_running_to_checkpoint('alice', job.run_id, 'Not saved', actor_lease=lease)
    lease.release()
    with pytest.raises(Exception, match='lease'):
        store.rewind_running_to_checkpoint('alice', job.run_id, '', actor_lease=lease)
    assert store.accumulated_text('alice', job.run_id) == 'Already shown'


def test_concurrent_tool_completion_keeps_reserved_reconnect_indices(current_run):
    _, store, job = current_run
    store.append('alice', job.run_id, {'event': 'on_run_step', 'data': {
        'id': 'text-step', 'index': 0, 'type': 'message_creation',
        'runId': job.response_message_id}})
    store.append('alice', job.run_id, {'event': 'on_message_delta', 'data': {
        'id': 'text-step', 'delta': {'content': {'type': 'text', 'text': 'Before tools'}}}})
    for index, name in [(1, 'A'), (2, 'B')]:
        store.append('alice', job.run_id, {'event': 'on_run_step', 'data': {
            'id': f'step-{name}', 'index': index, 'type': 'tool_calls',
            'runId': job.response_message_id, 'status': 'in_progress',
            'stepDetails': {'type': 'tool_calls', 'tool_calls': [{
                'id': f'call-{name}', 'name': f'tool-{name}', 'args': {}}]},
        }})

    def finish_tool(name):
        store.append('alice', job.run_id, {'event': 'on_run_step_completed', 'data': {
            'result': {'id': f'step-{name}', 'tool_call': {
                'id': f'call-{name}', 'name': f'tool-{name}', 'output': f'output-{name}'}}}})

    finish_tool('B')
    snapshot, watermark = store.resume_snapshot('alice', job.run_id)
    assert len(snapshot['aggregatedContent']) == 3
    assert snapshot['aggregatedContent'][0]['text'] == 'Before tools'
    assert snapshot['aggregatedContent'][1]['tool_call']['id'] == 'call-A'
    assert snapshot['aggregatedContent'][2]['tool_call']['id'] == 'call-B'
    assert snapshot['aggregatedContent'][2]['tool_call']['output'] == 'output-B'
    assert 'output' not in snapshot['aggregatedContent'][1]['tool_call']

    finish_tool('A')
    final, next_watermark = store.resume_snapshot('alice', job.run_id)
    assert next_watermark > watermark
    assert [item['tool_call']['output'] for item in final['aggregatedContent'][1:]] == [
        'output-A', 'output-B']
