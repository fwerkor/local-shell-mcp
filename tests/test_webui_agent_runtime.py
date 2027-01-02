"""Model/tools/model topology from agents Graph.ts and shared runtime boundaries."""

import asyncio
import copy
import json

import httpx
import pytest

from local_shell_mcp.webui.agent_runtime import (
    AgentContext,
    AgentLoopState,
    AgentSuspended,
    ToolBatchOutput,
    run_agent_loop,
)
from local_shell_mcp.webui.providers import ModelToolCall, ProviderConfig


def profile(name="root"):
    return ProviderConfig("openai", name, "https://model.invalid", "test-secret")


async def forbidden(*args, **kwargs):
    raise AssertionError("This graph edge must not execute")


@pytest.mark.asyncio
async def test_no_tools_routes_directly_to_model_and_end_with_parameters():
    state = AgentLoopState(AgentContext(profile(), [], {
        "max_tokens": 999999, "temperature": -10,
    }), [{"role": "user", "content": "question"}])
    rendered = []
    saved = []

    async def stream(model, messages, **kwargs):
        assert model.model == "root" and messages == [{"role": "user", "content": "question"}]
        assert kwargs == {"max_tokens": 999999, "temperature": 0.0}
        yield "Hello"
        yield ""
        yield " world"

    async def on_text(text):
        rendered.append(text)

    async def save(current, calls):
        saved.append((current.step, current.model_turn, copy.deepcopy(current.messages), list(calls)))

    result = await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                                  dispatch=forbidden, on_text=on_text, save_state=save)
    assert result is state.messages
    assert result[-1] == {"role": "assistant", "content": "Hello world"}
    assert rendered == ["Hello", " world"]
    assert saved == [(1, 1, result, [])]


@pytest.mark.asyncio
async def test_more_than_three_tool_rounds_follow_source_model_tools_cycle():
    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools, {"max_output_tokens": 32, "temperature": 9}),
                           [{"role": "user", "content": "read files"}])
    dispatches = []
    rendered = []
    checkpoints = []
    turns = 0

    async def stream(model, messages, **kwargs):
        nonlocal turns
        turns += 1
        assert kwargs == {"tools": tools, "max_tokens": 32, "temperature": 2.0}
        if turns <= 5:
            if turns > 1:
                assert messages[-1]["role"] == "tool"
                assert messages[-1]["content"] == "native result " + str(turns - 1)
            yield "before tool " + str(turns)
            yield ModelToolCall("call-" + str(turns), "file_read", {"path": "/tmp/" + str(turns)})
        else:
            yield "final answer"

    async def dispatch(calls, current):
        assert current.messages[-1]["content"] == "before tool " + str(turns)
        serialized = current.messages[-1]["tool_calls"][0]
        assert serialized["id"] == calls[0].call_id
        assert json.loads(serialized["function"]["arguments"]) == calls[0].arguments
        dispatches.append((current.step, calls[0].name, calls[0].arguments))
        return ToolBatchOutput([{"role": "tool", "tool_call_id": calls[0].call_id,
                                 "content": "native result " + str(turns)}])

    async def on_text(text):
        rendered.append(text)

    async def save(current, calls):
        checkpoints.append((current.step, current.model_turn, len(calls), copy.deepcopy(current.messages)))

    await run_agent_loop(state, stream_tools=stream, stream_text=forbidden, dispatch=dispatch,
                         on_text=on_text, save_state=save)
    assert state.step == 11 and state.model_turn == 6
    assert [step for step, _, _ in dispatches] == [2, 4, 6, 8, 10]
    assert len(state.messages) == 12
    assert rendered == ["before tool " + str(i) for i in range(1, 6)] + ["final answer"]
    assert [pending for _, _, pending, _ in checkpoints] == [1, 1, 0] * 5 + [0]


