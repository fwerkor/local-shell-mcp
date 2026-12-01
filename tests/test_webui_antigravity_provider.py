"""Antigravity transport against a mocked Cloud Code Assist gateway."""
import json

import httpx
import pytest

from local_shell_mcp.webui import model_oauth
from local_shell_mcp.webui.provider_antigravity import fetch_models
from local_shell_mcp.webui.providers import (
    ModelThought,
    ModelToolCall,
    ModelUsage,
    ProviderConfig,
    provider_config,
    stream_model,
    stream_model_with_tools,
)

TOOLS = [{"type": "function", "function": {"name": "file_read", "description": "Read file",
          "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]


@pytest.fixture
def gateway(monkeypatch):
    """Serve loadCodeAssist, the model catalog and the SSE stream."""
    state = {"events": [], "requests": [], "catalog": {"gemini-3.7-flash": {}}, "project": "proj-1"}

    def handle(request):
        path = request.url.path
        state["requests"].append((path, request.headers.get("authorization"), json.loads(request.content or b"{}")))
        if path.endswith(":loadCodeAssist"):
            return httpx.Response(200, json={"cloudaicompanionProject": state["project"]})
        if path.endswith(":fetchAvailableModels"):
            return httpx.Response(200, json={"models": state["catalog"]})
        body = "".join("data: " + json.dumps(event) + "\n\n" for event in state["events"])
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))

    async def token(database, name, identity, *, rejected=None):
        return "account-token"

    monkeypatch.setattr(model_oauth, "access_token", token)
    return state


def config(model="gemini-3.7-flash", **sampling):
    return ProviderConfig("antigravity", model,
                          "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                          "", account_channel="Antigravity", account_id="oauth-1",
                          auth_method="antigravity", sampling=sampling)


def chunk(**payload):
    """Mirror the gateway envelope, which nests the Gemini response."""
    return {"response": payload}


async def test_text_stream_unwraps_envelope_and_reports_usage(gateway):
    gateway["events"] = [
        chunk(candidates=[{"content": {"parts": [{"text": "Hel"}]}}]),
        chunk(candidates=[{"content": {"parts": [{"text": "lo"}]}}]),
        chunk(candidates=[{"content": {"parts": [{"text": "plan", "thought": True}]}},
                          {"finishReason": "STOP"}],
              usageMetadata={"promptTokenCount": 11, "candidatesTokenCount": 5,
                             "thoughtsTokenCount": 2, "cachedContentTokenCount": 3}),
    ]
    events = [event async for event in stream_model(config(), [{"role": "user", "content": "Hi"}],
                                                    emit_finish_reason=True)]
    assert [e for e in events if isinstance(e, str)] == ["Hel", "lo"]
    assert [e.text for e in events if isinstance(e, ModelThought)] == ["plan"]
    usage = next(e for e in events if isinstance(e, ModelUsage))
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read) == (11, 5, 3)
    assert events[-1].reason == "STOP"


async def test_request_envelope_carries_project_and_system_prompt(gateway):
    gateway["events"] = [chunk(candidates=[{"content": {"parts": [{"text": "ok"}]}}])]
    async for _ in stream_model(config(), [{"role": "system", "content": "Be brief"},
                                           {"role": "user", "content": "Hi"}], temperature=0.2):
        pass
    path, authorization, body = gateway["requests"][-1]
    assert path == "/v1internal:streamGenerateContent"
    assert authorization == "Bearer account-token"
    assert body["project"] == "proj-1"
    assert body["model"] == "gemini-3.7-flash"
    assert body["requestType"] == "generate"
    request = body["request"]
    assert request["systemInstruction"]["parts"] == [{"text": "Be brief"}]
    assert request["contents"] == [{"role": "user", "parts": [{"text": "Hi"}]}]
    assert request["generationConfig"]["temperature"] == 0.2


async def test_native_tool_call_preserves_thought_signature(gateway):
    gateway["events"] = [chunk(candidates=[{"content": {"parts": [
        {"functionCall": {"name": "file_read", "args": {"path": "a.txt"}},
         "thoughtSignature": "sig-1"}]}, "finishReason": "STOP"}])]
    events = [event async for event in stream_model_with_tools(
        config(), [{"role": "user", "content": "Read a file"}], tools=TOOLS)]
    call = next(e for e in events if isinstance(e, ModelToolCall))
    assert (call.name, call.arguments) == ("file_read", {"path": "a.txt"})
    assert call.provider_data == {"thoughtSignature": "sig-1"}
    body = gateway["requests"][-1][2]
    assert body["requestType"] == "agent"
    assert body["request"]["tools"][0]["functionDeclarations"][0]["name"] == "file_read"


