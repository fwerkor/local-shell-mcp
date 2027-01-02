"""Model/tools graph-node loop derived from agents Graph.ts createAgentWorkflow.

The graph is START -> agent -> tools -> agent, or agent -> END. Transport,
ToolNode dispatch, human interruptions and checkpoint storage are injected by
LSM rather than maintaining separate provider or machine execution systems.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any

from .provider_errors import ModelToolCallError, ProviderStreamError
from .providers import ModelThought, ModelToolCall, ModelUsage, ProviderConfig
from .semantic_index import SemanticSnapshot

log = logging.getLogger(__name__)


class RuntimeSafetyError(PermissionError):
    """A revoked grant or execution boundary stops the complete run."""


class AgentSuspended(Exception):
    """A durable human interrupt has been saved; leave the generation parked."""


# A provider that keeps emitting unusable tool calls must not spin forever.
# The model is told about every rejected call and given this many turns to
# recover before the run stops instead of writing unbounded durable events.
_MAX_UNUSABLE_TOOL_CALL_TURNS = 3


def _unusable_tool_call_notice(error: ModelToolCallError) -> str:
    """Describe a rejected tool call without echoing the model's own text."""
    return (
        "The previous tool call could not be used and was not executed "
        f"({error}). Re-issue it as one complete call with valid JSON arguments "
        "matching the advertised tool schema, or answer without calling a tool."
    )


def _unusable_tool_call_message(error: ModelToolCallError) -> dict[str, Any]:
    """Record the rejection as a user-role note, never as assistant/tool text.

    A rejected call has no tool_call_id, so it cannot become a `tool` message.
    An assistant message claiming a call that never happened would leave the
    next request with an unanswered tool call, which every provider rejects.
    """
    return {"role": "user", "source": "tool_call_recovery",
            "content": _unusable_tool_call_notice(error)}


def _drop_rejected_tool_calls(messages: list[dict], call_ids: set[str]) -> None:
    """Remove unanswered tool-call requests in place, preserving message identity.

    The graph reducer keys messages by their ``id``; replacing a dictionary
    would make it append a duplicate instead of updating the original. A call
    that already has a result is left alone: a resumed batch can carry settled
    calls, and dropping their requests would orphan the results.
    """
    answered = {message.get("tool_call_id") for message in messages
                if isinstance(message, dict) and message.get("role") == "tool"}
    for message in messages:
        if not isinstance(message, dict):
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        kept = [call for call in calls
                if not (isinstance(call, dict) and call.get("id") in call_ids
                        and call.get("id") not in answered)]
        if len(kept) == len(calls):
            continue
        if kept:
            message["tool_calls"] = kept
        else:
            message.pop("tool_calls", None)


DEFAULT_MODEL_MAX_RETRIES = 30
MAX_MODEL_RETRIES = 100
_MODEL_RETRY_DELAYS = (1, 2, 4, 8, 16) + (30,) * (DEFAULT_MODEL_MAX_RETRIES - 5)
_MAX_RETRY_AFTER = 120


def model_max_retries(preferences: object) -> int | None:
    """Return an explicit, validated preference, or None for the runtime default."""
    if not isinstance(preferences, dict) or preferences.get("modelMaxRetries") is None:
        return None
    value = preferences["modelMaxRetries"]
    if type(value) is int and 0 <= value <= MAX_MODEL_RETRIES:
        return value
    return DEFAULT_MODEL_MAX_RETRIES


def _model_retry_delays(max_retries: int | None = None) -> tuple[int, ...]:
    if max_retries is None:
        return _MODEL_RETRY_DELAYS
    if type(max_retries) is not int or not 0 <= max_retries <= MAX_MODEL_RETRIES:
        raise ValueError("Model retry count must be an integer from 0 to 100")
    if max_retries <= len(_MODEL_RETRY_DELAYS):
        return _MODEL_RETRY_DELAYS[:max_retries]
    return _MODEL_RETRY_DELAYS + (_MODEL_RETRY_DELAYS[-1],) * (
        max_retries - len(_MODEL_RETRY_DELAYS)
    )