@pytest.mark.asyncio
async def test_handoff_switches_profile_tools_messages_and_checkpoint_context_before_resuming():
    root = AgentContext(profile(), [{"name": "transfer_to_writer"}], tool_end=True, agent={"id": "root"})
    writer = AgentContext(profile("writer"), [], agent={"id": "writer"})
    state = AgentLoopState(root, [{"role": "user", "content": "write"}])
    checkpoints = []
    replacements = [{"role": "system", "content": "writer instructions"},
                    {"role": "user", "content": "handoff context"}]

    async def root_stream(model, messages, **kwargs):
        assert model.model == "root"
        yield ModelToolCall("handoff-1", "transfer_to_writer", {})

    async def writer_stream(model, messages, **kwargs):
        assert model.model == "writer"
        assert messages == replacements + [{"role": "tool", "tool_call_id": "handoff-1", "content": "transferred"}]
        yield "written"

    async def dispatch(calls, current):
        return ToolBatchOutput([{"role": "tool", "tool_call_id": "handoff-1", "content": "transferred"}],
                               next_context=writer, replace_messages=copy.deepcopy(replacements))

    async def save(current, calls):
        checkpoints.append((current.context.profile.model, len(calls), copy.deepcopy(current.messages)))

    async def on_text(text):
        assert text == "written"

    await run_agent_loop(state, stream_tools=root_stream, stream_text=writer_stream,
                         dispatch=dispatch, on_text=on_text, save_state=save)
    assert state.context is writer and state.messages[-1]["content"] == "written"
    assert [name for name, _, _ in checkpoints] == ["root", "root", "writer", "writer"]
    assert checkpoints[2][2] == replacements + [{"role": "tool", "tool_call_id": "handoff-1", "content": "transferred"}]


@pytest.mark.asyncio
async def test_tool_end_stops_after_tool_results_without_another_provider_call():
    state = AgentLoopState(AgentContext(profile(), [{"name": "file_read"}], tool_end=True), [])
    calls = 0

    async def stream(*args, **kwargs):
        nonlocal calls
        calls += 1
        yield ModelToolCall("call", "file_read", {"path": "/tmp/a"})

    async def dispatch(batch, current):
        return ToolBatchOutput([{"role": "tool", "tool_call_id": "call", "content": "result"}])

    result = await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                                  dispatch=dispatch, on_text=forbidden)
    assert calls == 1 and result[-1]["content"] == "result" and state.step == 2


@pytest.mark.asyncio
async def test_human_suspend_propagates_after_proposal_checkpoint_without_finalization():
    state = AgentLoopState(AgentContext(profile(), [{"name": "ask_user_question"}]), [])
    saves = []

    async def stream(*args, **kwargs):
        yield ModelToolCall("question", "ask_user_question", {"questions": [{"id": "where", "question": "Where?"}]})

    async def dispatch(calls, current):
        assert current.step == 2 and calls[0].name == "ask_user_question"
        raise AgentSuspended("durable question saved")

    async def save(current, calls):
        saves.append((current.step, copy.deepcopy(current.messages), [call.call_id for call in calls]))

    with pytest.raises(AgentSuspended, match="durable question"):
        await run_agent_loop(state, stream_tools=stream, stream_text=forbidden, dispatch=dispatch,
                             on_text=forbidden, save_state=save)
    assert len(saves) == 2 and saves[0][2] == ["question"] and saves[1][0] == 2
    assert state.messages[-1]["tool_calls"][0]["id"] == "question"


@pytest.mark.asyncio
@pytest.mark.parametrize("budget,dispatch_count", [(0, 0), (1, 0), (2, 1), (3, 1), (4, 2)])
async def test_recursion_budget_counts_model_and_tools_nodes(budget, dispatch_count):
    state = AgentLoopState(AgentContext(profile(), [{"name": "job_get"}], recursion_limit=budget), [])
    dispatched = []

    async def stream(*args, **kwargs):
        yield ModelToolCall("call-" + str(state.model_turn), "job_get", {"job_id": "job"})

    async def dispatch(calls, current):
        dispatched.append(calls[0].call_id)
        return ToolBatchOutput([{"role": "tool", "tool_call_id": calls[0].call_id, "content": "result"}])

    with pytest.raises(ValueError, match="Recursion limit"):
        await run_agent_loop(state, stream_tools=stream, stream_text=forbidden, dispatch=dispatch, on_text=forbidden)
    assert state.step == budget and len(dispatched) == dispatch_count


