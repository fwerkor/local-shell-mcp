"""Native provider wire protocols with real httpx SSE parsing and continuation."""
import json

import httpx
import pytest

from local_shell_mcp.webui.provider_tool_protocols import native_messages
from local_shell_mcp.webui.providers import (
    ModelThought,
    ModelToolCall,
    ProviderConfig,
    stream_model_with_tools,
)

TOOLS = [{"type": "function", "function": {"name": "file_read", "description": "Read file",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]


@pytest.fixture
def transport(monkeypatch):
    events = []
    requests = []
    original = httpx.AsyncClient
    def handle(request):
        requests.append((dict(request.headers), json.loads(request.content)))
        content = "".join("data: " + (event if isinstance(event, str) else json.dumps(event)) + "\n\n"
                          for event in events)
        return httpx.Response(200, text=content, headers={"content-type": "text/event-stream"})
    mock = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=mock, **kwargs))
    return events, requests


async def collect(provider, events, *, messages=None, temperature=None):
    return [event async for event in stream_model_with_tools(
        ProviderConfig(provider, "test", "https://provider.test/stream", "secret"),
        messages or [{"role": "system", "content": "Instructions"}, {"role": "user", "content": "Read a file"}],
        tools=TOOLS, temperature=temperature)]


@pytest.mark.parametrize("provider", ["anthropic", "google"])
async def test_native_tool_roundtrip_preserves_protocol_and_credentials(transport, provider):
    events, requests = transport
    if provider == "anthropic":
        events.extend([
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Checking"}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "tool-1", "name": "file_read", "input": {}}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path":'}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"a.txt"}'}},
            "[DONE]",
        ])
    else:
        events.extend([{"candidates": [{"content": {"parts": [
            {"text": "private thought", "thought": True}, {"text": "Checking"},
            {"functionCall": {"name": "file_read", "args": {"path": "a.txt"}}, "thoughtSignature": "signature"},
        ]}}]}, "[DONE]"])
    result = await collect(provider, events, temperature=0.3)
    if provider == "google":
        assert result[0] == ModelThought("thinking", text="private thought")
        result = result[1:]
    assert result[0] == "Checking"
    call = result[1]
    assert isinstance(call, ModelToolCall)
    assert call.name == "file_read" and call.arguments == {"path": "a.txt"}
    headers, body = requests[-1]
    assert "secret" not in json.dumps(body)
    if provider == "anthropic":
        assert headers["x-api-key"] == "secret"
        assert body["tools"][0]["input_schema"] == TOOLS[0]["function"]["parameters"]
    else:
        assert headers["x-goog-api-key"] == "secret"
        assert body["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == TOOLS[0]["function"]["parameters"]
    history = [{"role": "system", "content": "Instructions"}, {"role": "user", "content": "Read file"},
        {"role": "assistant", "content": "Checking", "tool_calls": [{"id": call.call_id,
            "type": "function", **call.history_metadata(), "function": {"name": call.name, "arguments": json.dumps(call.arguments)}}]},
        {"role": "tool", "tool_call_id": call.call_id, "content": "File contents"}]
    events[:] = ([{"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Done"}}]
        if provider == "anthropic" else [{"candidates": [{"content": {"parts": [{"text": "Done"}]}}]}])
    assert await collect(provider, events, messages=history) == ["Done"]
    body = requests[-1][1]
    if provider == "anthropic":
        assert body["messages"][-1]["content"][0]["tool_use_id"] == call.call_id
    else:
        assert body["contents"][-2]["parts"][-1]["thoughtSignature"] == "signature"
        assert body["contents"][-1]["parts"][0]["functionResponse"]["name"] == "file_read"


@pytest.mark.parametrize("provider", ["anthropic", "google"])
async def test_unknown_frames_and_provider_error(transport, provider):
    events, _ = transport
    events[:] = ["invalid json", {"unrecognized": True}, {"error": {"message": "private provider diagnostic"}}]
    with pytest.raises(RuntimeError, match="provider generation failed"):
        await collect(provider, events)


