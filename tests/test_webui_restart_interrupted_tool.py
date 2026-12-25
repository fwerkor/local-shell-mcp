"""Regression: a Controller restart must not replay an unanswered tool call.

A checkpoint commits ``tool_step_started`` before dispatch. If the process dies
while a tool runs, its result is unknown, not absent. Replaying it can repeat an
irreversible side effect -- including restarting the Controller itself.
"""
from __future__ import annotations

import copy

import pytest
from test_webui_agent_runner_boundaries import runner
from test_webui_agent_runner_boundaries import runner_parts as runner_parts
from test_webui_agent_runner_resume_edges import checkpoint

from local_shell_mcp.webui import agent_runner
from local_shell_mcp.webui.agent_execution import interrupted_tool_output
from local_shell_mcp.webui.providers import ModelToolCall


async def model(*args, **kwargs):
    yield 'resumed'


def _recorded(obj):
    """Snapshot every cached tool result keyed by call id."""
    return {key: value['output'] for key, value in obj.cache.items()}


def _has_result(obj, call):
    from local_shell_mcp.webui.agent_execution import replay_key
    return replay_key(call, 0) in obj.cache


@pytest.mark.asyncio
async def test_crash_stranded_pending_call_is_settled_unknown_and_not_re_executed(runner_parts, monkeypatch):
    obj = runner(runner_parts, model)
    pending = ModelToolCall('restart-call', 'run_shell', {'command': 'systemctl restart local-shell-mcp'})
    checkpoint(obj, pending=[pending], writes=[])
    obj.active_config = obj.saver.put(obj.active_config, {
        'id': 'real-checkpoint', 'v': 1, 'channel_values': {}, 'channel_versions': {}, 'versions_seen': {},
    }, {'source': 'test', 'step': 0})
    obj.saver.get_tuple = lambda _config: {
        'config': obj.active_config,
        'checkpoint': {'channel_values': {
            'messages': [{'role': 'user', 'content': 'request'}], 'step': 1, 'model_turn': 1,
            'agent_id': None, 'pending_calls': [dict(call_id=pending.call_id, name=pending.name,
                                                   arguments=pending.arguments, provider_data=None)],
            'tool_step_started': True, 'completed': False, 'handoffState': obj.route.snapshot(),
        }},
        'pendingWrites': [],
    }
    invoked = []

    async def invoke(call, state):
        invoked.append(call.call_id)
        return 'must not run'

    monkeypatch.setattr(obj, '_invoke', invoke)
    observed = []

    async def loop(state, **kwargs):
        observed.append(copy.deepcopy(state))
        return state.messages

    monkeypatch.setattr(agent_runner, 'run_agent_loop', loop)
    await obj.run([])
    assert invoked == []
    assert len(observed) == 1
    assert _has_result(obj, pending)
    assert _recorded(obj)[__import__('json').dumps(['id', pending.call_id], separators=(',', ':'))] == interrupted_tool_output()
    # The cached unknown-outcome result short-circuits execute_tool_batch, so
    # _invoke is never called even though pending_calls still lists the call.
    assert invoked == []


@pytest.mark.asyncio
async def test_human_interrupt_resume_still_executes_the_approved_call(runner_parts, monkeypatch):
    obj = runner(runner_parts, model)
    pending = ModelToolCall('approved-call', 'file_read', {'path': 'one'})
    interrupt = {'actionId': 'question-one', 'payload': {'type': 'ask_user_question'}}
    checkpoint(obj, pending=[pending], writes=[('paused-sibling', '__interrupt__', interrupt)])
    obj.resume_namespace = obj.namespace
    obj.saver.get_tuple = lambda _config: {
        'config': obj.active_config,
        'checkpoint': {'channel_values': {
            'messages': [{'role': 'user', 'content': 'request'}], 'step': 1, 'model_turn': 1,
            'agent_id': None, 'pending_calls': [dict(call_id=pending.call_id, name=pending.name,
                                                   arguments=pending.arguments, provider_data=None)],
            'tool_step_started': True, 'completed': False, 'handoffState': obj.route.snapshot(),
        }},
        'pendingWrites': [('paused-sibling', '__interrupt__', interrupt)],
    }
    invoked = []

    async def invoke(call, state):
        invoked.append(call.call_id)
        return 'approved-output'

    monkeypatch.setattr(obj, '_invoke', invoke)

    async def loop(state, **kwargs):
        return state.messages

    monkeypatch.setattr(agent_runner, 'run_agent_loop', loop)
    await obj.run([])
    # The human interrupt carries authorization; the call is not marked unknown.
    assert not _has_result(obj, pending)