@pytest.mark.asyncio
async def test_provider_failure_and_cancellation_propagate_without_fabricating_messages():
    state = AgentLoopState(AgentContext(profile(), []), [])

    async def failed(*args, **kwargs):
        raise RuntimeError("provider failed")
        yield "unreachable"

    with pytest.raises(RuntimeError, match="provider failed"):
        await run_agent_loop(state, stream_tools=forbidden, stream_text=failed,
                             dispatch=forbidden, on_text=forbidden)
    assert state.messages == []
    ready = asyncio.Event()

    async def blocked(*args, **kwargs):
        ready.set()
        await asyncio.Event().wait()
        yield "unreachable"

    task = asyncio.create_task(run_agent_loop(state, stream_tools=forbidden, stream_text=blocked,
                                              dispatch=forbidden, on_text=forbidden))
    await ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state.messages == []


@pytest.mark.asyncio
async def test_disconnect_after_completed_tools_retries_model_without_repeating_tools(monkeypatch):
    from local_shell_mcp.webui import agent_runtime

    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (0, 0))
    state = AgentLoopState(AgentContext(profile(), [{'name': 'read_file'}]),
                           [{'role': 'user', 'content': 'read'}])
    model_attempts = 0
    dispatches = 0
    text = []

    async def stream(*args, **kwargs):
        nonlocal model_attempts
        model_attempts += 1
        if model_attempts == 1:
            yield ModelToolCall('call-1', 'read_file', {'path': '/tmp/test'})
        elif model_attempts == 2:
            assert state.messages[-1]['content'] == 'file contents'
            raise httpx.RemoteProtocolError('upstream closed early')
        else:
            assert state.messages[-1]['content'] == 'file contents'
            yield 'Answer based on file contents'

    async def dispatch(calls, current):
        nonlocal dispatches
        dispatches += 1
        assert [call.call_id for call in calls] == ['call-1']
        return ToolBatchOutput([{'role': 'tool', 'tool_call_id': 'call-1',
                                 'content': 'file contents'}])

    async def on_text(chunk):
        text.append(chunk)

    await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                         dispatch=dispatch, on_text=on_text)
    assert model_attempts == 3 and dispatches == 1
    assert state.model_turn == 2
    assert text == ['Answer based on file contents']
    assert state.messages[-1]['content'] == text[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('status,retries', [(400, True), (429, True), (503, True), (401, False)])
async def test_retry_only_transient_http_statuses(monkeypatch, status, retries):
    from local_shell_mcp.webui import agent_runtime

    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (0, 0))
    state = AgentLoopState(AgentContext(profile(), []), [])
    attempts = 0

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            request = httpx.Request('POST', 'https://example.invalid/chat')
            response = httpx.Response(status, request=request)
            raise httpx.HTTPStatusError('private upstream details', request=request, response=response)
        yield 'ok'

    if retries:
        await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                             dispatch=forbidden, on_text=lambda _: asyncio.sleep(0))
        assert state.messages[-1]['content'] == 'ok'
        assert attempts == 2
    else:
        with pytest.raises(httpx.HTTPStatusError):
            await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                                 dispatch=forbidden, on_text=forbidden)
        assert attempts == 1 and state.messages == []


@pytest.mark.asyncio
async def test_disconnect_after_visible_text_never_replays_model_output(monkeypatch):
    from local_shell_mcp.webui import agent_runtime

    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (0, 0))
    state = AgentLoopState(AgentContext(profile(), []), [])
    chunks = []
    attempts = 0

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        yield 'partial response'
        raise httpx.RemoteProtocolError('closed after text')

    async def on_text(chunk):
        chunks.append(chunk)

    with pytest.raises(httpx.RemoteProtocolError):
        await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                             dispatch=forbidden, on_text=on_text)
    assert attempts == 1 and chunks == ['partial response']
    assert state.messages == []


@pytest.mark.asyncio
async def test_repeated_empty_disconnects_fail_after_bounded_attempts(monkeypatch):
    from local_shell_mcp.webui import agent_runtime

    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (0, 0))
    state = AgentLoopState(AgentContext(profile(), []), [])
    attempts = 0

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise httpx.RemoteProtocolError('closed early')
        yield 'unreachable'

    with pytest.raises(httpx.RemoteProtocolError):
        await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                             dispatch=forbidden, on_text=forbidden)
    assert attempts == 3 and state.model_turn == 1 and state.messages == []