@pytest.mark.parametrize("case", ["index", "undeclared", "oversized", "arguments", "incomplete", "many"])
async def test_anthropic_rejects_invalid_partial_tool_calls(transport, case):
    events, _ = transport
    start = {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "id", "name": "file_read", "input": {}}}
    delta = {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{}"}}
    if case == "index":
        start["index"] = -1
        events[:] = [start]
    elif case == "undeclared":
        events[:] = [delta]
    elif case == "oversized":
        delta["delta"]["partial_json"] = "x" * 9000
        events[:] = [start, delta]
    elif case == "arguments":
        delta["delta"]["partial_json"] = "[]"
        events[:] = [start, delta]
    elif case == "incomplete":
        start["content_block"]["name"] = ""
        events[:] = [start]
    else:
        events[:] = [{**start, "index": index} for index in range(5)]
        result = await collect("anthropic", events)
        assert len(result) == 5
        return
    with pytest.raises(ValueError):
        await collect("anthropic", events)


@pytest.mark.parametrize("function", [[], {"name": "file_read", "args": []},
{"name": "", "args": {}}])
async def test_gemini_rejects_invalid_tool_calls(transport, function):
    events, _ = transport
    events[:] = [{"candidates": [{"content": {"parts": [{"functionCall": function}]}}]}]
    with pytest.raises(ValueError):
        await collect("google", events)


async def test_gemini_parallel_calls_and_empty_history(transport):
    events, _ = transport
    events[:] = [{"candidates": [{"content": {"parts": [
        {"functionCall": {"name": "file_read"}} for _ in range(5)]}}]}]
    assert len(await collect("google", events)) == 5
    assert native_messages([{"role": "user", "content": "a"}, {"role": "user", "content": "b"}], "google") == (
        [{"role": "user", "parts": [{"text": "a"}, {"text": "b"}]}], "")


async def drain(provider):
    """Collect a native stream so a partial batch can be inspected."""
    return [event async for event in stream_model_with_tools(
        ProviderConfig(provider, "test", "https://provider.test/stream", "secret"),
        [{"role": "user", "content": "Read a file"}], tools=TOOLS)]


@pytest.mark.parametrize("provider", ["anthropic", "google"])
async def test_native_batch_releases_no_call_when_a_sibling_is_unusable(transport, provider):
    """A broken sibling must not let a valid native call dispatch."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    events, _ = transport
    if provider == "anthropic":
        events[:] = [
            {"type": "content_block_start", "index": 0, "content_block": {
                "type": "tool_use", "id": "good", "name": "file_read", "input": {}}},
            {"type": "content_block_start", "index": 1, "content_block": {
                "type": "tool_use", "id": "bad", "name": "file_read", "input": {}}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta", "partial_json": "{broken"}},
        ]
    else:
        events[:] = [{"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "file_read", "args": {"path": "a.txt"}}},
            {"functionCall": {"name": "file_read", "args": []}},
        ]}}]}]
    received = []
    with pytest.raises(ModelToolCallError):
        async for item in stream_model_with_tools(
            ProviderConfig(provider, "test", "https://provider.test/stream", "secret"),
            [{"role": "user", "content": "Read a file"}], tools=TOOLS):
            received.append(item)
    assert not any(isinstance(item, ModelToolCall) for item in received)


@pytest.mark.parametrize("provider,initial", [
    ("anthropic", {"path": float("nan")}),
    ("google", {"path": float("inf")}),
])
async def test_native_decoded_arguments_must_be_strict_json(transport, provider, initial):
    """Decoded native input bypasses the JSON decoder; NaN/Infinity must still fail."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    events, _ = transport
    if provider == "anthropic":
        block = {"type": "tool_use", "id": "tool-1", "name": "file_read", "input": initial}
        events[:] = [{"type": "content_block_start", "index": 0, "content_block": block}]
    else:
        part = {"functionCall": {"name": "file_read", "args": initial}}
        events[:] = [{"candidates": [{"content": {"parts": [part]}}]}]
    with pytest.raises(ModelToolCallError):
        await drain(provider)


async def test_native_invalid_index_is_recorded_and_the_stream_drains(transport):
    """A malformed index must be recorded, not raised mid-stream."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    events, _ = transport
    events[:] = [
        {"type": "content_block_start", "index": -1, "content_block": {
            "type": "tool_use", "id": "bad", "name": "file_read", "input": {}}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "input_json_delta", "partial_json": '{"path":"a.txt"}'}},
        {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}},
    ]
    received = []
    with pytest.raises(ModelToolCallError, match="index"):
        async for item in stream_model_with_tools(
            ProviderConfig("anthropic", "test", "https://provider.test/stream", "secret"),
            [{"role": "user", "content": "Read a file"}], tools=TOOLS):
            received.append(item)
    assert not any(isinstance(item, ModelToolCall) for item in received)


async def test_native_arguments_before_declaration_are_recorded(transport):
    """Arguments arriving before the tool block must not raise mid-stream."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    events, _ = transport
    events[:] = [{"type": "content_block_delta", "index": 0,
                  "delta": {"type": "input_json_delta", "partial_json": "{}"}}]
    with pytest.raises(ModelToolCallError, match="before tool declaration"):
        await drain("anthropic")


async def test_native_malformed_function_call_is_recorded(transport):
    """A non-object Gemini functionCall must not raise mid-stream."""
    from local_shell_mcp.webui.provider_errors import ModelToolCallError

    events, _ = transport
    events[:] = [{"candidates": [{"content": {"parts": [{"functionCall": []}]}}]}]
    with pytest.raises(ModelToolCallError, match="Invalid model tool call"):
        await drain("google")


async def test_native_missing_tool_name_is_an_incomplete_call(transport):
    """A declared tool without a name is an incomplete call, not a crash."""
    from local_shell_mcp.webui.provider_errors import IncompleteModelToolCallError

    events, _ = transport
    block = {"type": "tool_use", "id": "tool-1", "name": "", "input": {}}
    events[:] = [{"type": "content_block_start", "index": 0, "content_block": block}]
    with pytest.raises(IncompleteModelToolCallError, match="Incomplete model tool call"):
        await drain("anthropic")