def _model_retry_delay(
    error: Exception, attempt: int, delays: tuple[int, ...] | None = None,
) -> float:
    from datetime import datetime
    from email.utils import parsedate_to_datetime

    import httpx

    delay = (_MODEL_RETRY_DELAYS if delays is None else delays)[attempt]
    if isinstance(error, ProviderStreamError):
        # Parallel children should not all reconnect on the same boundary.
        import random

        return delay * random.uniform(1.0, 1.25)
    if isinstance(error, httpx.HTTPStatusError):
        value = error.response.headers.get("Retry-After")
        if value:
            try:
                seconds = int(value)
            except ValueError:
                try:
                    date = parsedate_to_datetime(value)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=UTC)
                    seconds = (date - datetime.now(UTC)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    return delay
            delay = max(delay, min(_MAX_RETRY_AFTER, seconds))
    return delay


# A model that keeps re-issuing the same call and receiving the same result is
# making no progress. Stop the run instead of streaming one durable event per
# iteration; an unbounded loop otherwise writes without limit to SQLite.
_MAX_REPEATED_TOOL_BATCHES = 2


def _tool_batch_signature(calls: list[ModelToolCall], results: list[dict]) -> str:
    """Fingerprint one tool round-trip: requested calls plus delivered results."""
    payload = json.dumps(
        {
            "calls": [[call.name, call.arguments] for call in calls],
            "results": results,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _retryable_model_error(error: Exception) -> bool:
    """Retry transient transport failures and retryable HTTP/provider failures."""
    import httpx

    from .provider_plugins.runtime import PluginError
    from .virtual_channels import VirtualUnavailable

    if isinstance(error, VirtualUnavailable):
        return True
    if isinstance(error, (PluginError, ProviderStreamError)):
        return error.retryable

    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in {400, 408, 429, 500, 502, 503, 504, 524, 529}
    return isinstance(error, (
        httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError,
        httpx.ReadTimeout, httpx.RemoteProtocolError, httpx.PoolTimeout,
        httpx.WriteError, httpx.WriteTimeout,
    ))


@dataclass
class AgentContext:
    profile: ProviderConfig
    tools: list[dict]
    parameters: dict = field(default_factory=dict)
    recursion_limit: int | None = None
    tool_end: bool = False
    agent: dict | None = None
    compaction_semantic_index: SemanticSnapshot | None = None


@dataclass
class AgentLoopState:
    context: AgentContext
    messages: list[dict]
    step: int = 0
    model_turn: int = 0
    pending_calls: list[ModelToolCall] = field(default_factory=list)
    tool_step_started: bool = False
    completed: bool = False
    graph_commands: list[dict] = field(default_factory=list)
    provider_projection: list[dict] | None = None
    repeated_tool_batches: int = 0
    last_tool_batch: str | None = None


@dataclass
class ToolBatchOutput:
    messages: list[dict]
    next_context: AgentContext | None = None
    replace_messages: list[dict] | None = None
    graph_commands: list[dict] = field(default_factory=list)


async def run_agent_loop(
    state: AgentLoopState,
    *,
    stream_tools: Callable[..., AsyncIterator[str | ModelToolCall]],
    stream_text: Callable[..., AsyncIterator[str]],
    dispatch: Callable[[list[ModelToolCall], AgentLoopState], Awaitable[ToolBatchOutput]],
    on_text: Callable[[str], Awaitable[None]],
    on_thought: Callable[[str], Awaitable[None]] | None = None,
    save_state: Callable[[AgentLoopState, list[ModelToolCall]], Awaitable[None]] | None = None,
    before_model: Callable[[AgentLoopState], Awaitable[None]] | None = None,
    on_model_usage: Callable[[ModelUsage, AgentLoopState], Awaitable[None]] | None = None,
    project_messages: Callable[[AgentLoopState], list[dict]] | None = None,
    preflight_calls: Callable[[list[ModelToolCall], AgentLoopState], list[ModelToolCall]] | None = None,
    inject_controls: Callable[[AgentLoopState, str], Awaitable[bool]] | None = None,
    should_preempt: Callable[[], bool] | None = None,
    on_boundary: Callable[[AgentLoopState, str], Awaitable[bool]] | None = None,
    on_stream_chunk: Callable[[], Awaitable[bool]] | None = None,
    on_model_retry: Callable[[int, int, float, int | None], Awaitable[None]] | None = None,
    model_max_retries: int | None = None,
) -> list[dict]:
    if state.completed:
        return state.messages
    # Consecutive model turns whose tool calls could not be used at all. Reset
    # whenever a usable batch dispatches, so a long run is not aborted by three
    # unrelated rejected calls spread over its lifetime.
    unusable_turns = 0
    while True:
        if state.pending_calls:
            context = state.context
            if not state.tool_step_started:
                if context.recursion_limit is not None and state.step >= context.recursion_limit:
                    raise ValueError("Recursion limit reached without hitting a stop condition")
                state.step += 1
                state.tool_step_started = True
                if save_state is not None:
                    await save_state(state, state.pending_calls)
            try:
                output = await dispatch(state.pending_calls, state)
            except ModelToolCallError as error:
                # The dispatcher validates a whole batch before any side effect,
                # so nothing ran. Keep the streamed text, but drop the tool
                # calls: an assistant message requesting calls that never
                # receive results is rejected by every provider on the next turn.
                unusable_turns += 1
                if unusable_turns > _MAX_UNUSABLE_TOOL_CALL_TURNS:
                    raise
                _drop_rejected_tool_calls(
                    state.messages, {call.call_id for call in state.pending_calls})
                state.messages.append(_unusable_tool_call_message(error))
                state.pending_calls = []
                state.tool_step_started = False
                state.completed = False
                if on_boundary is not None:
                    await on_boundary(state, "stream")
                if save_state is not None:
                    await save_state(state, [])
                if inject_controls is not None:
                    await inject_controls(state, "preempt")
                continue
            unusable_turns = 0
            signature = _tool_batch_signature(state.pending_calls, output.messages)
            if signature == state.last_tool_batch:
                state.repeated_tool_batches += 1
            else:
                state.last_tool_batch = signature
                state.repeated_tool_batches = 0
            if state.repeated_tool_batches >= _MAX_REPEATED_TOOL_BATCHES:
                raise RuntimeSafetyError(
                    "The model repeated an identical tool call and received an "
                    "identical result without making progress; the run was "
                    "stopped to prevent an unbounded loop.",
                )
            if output.replace_messages is not None:
                state.messages = output.replace_messages
            state.messages.extend(output.messages)
            if output.next_context is not None:
                state.context = output.next_context
            injected = await on_boundary(state, "post_tools") if on_boundary else False
            state.pending_calls = []
            state.tool_step_started = False
            state.graph_commands = output.graph_commands
            # Detached task controls can arrive while a tool is running. Apply
            # them at the durable post-tool boundary before deciding whether
            # end_after_tools terminates the child.
            control_applied = await inject_controls(state, "tool") if inject_controls else False
            state.completed = bool(output.graph_commands) or (
                output.next_context is None and context.tool_end and not injected and not control_applied
            )
            if save_state is not None:
                await save_state(state, [])
            if state.completed:
                return state.messages
            continue
        if inject_controls is not None:
            await inject_controls(state, "tool")
        if state.context.recursion_limit is not None and state.step >= state.context.recursion_limit:
            raise ValueError("Recursion limit reached without hitting a stop condition")
        if before_model is not None:
            await before_model(state)
        context = state.context
        state.step += 1
        state.model_turn += 1
        params = context.parameters
        # Missing max tokens means no application-imposed output limit.
        max_tokens = next((params[key] for key in ("max_tokens", "maxTokens", "max_output_tokens", "maxOutputTokens")
                           if params.get(key) is not None), None)
        max_tokens = int(max_tokens) if isinstance(max_tokens, (int, float)) and not isinstance(max_tokens, bool) and max_tokens > 0 else None
        temperature = params.get("temperature")
        if temperature is not None:
            temperature = max(0.0, min(float(temperature), 2.0))
        top_p = next((params[key] for key in ("top_p", "topP") if params.get(key) is not None), None)
        if top_p is not None:
            top_p = max(0.0, min(float(top_p), 1.0))
        sampling = {"temperature": temperature}
        if max_tokens is not None:
            sampling["max_tokens"] = max_tokens
        if top_p is not None:
            sampling["top_p"] = top_p
        calls: list[ModelToolCall] = []
        text_parts: list[str] = []
        reasoning: list[dict] = []
        projected = project_messages(state) if project_messages else state.messages
        state.provider_projection = projected
        preempted = False
        unusable: ModelToolCallError | None = None
        # Retry only an *empty* model attempt. Text and complete tool proposals
        # are observable, so replaying them could duplicate output or actions.
        # A new model attempt keeps the graph turn and completed tool results.
        retry_delays = _model_retry_delays(model_max_retries)
        for attempt in range(len(retry_delays) + 1):
            received_event = False
            retry_delay = None
            source = stream_tools(context.profile, projected, tools=context.tools,
                                  **sampling) if context.tools else \
                stream_text(context.profile, projected, **sampling)
            try:
                async for item in source:
                    received_event = True
                    if isinstance(item, ModelToolCall):
                        calls.append(item)
                    elif isinstance(item, ModelUsage):
                        if on_model_usage is not None:
                            await on_model_usage(item, state)
                    elif isinstance(item, ModelThought):
                        if item.kind == 'thinking':
                            if reasoning and reasoning[-1].get('type') == 'thinking' and not reasoning[-1].get('signature'):
                                reasoning[-1]['thinking'] += item.text
                            else:
                                reasoning.append({'type': 'thinking', 'thinking': item.text,
                                                  **({"route_scope": item.provider_data["route_scope"]}
                                                     if (item.provider_data or {}).get("route_scope") else {})})
                            if item.text and on_thought is not None:
                                await on_thought(item.text)
                        elif item.kind == 'signature':
                            if reasoning and reasoning[-1].get('type') == 'thinking':
                                reasoning[-1]['signature'] = item.signature
                        elif item.kind == 'redacted_thinking':
                            reasoning.append({'type': 'redacted_thinking', 'data': item.data,
                                              **({"route_scope": item.provider_data["route_scope"]}
                                                 if (item.provider_data or {}).get("route_scope") else {})})
                        elif item.kind == 'responses_item' and item.provider_data:
                            reasoning.append({'type': 'responses_item', **item.provider_data})
                    elif item:
                        text_parts.append(item)
                        await on_text(item)
                    # Model streams may contain only tool calls. Both the durable
                    # user steer and detached-child interrupt can preempt these.
                    if ((should_preempt is not None and should_preempt()) or
                        (on_stream_chunk is not None and await on_stream_chunk())):
                        preempted = True
                        break
            except ModelToolCallError as error:
                # Unusable model output is not a transport failure and must not
                # be retried as one. Proposals already collected in this turn
                # were never dispatched, so drop them: keeping an assistant
                # message that requests calls without results would be rejected
                # by every provider on the next turn.
                unusable = error
                calls.clear()
            except Exception as error:
                if (attempt == len(retry_delays) or received_event
                        or not _retryable_model_error(error)):
                    raise
                # Honor revocation and user interrupts even during backoff.
                if ((should_preempt is not None and should_preempt()) or
                    (on_stream_chunk is not None and await on_stream_chunk())):
                    preempted = True
                    break
                import httpx

                retry_delay = _model_retry_delay(error, attempt, retry_delays)
                status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
                diagnostic = type(error).__name__
                log.warning("Model transport %s (HTTP %s) before first event; retry %d/%d in %.1fs (model=%s)",
                            diagnostic, status, attempt + 1, len(retry_delays),
                            retry_delay, context.profile.model)
            finally:
                close = getattr(source, "aclose", None)
                if close is not None:
                    await close()
            if retry_delay is None:
                break
            if on_model_retry is not None:
                await on_model_retry(attempt + 1, len(retry_delays), retry_delay, status)
            # Release the failed stream before waiting, and keep user steering
            # and permission revocation responsive throughout the backoff.
            remaining = retry_delay
            while remaining > 0:
                interval = min(remaining, 1)
                await asyncio.sleep(interval)
                remaining -= interval
                if ((should_preempt is not None and should_preempt()) or
                    (on_stream_chunk is not None and await on_stream_chunk())):
                    preempted = True
                    break
            if preempted:
                break
        # A steer can arrive between final SSE chunk and tool dispatch.
        if not preempted and ((should_preempt is not None and should_preempt()) or
                              (on_stream_chunk is not None and await on_stream_chunk())):
            preempted = True
        if unusable is not None:
            # Keep the visible text the model already produced, then tell it
            # why the call was rejected so it can re-issue a usable one.
            unusable_turns += 1
            if unusable_turns > _MAX_UNUSABLE_TOOL_CALL_TURNS:
                raise unusable
            partial: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
            if reasoning:
                partial["reasoning"] = reasoning
            if partial["content"] is not None or reasoning:
                state.messages.append(partial)
            state.messages.append(_unusable_tool_call_message(unusable))
            state.pending_calls = []
            state.tool_step_started = False
            state.completed = False
            if on_boundary is not None:
                await on_boundary(state, "stream")
            if save_state is not None:
                await save_state(state, [])
            if inject_controls is not None:
                await inject_controls(state, "preempt")
            continue
        if preempted:
            interrupted = {"role": "assistant", "content": "".join(text_parts) or None}
            if reasoning:
                interrupted["reasoning"] = reasoning
            state.messages.append(interrupted)
            state.pending_calls = []
            state.completed = False
            if on_boundary is not None:
                await on_boundary(state, "stream")
            if save_state is not None:
                await save_state(state, [])
            if inject_controls is not None:
                await inject_controls(state, "preempt")
            continue

        if calls and preflight_calls is not None:
            # Reject protected tool arguments before the model turn is saved.
            calls = preflight_calls(calls, state)
        message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
        if reasoning:
            message["reasoning"] = reasoning
        if calls:
            import json

            message["tool_calls"] = [
                {"id": call.call_id, "type": "function", **call.history_metadata(),
                 "function": {"name": call.name, "arguments": json.dumps(call.arguments)}}
                for call in calls
            ]
        state.messages.append(message)
        state.pending_calls = calls
        state.completed = not calls
        if not calls and on_boundary is not None and await on_boundary(state, "terminal"):
            state.completed = False
        if save_state is not None:
            await save_state(state, calls)
        if not calls:
            if inject_controls is not None and await inject_controls(state, "turn"):
                state.completed = False
                if save_state is not None:
                    await save_state(state, [])
            if state.completed:
                return state.messages