def test_provider_error_message_explains_failure_without_leaking_request_details():
    from local_shell_mcp.webui.error_diagnostics import generation_failure

    request = httpx.Request('POST', 'https://secret.invalid/chat?token=private',
                            headers={'authorization': 'Bearer private'})
    response = httpx.Response(503, request=request)
    result = generation_failure(httpx.HTTPStatusError('secret upstream text',
                                                      request=request, response=response), 'run-test')
    assert 'HTTP status: 503' in result and 'HTTPStatusError' in result
    assert 'secret' not in result and 'private' not in result
    disconnected = generation_failure(
        httpx.RemoteProtocolError('internal proxy address and tokens'), 'run-test')
    assert 'upstream connection failed' in disconnected
    assert 'internal proxy address' not in disconnected


@pytest.mark.asyncio
async def test_resuming_started_tool_node_replays_tools_before_model_without_recharging_step():
    call = ModelToolCall("pending", "file_read", {"path": "/tmp/a"})
    state = AgentLoopState(AgentContext(profile(), [{"name": "file_read"}], recursion_limit=3),
                           [{"role": "assistant", "content": "before tool", "tool_calls": [{"id": "pending"}]}],
                           step=2, model_turn=1, pending_calls=[call], tool_step_started=True)
    order = []
    saves = []

    async def dispatch(calls, current):
        order.append("tools")
        assert current.step == 2 and current.model_turn == 1 and calls == [call]
        return ToolBatchOutput([{"role": "tool", "tool_call_id": "pending", "content": "restored output"}])

    async def stream(model, messages, **kwargs):
        order.append("model")
        assert messages[-1]["content"] == "restored output"
        yield "final"

    async def save(current, calls):
        saves.append((current.step, current.tool_step_started, [item.call_id for item in current.pending_calls]))

    async def on_text(text):
        assert text == "final"

    await run_agent_loop(state, stream_tools=stream, stream_text=forbidden, dispatch=dispatch,
                         on_text=on_text, save_state=save)
    assert order == ["tools", "model"]
    assert saves == [(2, False, []), (3, False, [])]
    assert state.step == 3 and state.model_turn == 2


@pytest.mark.asyncio
async def test_suspend_then_resume_same_checkpoint_advances_without_another_proposal():
    state = AgentLoopState(AgentContext(profile(), [{"name": "ask_user_question"}], recursion_limit=3), [])
    provider_calls = 0
    dispatch_calls = 0

    async def stream(*args, **kwargs):
        nonlocal provider_calls
        provider_calls += 1
        if provider_calls == 1:
            yield ModelToolCall("question", "ask_user_question", {"questions": [{"id": "where", "question": "Where?"}]})
        else:
            assert state.messages[-1]["content"] == '{"answers":{"where":"here"}}'
            yield "done"

    async def dispatch(calls, current):
        nonlocal dispatch_calls
        dispatch_calls += 1
        assert current.step == 2 and calls[0].call_id == "question"
        if dispatch_calls == 1:
            raise AgentSuspended()
        return ToolBatchOutput([{"role": "tool", "tool_call_id": "question", "content": '{"answers":{"where":"here"}}'}])

    async def on_text(text):
        assert text == "done"

    with pytest.raises(AgentSuspended):
        await run_agent_loop(state, stream_tools=stream, stream_text=forbidden, dispatch=dispatch, on_text=on_text)
    assert state.step == 2 and state.tool_step_started and len(state.pending_calls) == 1
    await run_agent_loop(state, stream_tools=stream, stream_text=forbidden, dispatch=dispatch, on_text=on_text)
    assert provider_calls == 2 and dispatch_calls == 2 and state.step == 3
    assert not state.pending_calls and not state.tool_step_started


