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
