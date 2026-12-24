"""SSE tool-call decoding and end-to-end Python Agent policy enforcement."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from conftest import poll_until_deadline
from starlette.applications import Starlette

from local_shell_mcp.settings import get_settings
from local_shell_mcp.webui import generation_routes, misc_routes, routes
from local_shell_mcp.webui.lsm_tool_registry import call_tool
from local_shell_mcp.webui.provider_errors import ModelToolCallError
from local_shell_mcp.webui.providers import ModelToolCall, ProviderConfig, stream_model_with_tools


def _mock_sse(monkeypatch, frames):
    original = httpx.AsyncClient
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(200, text="\n\n".join(frames) + "\n\n", headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    return captured


@pytest.mark.asyncio
async def test_openai_fragmented_function_call_stream(monkeypatch):
    sent = _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"content":"Checking ","tool_calls":[{"index":0,"id":"call_0","function":{"name":"file_","arguments":"{\\"path\\":\\""}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"list","arguments":".\\"}"}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "local", "http://127.0.0.1:11434/v1/chat/completions", "")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    result = [item async for item in stream_model_with_tools(profile, [{"role": "user", "content": "ls"}], tools=tools)]
    assert result == ["Checking ", ModelToolCall("call_0", "file_list", {"path": "."})]
    body = json.loads(sent[0].content)
    assert body["tools"] == tools
    assert body["parallel_tool_calls"] is True
    assert "authorization" not in sent[0].headers


@pytest.mark.asyncio
@pytest.mark.parametrize("frames,message", [
    (['data: {"choices":[{"delta":{"tool_calls":[{"index":-1,"id":"a"}]}}]}'], "index"),
    (['data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":{"name":"file_list","arguments":"{broken"}}]}}]}'], "JSON"),
    (['data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":{"name":"file_list","arguments":"[1,2]"}}]}}]}'], "object"),
    (['data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"file_list","arguments":"{}"}}]}}]}'], "Incomplete"),
])
async def test_invalid_model_tool_calls_do_not_dispatch(monkeypatch, frames, message):
    _mock_sse(monkeypatch, frames)
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    with pytest.raises(ModelToolCallError, match=message):
        [item async for item in stream_model_with_tools(profile, [], tools=[{"type": "function"}])]


@pytest.mark.asyncio
async def test_truncated_tool_call_reports_provider_output_limit(monkeypatch):
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":'
        '{"name":"run_shell","arguments":"{\\"command\\":\\"git status"}}]}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "run_shell"}}]
    with pytest.raises(ModelToolCallError) as error:
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]
    assert "truncated by the provider output limit" in str(error.value)
    diagnostics = dict(line.split(": ", 1) for line in error.value.diagnostics)
    assert diagnostics["Finish reason"] == "length"
    assert diagnostics["Tool name"] == "run_shell"
    assert diagnostics["Provider stream closed"] == "yes"
    assert "JSON error" in diagnostics
    # Model arguments can echo user data; they must never reach the diagnostics.
    assert "git status" not in str(error.value) + " ".join(error.value.diagnostics)


@pytest.mark.asyncio
async def test_tool_call_without_done_marker_is_reported_as_incomplete(monkeypatch):
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":'
        '{"name":"run_shell","arguments":"{\\"command\\":\\"ls"}}]}}]}',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "run_shell"}}]
    with pytest.raises(ModelToolCallError) as error:
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]
    assert "stream ended before the tool call was complete" in str(error.value)
    diagnostics = dict(line.split(": ", 1) for line in error.value.diagnostics)
    assert diagnostics["Finish reason"] == "unknown"
    assert diagnostics["Provider stream closed"] == "no"


@pytest.mark.asyncio
async def test_complete_tool_call_after_length_finish_reason_still_dispatches(monkeypatch):
    # A provider may report a text-only length stop and then close. A complete
    # tool call in the same stream is still usable.
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":'
        '{"name":"file_list","arguments":"{\\"path\\":\\".\\"}"}}]}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    result = [item async for item in stream_model_with_tools(profile, [], tools=tools)]
    assert result == [ModelToolCall("call_1", "file_list", {"path": "."})]


@pytest.mark.asyncio
async def test_object_tool_arguments_from_compatible_gateway(monkeypatch):
    # Some OpenAI-compatible gateways send a complete object instead of the
    # documented JSON string. Repr() produced unparseable Python syntax.
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":'
        '{"name":"file_list","arguments":{"path":"."}}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    result = [item async for item in stream_model_with_tools(profile, [], tools=tools)]
    assert result == [ModelToolCall("call_1", "file_list", {"path": "."})]


@pytest.mark.asyncio
async def test_non_string_non_object_tool_arguments_are_rejected(monkeypatch):
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":'
        '{"name":"file_list","arguments":7}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    with pytest.raises(ModelToolCallError, match="must be a JSON string or object"):
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]


@pytest.mark.asyncio
async def test_oversized_tool_arguments_are_rejected(monkeypatch):
    from local_shell_mcp.webui import providers

    payload = json.dumps({"command": "x" * (providers._MAX_TOOL_ARGUMENTS + 1)})
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":'
        '{"name":"run_shell","arguments":' + json.dumps(payload) + '}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "run_shell"}}]
    with pytest.raises(ModelToolCallError, match="exceed the supported size"):
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]


@pytest.mark.asyncio
async def test_unadvertised_tool_name_is_not_echoed_in_diagnostics(monkeypatch):
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":'
        '{"name":"secret_tool","arguments":"{broken"}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    with pytest.raises(ModelToolCallError) as error:
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]
    diagnostics = dict(line.split(": ", 1) for line in error.value.diagnostics)
    assert diagnostics["Tool name"] == "(not an advertised tool)"
    assert "secret_tool" not in str(error.value) + " ".join(error.value.diagnostics)


@pytest.mark.asyncio
async def test_background_generation_honors_explicit_machine_disable_and_reenable(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "local_shell_mcp.webui.machine_permissions._registered_defaults",
        lambda: {"local": "write"},
    )
    (tmp_path / "hello.txt").write_text("read-only sample")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "false")
    monkeypatch.delenv("LOCAL_SHELL_MCP_STATE_BACKEND", raising=False)
    get_settings.cache_clear()
    calls = []

    async def model(*_args, **kwargs):
        calls.append(kwargs)
        history = _args[1]
        tools = {item["function"]["name"] for item in kwargs["tools"]}
        if "file_list" not in tools:
            assert tools == {"session_manage", "plan_manage"}
            yield "Native tools are disabled."
        elif any(row.get("role") == "tool" for row in history):
            assert "hello.txt" in history[-1]["content"]
            yield "I found hello.txt."
        else:
            yield ModelToolCall("tool_1", "file_list", {"path": "."})

    monkeypatch.setattr(generation_routes, "provider_config", lambda *_: ProviderConfig(
        "openai", "mock", "http://127.0.0.1:11434/v1/chat/completions", "",
    ))
    monkeypatch.setattr(generation_routes, "stream_model_with_tools", model)
    app = Starlette(routes=[*generation_routes.generation_routes(), *routes.webui_routes(), *misc_routes.misc_routes()])
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            cid = (await client.post("/api/convos", json={"title": "Test"})).json()["conversationId"]
            from local_shell_mcp.webui.routes import _repo

            # Full access is the default; explicit per-chat deny still wins.
            _repo().save_setting("local", "agent.machine_policy.conversation." + cid,
                                 {"local": "none"})
            deny = await client.post("/api/agents/chat", json={"conversationId": cid, "text": "Before permission"})
            assert deny.status_code == 202
            for _ in poll_until_deadline():
                if (await client.get(f"/api/agents/chat/status/{cid}")).json().get("status") == "complete":
                    break
                await asyncio.sleep(.02)
            assert len(calls) == 1
            prefs = {"web": True, "lsm": True, "mcp": False, "memory": False,
                     "machines": {"local": "read"}}
            response = await client.put(f"/api/lsm/preferences/{cid}", json=prefs)
            assert response.status_code == 200
            new = await client.post("/api/agents/chat", json={"conversationId": cid, "text": "List files"})
            assert new.status_code == 202
            for _ in poll_until_deadline():
                outcome = (await client.get(f"/api/agents/chat/status/{cid}")).json()
                if outcome.get("status") in {"complete", "error"}:
                    break
                await asyncio.sleep(.02)
            assert outcome["status"] == "complete"
            assert len(calls) == 3
            assert (await client.get(f"/api/messages/{cid}")).json()[-1]["text"] == "I found hello.txt."
            generation = generation_routes._generation_store().latest("local", cid)
            events = generation_routes._generation_store().events("local", generation.run_id)
            assert any(event.get("data", {}).get("type") == "tool_calls" for _, event in events)
            assert all("read-only sample" not in str(event) for _, event in events)
    finally:
        await generation_routes.shutdown_generations()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_tool_policy_is_rechecked_before_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    get_settings.cache_clear()
    try:
        from local_shell_mcp.webui.routes import _repo

        _repo().save_setting("local", "agent.machine_policy.global", {"local": "none"})
        with pytest.raises((PermissionError, KeyError)):
            await call_tool("local", "abc", ModelToolCall("1", "file_read", {"path": "x"}),
                            granted_scopes={"shell:read"})
        _repo().save_setting("local", "agent.machine_policy.global", {"local": "read"})
        with pytest.raises((PermissionError, KeyError)):
            await call_tool("local", "abc", ModelToolCall("1", "mcp_tool_call", {}),
                            granted_scopes={"shell:read"})
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_limited_oauth_scopes_allow_text_chat_but_not_native_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "oauth")
    monkeypatch.delenv("LOCAL_SHELL_MCP_STATE_BACKEND", raising=False)
    get_settings.cache_clear()
    from local_shell_mcp.sqlite_store import shared_database
    from local_shell_mcp.webui.storage import WorkspaceRepository

    repository = WorkspaceRepository(shared_database(get_settings().state_dir.resolve()))
    cid = repository.create_conversation("alice", {"title": "Private files"})["conversationId"]
    repository.save_setting("alice", "agent.machine_policy.conversation." + cid, {"local": "read"})
    monkeypatch.setattr(generation_routes, "provider_config", lambda *_: ProviderConfig(
        "openai", "mock", "http://127.0.0.1:11434/v1/chat/completions", "",
    ))
    observed = []

    async def text_model(*_args, **kwargs):
        observed.extend(item["function"]["name"] for item in kwargs["tools"])
        yield "Text-only conversation succeeds."

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", text_model)
    app = Starlette(routes=generation_routes.generation_routes())

    async def principal(scope, receive, send):
        scope.setdefault("state", {})["principal"] = SimpleNamespace(
            subject="alice", claims={"scope": "", "auth": "oauth"},
        )
        await app(scope, receive, send)

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=principal), base_url="http://test") as client:
            response = await client.post("/api/agents/chat", json={"conversationId": cid, "text": "read secret"})
            assert response.status_code == 202
            for _ in poll_until_deadline():
                status = (await client.get(f"/api/agents/chat/status/{cid}")).json()
                if status["status"] in {"complete", "error"}:
                    break
                await asyncio.sleep(.02)
            assert status["status"] == "complete"
            assert "file_read" not in observed
            assert "run_shell" not in observed
            with pytest.raises(PermissionError, match="shell:read"):
                await call_tool("alice", cid, ModelToolCall("read", "file_read", {"path": "secret"}),
                                granted_scopes=set())
            with shared_database(get_settings().state_dir.resolve()).connect() as db:
                assert db.execute("SELECT count(*) FROM runs WHERE conversation_id=?", (cid,)).fetchone()[0] == 1
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_revoking_tool_permission_while_model_streams_prevents_filesystem_access(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    get_settings.cache_clear()
    from local_shell_mcp.webui.routes import _repo

    owner, cid = "local", "temporary_conversation"
    _repo().save_setting(owner, "agent.machine_policy.conversation." + cid, {"local": "read"})
    _repo().save_setting(owner, "agent.machine_policy.conversation." + cid, {"local": "none"})
    try:
        with pytest.raises((PermissionError, KeyError)):
            await call_tool(owner, cid, ModelToolCall("tool-a", "file_list", {"path": "."}),
                                granted_scopes={"shell:read"})
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", ['{"path": NaN}', '{"path": Infinity}', '{"path": -Infinity}'])
async def test_non_standard_json_constants_never_reach_a_tool_call(monkeypatch, arguments):
    """NaN/Infinity would abort approval payloads and replay checks far later."""
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":'
        '{"name":"file_list","arguments":' + json.dumps(arguments) + '}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    with pytest.raises(ModelToolCallError, match="Invalid JSON in model tool call"):
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]


@pytest.mark.asyncio
async def test_no_tool_call_is_released_from_a_batch_that_fails_validation(monkeypatch):
    """A broken sibling must not let a valid call dispatch from the same turn."""
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":['
        '{"index":0,"id":"good","function":{"name":"file_list","arguments":"{\\"path\\":\\".\\"}"}},'
        '{"index":1,"id":"bad","function":{"name":"file_list","arguments":"{broken"}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    received = []
    with pytest.raises(ModelToolCallError):
        async for item in stream_model_with_tools(profile, [], tools=tools):
            received.append(item)
    assert not any(isinstance(item, ModelToolCall) for item in received)


@pytest.mark.asyncio
async def test_unusable_tool_call_still_reports_confirmed_usage(monkeypatch):
    """Token accounting must not be lost when a turn cannot be used."""
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":'
        '{"name":"file_list","arguments":"{broken"}}]}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":7}}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    received = []
    with pytest.raises(ModelToolCallError):
        async for item in stream_model_with_tools(profile, [], tools=tools):
            received.append(item)
    usage = [item for item in received if not isinstance(item, (str, ModelToolCall))]
    assert usage and usage[0].input_tokens == 11 and usage[0].output_tokens == 7


@pytest.mark.asyncio
async def test_deeply_nested_arguments_are_rejected_not_crashing(monkeypatch):
    """The decoder's recursion guard must become an unusable-call error."""
    nested = '{"a":' * 100_000 + '1' + '}' * 100_000
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":'
        '{"name":"file_list","arguments":' + json.dumps(nested) + '}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    with pytest.raises(ModelToolCallError):
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]