@pytest.mark.asyncio
async def test_reasoning_signature_and_redaction_are_kept_out_of_answer_text():
    from local_shell_mcp.webui.providers import ModelThought

    state = AgentLoopState(AgentContext(profile(), [{"name": "file_read"}]), [{"role": "user", "content": "trace"}])

    async def stream(*args, **kwargs):
        yield ModelThought("thinking", text="step-one")
        yield ModelThought("thinking", text=" step-two")
        yield ModelThought("signature", signature="signed-reasoning")
        yield ModelThought("redacted_thinking", data="redacted-by-provider")
        yield ModelThought("thinking", text="separate")
        yield "final answer"
        yield ModelToolCall("read", "file_read", {"path": "test.txt"}, {"thoughtSignature": "gemini-sig"})

    async def dispatch(calls, current):
        return ToolBatchOutput([{"role": "tool", "tool_call_id": "read", "content": "done"}],
                               next_context=None)

    async def stop(*args, **kwargs):
        yield "completed"

    output = []

    async def on_text(chunk):
        output.append(chunk)

    calls = 0

    async def model(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            async for part in stream(*args, **kwargs):
                yield part
        else:
            async for part in stop(*args, **kwargs):
                yield part

    await run_agent_loop(state, stream_tools=model, stream_text=forbidden,
                         dispatch=dispatch, on_text=on_text)
    first = state.messages[1]
    assert first["reasoning"] == [
        {"type": "thinking", "thinking": "step-one step-two", "signature": "signed-reasoning"},
        {"type": "redacted_thinking", "data": "redacted-by-provider"},
        {"type": "thinking", "thinking": "separate"},
    ]
    assert first["tool_calls"][0]["provider_data"]["thoughtSignature"] == "gemini-sig"
    assert first["content"] == "final answer"
    assert output == ["final answer", "completed"]
    assert state.messages[-1]["content"] == "completed"


@pytest.mark.asyncio
async def test_default_thirty_retries_keep_one_model_turn_and_emit_status(monkeypatch):
    from local_shell_mcp.webui import agent_runtime

    assert agent_runtime.DEFAULT_MODEL_MAX_RETRIES == 30
    assert agent_runtime._MODEL_RETRY_DELAYS == (1, 2, 4, 8, 16) + (30,) * 25
    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (0,) * 30)
    state = AgentLoopState(AgentContext(profile(), []), [])
    attempts = 0
    notices = []

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 30:
            request = httpx.Request('POST', 'https://example.invalid/chat')
            raise httpx.HTTPStatusError('gateway timeout', request=request,
                                        response=httpx.Response(504, request=request))
        yield 'ok'

    async def notice(*args):
        notices.append(args)

    await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                         dispatch=forbidden, on_text=lambda _: asyncio.sleep(0),
                         on_model_retry=notice)
    assert attempts == 31 and state.model_turn == 1
    assert notices == [(i, 30, 0, 504) for i in range(1, 31)]
    assert state.messages[-1]['content'] == 'ok'


@pytest.mark.parametrize('preferences,expected', [
    ({}, None),
    ({'modelMaxRetries': None}, None),
    ({'modelMaxRetries': 0}, 0),
    ({'modelMaxRetries': 100}, 100),
    ({'modelMaxRetries': 31}, 31),
    ({'modelMaxRetries': -1}, 30),
    ({'modelMaxRetries': 101}, 30),
    ({'modelMaxRetries': True}, 30),
    ({'modelMaxRetries': 1.5}, 30),
    ({'modelMaxRetries': '30'}, 30),
    (None, None),
])
def test_model_retry_preference_and_extended_backoff(preferences, expected):
    from local_shell_mcp.webui import agent_runtime

    retries = agent_runtime.model_max_retries(preferences)
    assert retries == expected
    delays = agent_runtime._model_retry_delays(retries)
    assert len(delays) == (
        agent_runtime.DEFAULT_MODEL_MAX_RETRIES if retries is None else retries
    )
    if retries is None:
        assert delays == agent_runtime._MODEL_RETRY_DELAYS
    elif retries == 100:
        assert delays == (1, 2, 4, 8, 16) + (30,) * 95