async def test_tool_results_round_trip_into_function_response(gateway):
    gateway["events"] = [chunk(candidates=[{"content": {"parts": [{"text": "done"}]}}])]
    messages = [
        {"role": "user", "content": "Read a file"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_1", "function": {"name": "file_read", "arguments": {"path": "a.txt"}}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "contents"},
    ]
    async for _ in stream_model_with_tools(config(), messages, tools=TOOLS):
        pass
    contents = gateway["requests"][-1][2]["request"]["contents"]
    assert contents[-1]["parts"][0]["functionResponse"]["name"] == "file_read"


async def test_tier_model_id_is_sent_verbatim_and_thoughts_are_requested(gateway):
    """Tier strength is chosen by model id; only the thought summary flag is a field."""
    gateway["events"] = [chunk(candidates=[{"content": {"parts": [{"text": "ok"}]}}])]
    async for _ in stream_model(config("gemini-3.7-flash-high"), [{"role": "user", "content": "Hi"}]):
        pass
    body = gateway["requests"][-1][2]
    assert body["model"] == "gemini-3.7-flash-high"
    assert body["request"]["generationConfig"]["thinkingConfig"] == {"includeThoughts": True}


async def test_mid_stream_error_is_credential_safe(gateway):
    gateway["events"] = [{"response": {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                                 "message": "quota exceeded for account-token"}}}]
    with pytest.raises(Exception) as raised:
        async for _ in stream_model(config(), [{"role": "user", "content": "Hi"}]):
            pass
    assert "account-token" not in str(raised.value)


async def test_missing_project_fails_without_inventing_one(gateway):
    gateway["project"] = None
    with pytest.raises(Exception) as raised:
        async for _ in stream_model(config(), [{"role": "user", "content": "Hi"}]):
            pass
    assert "not_provisioned" in str(raised.value)
    assert not [path for path, _, _ in gateway["requests"] if path.endswith(":streamGenerateContent")]


async def test_catalog_reports_only_usable_models(gateway):
    gateway["catalog"] = {
        "gemini-3.7-flash": {"maxInputTokens": 1000000, "maxOutputTokens": 65536},
        "claude-sonnet-4-6": {},
        "internal-tier": {"isInternal": True},
        "retired": {"disabled": True},
    }
    async with httpx.AsyncClient() as client:
        catalog = await fetch_models(client, "account-token", "https://daily-cloudcode-pa.googleapis.com")
    assert catalog["models"] == ["claude-sonnet-4-6", "gemini-3.7-flash"]
    assert catalog["model_contexts"] == {"gemini-3.7-flash": 1000000}
    assert catalog["model_output_limits"] == {"gemini-3.7-flash": 65536}


def test_channel_requires_account_authorization(monkeypatch):
    from local_shell_mcp.webui import provider_profiles

    monkeypatch.setattr(provider_profiles, "profile", lambda name: {
        "name": "Antigravity", "provider": "antigravity", "models": ["gemini-3.7-flash"],
        "base_url": "https://daily-cloudcode-pa.googleapis.com", "api_key": ""})
    with pytest.raises(ValueError, match="Connect a Google account"):
        provider_config("Antigravity")


def test_channel_targets_the_stream_endpoint(monkeypatch):
    from local_shell_mcp.webui import provider_profiles

    monkeypatch.setattr(provider_profiles, "profile", lambda name: {
        "name": "Antigravity", "provider": "antigravity", "models": ["gemini-3.7-flash"],
        "base_url": "https://daily-cloudcode-pa.googleapis.com", "api_key": "",
        "oauth_id": "oauth-1", "auth_method": "antigravity"})
    value = provider_config("Antigravity", "gemini-3.7-flash")
    assert value.url == ("https://daily-cloudcode-pa.googleapis.com"
                         "/v1internal:streamGenerateContent?alt=sse")
    assert (value.account_channel, value.account_id) == ("Antigravity", "oauth-1")


def test_channel_rejects_non_official_endpoint(monkeypatch):
    from local_shell_mcp.webui import provider_profiles

    monkeypatch.setattr(provider_profiles, "profile", lambda name: {
        "name": "Antigravity", "provider": "antigravity", "models": ["gemini-3.7-flash"],
        "base_url": "http://insecure.test", "api_key": "", "oauth_id": "oauth-1",
        "auth_method": "antigravity"})
    with pytest.raises(ValueError):
        provider_config("Antigravity")


async def test_image_input_becomes_inline_data(gateway):
    gateway["events"] = [chunk(candidates=[{"content": {"parts": [{"text": "a cat"}]}}])]
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "What is this?"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
    ]}]
    async for _ in stream_model(config(), messages):
        pass
    parts = gateway["requests"][-1][2]["request"]["contents"][0]["parts"]
    assert parts[0] == {"text": "What is this?"}
    assert parts[1] == {"inlineData": {"mimeType": "image/png", "data": "iVBORw0KGgo="}}


async def test_http_error_body_is_not_echoed_verbatim(gateway, monkeypatch):
    def handle(request):
        if request.url.path.endswith(":loadCodeAssist"):
            return httpx.Response(200, json={"cloudaicompanionProject": "proj-1"})
        return httpx.Response(403, json={"error": {"code": 403, "status": "PERMISSION_DENIED",
                                                   "message": "denied for account-token"}})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    with pytest.raises(Exception) as raised:
        async for _ in stream_model(config(), [{"role": "user", "content": "Hi"}]):
            pass
    assert "account-token" not in str(raised.value)


async def test_streaming_refuses_an_endpoint_the_account_is_not_bound_to(gateway):
    """A tampered base_url must not receive the account token."""
    bound = config()
    tampered = ProviderConfig(bound.provider, bound.model, "https://evil.test/v1internal:streamGenerateContent?alt=sse",
                              "", account_channel=bound.account_channel, account_id=bound.account_id,
                              auth_method=bound.auth_method)
    with pytest.raises(ValueError, match="different API endpoint"):
        async for _ in stream_model(tampered, [{"role": "user", "content": "Hi"}]):
            pass
    assert gateway["requests"] == []