@pytest.mark.asyncio
async def test_arguments_sent_as_an_object_are_serialized_not_repred(monkeypatch):
    """Some gateways send decoded arguments; NaN inside must still be rejected."""
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":'
        '{"name":"file_list","arguments":{"path":"."}}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    result = [item async for item in stream_model_with_tools(profile, [], tools=tools)]
    assert result == [ModelToolCall("call", "file_list", {"path": "."})]


@pytest.mark.asyncio
async def test_arguments_sent_as_a_non_string_non_object_are_unusable(monkeypatch):
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":'
        '{"name":"file_list","arguments":7}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    with pytest.raises(ModelToolCallError, match="JSON string or object"):
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]


@pytest.mark.asyncio
async def test_oversized_arguments_are_rejected_while_draining(monkeypatch):
    """The size ceiling must reject without buffering the rest of the turn."""
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":'
        '{"name":"file_list","arguments":"{\\"path\\":\\"' + "x" * (1024 * 1024 + 8) + '\\"}"}}]}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    with pytest.raises(ModelToolCallError) as error:
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]
    assert "exceed the supported size" in str(error.value)
    # The stream was drained for diagnostics, so the output limit is visible.
    assert any("Finish reason: length" in line for line in error.value.diagnostics)


@pytest.mark.asyncio
async def test_a_rejected_turn_stops_accumulating_further_arguments(monkeypatch):
    """After a rejection, later fragments must not grow the buffered arguments."""
    _mock_sse(monkeypatch, [
        'data: {"choices":[{"delta":{"tool_calls":[{"index":-1,"id":"a"}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call","function":'
        '{"name":"file_list","arguments":"{\\"path\\":\\".\\"}"}}]}}]}',
        'data: [DONE]',
    ])
    profile = ProviderConfig("openai", "mock", "https://api.example.test/chat/completions", "secret")
    tools = [{"type": "function", "function": {"name": "file_list"}}]
    with pytest.raises(ModelToolCallError, match="index"):
        [item async for item in stream_model_with_tools(profile, [], tools=tools)]