@pytest.mark.parametrize('retries', [-1, 101, True, 1.5, '30'])
def test_runtime_rejects_invalid_retry_budget(retries):
    from local_shell_mcp.webui import agent_runtime

    with pytest.raises(ValueError, match='0 to 100'):
        agent_runtime._model_retry_delays(retries)


@pytest.mark.asyncio
@pytest.mark.parametrize('max_retries,expected_attempts', [(0, 1), (1, 2), (12, 13), (100, 101)])
async def test_explicit_model_retry_budget_controls_attempts(max_retries, expected_attempts, monkeypatch):
    from local_shell_mcp.webui import agent_runtime

    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (0,) * 100)
    attempts = 0

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise httpx.RemoteProtocolError('temporary upstream failure')
        yield 'unreachable'

    state = AgentLoopState(AgentContext(profile(), []), [])
    with pytest.raises(httpx.RemoteProtocolError):
        await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                             dispatch=forbidden, on_text=forbidden,
                             model_max_retries=max_retries)
    assert attempts == expected_attempts


@pytest.mark.parametrize('value,expected', [('45', 45), ('999', 120),
                                          ('0', 1), ('invalid', 1)])
def test_model_retry_after_is_bounded(value, expected):
    from local_shell_mcp.webui.agent_runtime import _model_retry_delay

    request = httpx.Request('POST', 'https://example.invalid/chat')
    error = httpx.HTTPStatusError('rate limit', request=request,
                                  response=httpx.Response(429, request=request,
                                                          headers={'Retry-After': value}))
    assert _model_retry_delay(error, 0) == expected


@pytest.mark.asyncio
async def test_http_400_retries_before_streaming_output(monkeypatch):
    from local_shell_mcp.webui import agent_runtime

    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (0,))
    state = AgentLoopState(AgentContext(profile(), []), [])
    attempts = 0
    notices = []

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            request = httpx.Request('POST', 'https://example.invalid/chat')
            response = httpx.Response(400, request=request, json={
                'error': {
                    'type': 'qoder_error',
                    'code': 400,
                    'message': 'All models failed',
                },
            })
            raise httpx.HTTPStatusError('all models failed', request=request, response=response)
        yield 'recovered'

    async def notice(*args):
        notices.append(args)

    await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                         dispatch=forbidden, on_text=lambda _: asyncio.sleep(0),
                         on_model_retry=notice)
    assert attempts == 2
    assert notices == [(1, 1, 0, 400)]
    assert state.messages[-1]['content'] == 'recovered'


@pytest.mark.asyncio
async def test_backoff_honors_steer_before_next_request(monkeypatch):
    from local_shell_mcp.webui import agent_runtime

    monkeypatch.setattr(agent_runtime, '_MODEL_RETRY_DELAYS', (30,))
    sleeps = []
    interrupt = False
    attempts = 0
    state = AgentLoopState(AgentContext(profile(), []), [])

    async def sleep(delay):
        nonlocal interrupt
        sleeps.append(delay)
        interrupt = True

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.RemoteProtocolError('gateway disconnected')
        yield 'continued'

    async def inject(current, boundary):
        nonlocal interrupt
        if boundary == 'preempt':
            interrupt = False
            current.messages.append({'role': 'user', 'content': 'steer'})
            return True
        return False

    async def on_text(_):
        pass

    monkeypatch.setattr(agent_runtime.asyncio, 'sleep', sleep)
    await run_agent_loop(state, stream_tools=forbidden, stream_text=stream,
                         dispatch=forbidden, on_text=on_text,
                         should_preempt=lambda: interrupt, inject_controls=inject)
    assert sleeps == [1]
    assert attempts == 2
    assert state.messages[-1]['content'] == 'continued'