def _restored_with(obj, pending, *, messages, writes=(), started=True):
    # A real committed checkpoint supplies the checkpoint_id that owned writes
    # require during restore.
    obj.active_config = obj.saver.put(obj.active_config, {
        'id': 'real-checkpoint', 'v': 1, 'channel_values': {},
        'channel_versions': {}, 'versions_seen': {},
    }, {'source': 'test', 'step': 0})
    obj.saver.get_tuple = lambda _config: {
        'config': obj.active_config,
        'checkpoint': {'channel_values': {
            'messages': messages, 'step': 1, 'model_turn': 1, 'agent_id': None,
            'pending_calls': [dict(call_id=pending.call_id, name=pending.name,
                                   arguments=pending.arguments, provider_data=None)],
            'tool_step_started': started, 'completed': False,
            'handoffState': obj.route.snapshot(),
        }},
        'pendingWrites': list(writes),
    }


@pytest.mark.asyncio
async def test_call_with_recorded_tool_message_is_not_re_settled(runner_parts, monkeypatch):
    """A call whose result is already a checkpoint tool message is left alone.

    The restore loop recovers results from pendingWrites/resume_history; a call
    that also has its result inside checkpoint messages must not be re-marked
    unknown by the interrupted-call pass.
    """
    obj = runner(runner_parts, model)
    pending = ModelToolCall('done-call', 'run_shell', {'command': 'true'})
    existing = {'role': 'tool', 'tool_call_id': 'done-call', 'content': 'already known'}
    # The result lives in checkpoint messages, not in pendingWrites, so the
    # restore loop leaves the cache empty and the interrupted-call pass must
    # skip re-marking it (the recorded-result branch).
    _restored_with(obj, pending, messages=[existing], writes=[])
    invoked = []

    async def invoke(call, state):
        invoked.append(call.call_id)
        return 'must not run'

    monkeypatch.setattr(obj, '_invoke', invoke)

    async def loop(state, **kwargs):
        return state.messages

    monkeypatch.setattr(agent_runner, 'run_agent_loop', loop)
    await obj.run([])
    # Not marked unknown, and not executed again by this pass.
    assert not _has_result(obj, pending)
    assert invoked == []


@pytest.mark.asyncio
async def test_approved_review_proof_authorizes_re_execution(runner_parts, monkeypatch):
    """A user-approved batch may replay even without a pending __interrupt__."""
    from types import SimpleNamespace

    from local_shell_mcp.webui.approval_runtime import ApprovalBatch, ApprovalEntry

    obj = runner(runner_parts, model)
    pending = ModelToolCall('approved-call', 'run_shell', {'command': 'true'})
    _restored_with(obj, pending, messages=[])
    reviewed = ApprovalBatch((ApprovalEntry(
        call_id=pending.call_id, name=pending.name,
        arguments_json='{"command":"true"}', decision_json='{"type":"approve"}',
    ),))
    monkeypatch.setattr(obj.store, 'approved_review',
                        lambda *args: {'namespace': obj.namespace, 'actionId': 'approval-id'})
    monkeypatch.setattr(obj.store, 'approved_batch', lambda *args: reviewed)
    monkeypatch.setattr(obj.store, 'complete_approval_batch', lambda *a, **kw: None)
    invoked = []

    async def invoke(call, state):
        invoked.append(call.call_id)
        return 'approved-output'

    monkeypatch.setattr(obj, '_invoke', invoke)

    async def approve(batch, *, dispatch, on_completed):
        output = await dispatch(pending)
        await on_completed(SimpleNamespace(call=pending, raw_content=None, content=output))

    monkeypatch.setattr(agent_runner, 'execute_approval_batch', approve)

    async def loop(state, **kwargs):
        return state.messages

    monkeypatch.setattr(agent_runner, 'run_agent_loop', loop)
    await obj.run([])
    # The approved call executed for real and is NOT marked unknown.
    assert invoked == ['approved-call']
    assert _recorded(obj)[__import__('json').dumps(['id', pending.call_id], separators=(',', ':'))] == 'approved-output'


@pytest.mark.asyncio
async def test_not_started_tool_step_is_left_for_normal_dispatch(runner_parts, monkeypatch):
    """tool_step_started=False means dispatch never began: nothing is settled."""
    obj = runner(runner_parts, model)
    pending = ModelToolCall('fresh-call', 'run_shell', {'command': 'true'})
    _restored_with(obj, pending, messages=[], started=False)

    async def loop(state, **kwargs):
        return state.messages

    monkeypatch.setattr(agent_runner, 'run_agent_loop', loop)
    await obj.run([])
    assert not _has_result(obj, pending)