@pytest.mark.asyncio
async def test_unusable_stream_tool_call_is_reported_to_the_model_not_fatal():
    """A truncated provider tool call must not end the generation."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools), [{"role": "user", "content": "read"}])
    turns = []
    dispatched = []
    text = []

    async def stream(*args, **kwargs):
        turns.append(kwargs)
        if len(turns) == 1:
            yield "Checking"
            raise ModelToolCallError("Invalid JSON in model tool call",
                                     diagnostics=("Argument characters: 667",))
        if len(turns) == 2:
            yield "Retrying"
            yield ModelToolCall("call-1", "file_read", {"path": "/tmp/a"})
            return
        yield "done"

    async def dispatch(calls, current):
        dispatched.extend(call.call_id for call in calls)
        return ToolBatchOutput([{"role": "tool", "tool_call_id": calls[0].call_id,
                                 "content": "file contents"}])

    async def on_text(chunk):
        text.append(chunk)

    messages = await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                                    dispatch=dispatch, on_text=on_text)
    assert len(turns) == 3
    assert dispatched == ["call-1"]
    assert text == ["Checking", "Retrying", "done"]
    notes = [m for m in messages if m.get("source") == "tool_call_recovery"]
    assert len(notes) == 1 and notes[0]["role"] == "user"
    assert "Invalid JSON in model tool call" in notes[0]["content"]
    # The rejected turn must not leave an unanswered tool call in history.
    requested = [call.get("id") for m in messages if isinstance(m.get("tool_calls"), list)
                 for call in m["tool_calls"]]
    answered = [m.get("tool_call_id") for m in messages if m.get("role") == "tool"]
    assert requested == ["call-1"] and answered == ["call-1"]
    assert messages[-1]["content"] == "done"


@pytest.mark.asyncio
async def test_unusable_dispatch_batch_keeps_streamed_text_and_retries():
    """A batch the dispatcher rejects before any side effect is recoverable."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools), [{"role": "user", "content": "read"}])
    turns = []
    executed = []
    text = []

    async def stream(*args, **kwargs):
        turns.append(kwargs)
        if len(turns) == 1:
            yield "partial answer"
            # Duplicate call IDs: rejected before any tool runs.
            yield ModelToolCall("dup", "file_read", {"path": "/tmp/a"})
            yield ModelToolCall("dup", "file_read", {"path": "/tmp/b"})
        elif len(turns) == 2:
            yield "retrying"
            yield ModelToolCall("ok", "file_read", {"path": "/tmp/a"})
        else:
            yield "done"

    async def dispatch(calls, current):
        ids = [call.call_id for call in calls]
        if len(set(ids)) != len(ids):
            raise ModelToolCallError("Tool call IDs must be non-empty and unique")
        executed.extend(ids)
        return ToolBatchOutput([{"role": "tool", "tool_call_id": ids[0], "content": "file contents"}])

    async def on_text(chunk):
        text.append(chunk)

    messages = await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                                    dispatch=dispatch, on_text=on_text)
    assert len(turns) == 3
    # The duplicate batch never executed a single tool.
    assert executed == ["ok"]
    assert text == ["partial answer", "retrying", "done"]
    assert not any(isinstance(m.get("tool_calls"), list)
                   and any(call.get("id") == "dup" for call in m["tool_calls"])
                   for m in messages)
    assert any(m.get("source") == "tool_call_recovery" for m in messages)
    assert messages[-1]["content"] == "done"


@pytest.mark.asyncio
async def test_repeated_unusable_tool_calls_stop_the_run():
    """A provider that never produces a usable call must not loop forever."""
    from local_shell_mcp.webui import agent_runtime
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools), [{"role": "user", "content": "read"}])
    attempts = 0

    async def stream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise ModelToolCallError("Invalid JSON in model tool call")
        yield "unreachable"

    async def on_text(_):
        pass

    with pytest.raises(ModelToolCallError, match="Invalid JSON in model tool call"):
        await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                             dispatch=forbidden, on_text=on_text)
    assert attempts == agent_runtime._MAX_UNUSABLE_TOOL_CALL_TURNS + 1


@pytest.mark.asyncio
async def test_a_usable_batch_resets_the_unusable_turn_budget():
    """Three unrelated rejected calls spread over a long run must not abort it."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools), [{"role": "user", "content": "read"}])
    plan = ["reject", "ok", "reject", "ok", "reject", "ok", "final"]
    index = 0
    executed = []

    async def stream(*args, **kwargs):
        nonlocal index
        step = plan[index]
        index += 1
        if step == "reject":
            raise ModelToolCallError("Invalid JSON in model tool call")
        if step == "ok":
            yield ModelToolCall(f"call-{index}", "file_read", {"path": f"/tmp/{index}"})
            return
        yield "finished"

    async def dispatch(calls, current):
        executed.extend(call.call_id for call in calls)
        return ToolBatchOutput([{"role": "tool", "tool_call_id": calls[0].call_id,
                                 "content": "file contents"}])

    async def on_text(_):
        pass

    messages = await run_agent_loop(state, stream_tools=stream, stream_text=stream,
                                    dispatch=dispatch, on_text=on_text)
    assert len(executed) == 3
    assert messages[-1]["content"] == "finished"


@pytest.mark.asyncio
async def test_recovery_keeps_settled_calls_and_covers_the_durable_boundary():
    """A resumed batch may carry settled calls; their requests must survive."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools), [{"role": "user", "content": "read"}])
    # A resumed checkpoint already holds a result for one call of the batch.
    state.messages.append({"role": "assistant", "content": None, "tool_calls": [
        {"id": "settled", "type": "function", "function": {"name": "file_read", "arguments": "{}"}}]})
    state.messages.append({"role": "tool", "tool_call_id": "settled", "content": "already done"})
    state.pending_calls = [ModelToolCall("settled", "file_read", {}),
                           ModelToolCall("fresh", "file_read", {"path": "/tmp/b"})]
    state.tool_step_started = True
    boundaries = []
    saved = []

    async def dispatch(calls, current):
        raise ModelToolCallError("Tool call IDs must be non-empty and unique")

    async def on_boundary(current, boundary):
        boundaries.append(boundary)
        return False

    async def save(current, calls):
        saved.append(list(calls))

    async def stream(*args, **kwargs):
        yield "final"

    await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                         dispatch=dispatch, on_text=lambda _: asyncio.sleep(0),
                         on_boundary=on_boundary, save_state=save)
    # The settled call keeps both its request and its result; the fresh one is
    # gone, so no request is left unanswered.
    assert [call["id"] for m in state.messages if isinstance(m.get("tool_calls"), list)
            for call in m["tool_calls"]] == ["settled"]
    assert [m.get("tool_call_id") for m in state.messages if m.get("role") == "tool"] == ["settled"]
    assert boundaries == ["stream", "terminal"]
    assert saved and saved[-1] == []
    assert state.messages[-1]["content"] == "final"


@pytest.mark.asyncio
async def test_unusable_stream_turn_with_no_text_records_only_the_note():
    """A tool-only broken turn must not append an empty assistant message."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools), [{"role": "user", "content": "read"}])
    turns = []

    async def stream(*args, **kwargs):
        turns.append(1)
        if len(turns) == 1:
            raise ModelToolCallError("Incomplete model tool call")
        yield "recovered"

    messages = await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                                    dispatch=forbidden, on_text=lambda _: asyncio.sleep(0))
    assert len(turns) == 2
    # No assistant message with content=None was fabricated for the broken turn.
    assert [m for m in messages if m.get("role") == "assistant" and m.get("content") is None] == []
    assert any(m.get("source") == "tool_call_recovery" for m in messages)
    assert messages[-1]["content"] == "recovered"


@pytest.mark.asyncio
async def test_unusable_stream_turn_preserves_reasoning():
    """Reasoning streamed before a rejected call stays in history."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError
    from local_shell_mcp.webui.providers import ModelThought

    tools = [{"type": "function", "function": {"name": "file_read"}}]
    state = AgentLoopState(AgentContext(profile(), tools), [{"role": "user", "content": "read"}])
    turns = []

    async def stream(*args, **kwargs):
        turns.append(1)
        if len(turns) == 1:
            yield ModelThought("thinking", text="planning")
            raise ModelToolCallError("Invalid JSON in model tool call")
        yield "recovered"

    messages = await run_agent_loop(state, stream_tools=stream, stream_text=forbidden,
                                    dispatch=forbidden, on_text=lambda _: asyncio.sleep(0))
    thinking = [m for m in messages if m.get("role") == "assistant" and m.get("reasoning")]
    assert len(thinking) == 1
    assert thinking[0]["reasoning"][0]["thinking"] == "planning"
