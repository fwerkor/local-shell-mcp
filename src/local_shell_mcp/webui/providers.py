"""Dependency-light streaming model providers for the unified Python WebUI.

httpx is imported only when a model request is made. Model credentials are
server-side SQLite settings (with environment defaults), not part of an Agent's serialized config.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from hashlib import sha256
from urllib.parse import quote, urlsplit

from local_shell_mcp import __version__

from .provider_errors import (
    IncompleteModelToolCallError,
    ModelToolCallError,
    ProviderStreamError,
)
from .provider_plugins.runtime import client_options

MODEL_USER_AGENT = f"local-shell-mcp/{__version__}"

# A tool call's arguments are model output, not a request payload. Bound them
# the same way the Responses transport does.
_MAX_TOOL_ARGUMENTS = 1024 * 1024
_TRUNCATED_FINISH_REASONS = frozenset({
    "length", "max_tokens", "max_tokens_reached", "max_output_tokens",
    "max_output_tokens_reached", "incomplete",
})


def _reject_json_constant(name: str):
    # Python's decoder accepts NaN/Infinity by default. Those survive into
    # arguments and then abort approval payloads and replay comparisons, which
    # serialize with allow_nan=False. Model tool arguments must be strict JSON.
    raise ValueError(f"Non-standard JSON constant {name}")


class ToolArgumentsNotObject(ValueError):
    """Decoded tool arguments were valid JSON but not a JSON object."""


def parse_tool_arguments(text: str) -> dict:
    """Decode a model's tool arguments as strict JSON, or raise ValueError.

    Rejects non-standard constants and bounds nesting depth through the
    decoder's own recursion guard. Both failures are model output LSM cannot
    consume, so callers report them as an unusable tool call.
    """
    value = json.loads(text, parse_constant=_reject_json_constant)
    if not isinstance(value, dict):
        raise ToolArgumentsNotObject("Model tool arguments must be an object")
    return value


def object_tool_arguments(value: object) -> dict:
    """Accept a gateway's already-decoded arguments only if they are strict JSON.

    Some OpenAI-compatible gateways send a complete object instead of the
    documented JSON string, and native protocols send decoded input. Such a
    value never passes through the decoder, so NaN/Infinity and non-JSON types
    must be rejected here or they abort approval payloads and replay checks
    far away from the model turn that produced them.
    """
    if not isinstance(value, dict):
        raise ToolArgumentsNotObject("Model tool arguments must be an object")
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("Model tool arguments must contain valid JSON") from exc
    return value


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    model: str
    url: str
    token: str
    timeout_s: float = 180.0
    sampling: dict = field(default_factory=dict)
    account_id: str | None = None
    virtual_channel: str | None = None
    virtual_session: tuple[str, str] | None = None
    virtual_stream_wrapper: Callable[..., AsyncIterator] | None = field(default=None, repr=False, compare=False)
    virtual_failures: dict[tuple[str, str], tuple[float, Exception]] = field(default_factory=dict, repr=False, compare=False)
    session_id: str | None = None
    max_output_tokens: int | None = None
    plugin: dict | None = field(default=None, repr=False, compare=False)
    network_mode: str = "inherit"
    dns_override: str = field(default="", repr=False)


def bind_model_session(config: ProviderConfig, conversation_id: str, namespace: str = "") -> ProviderConfig:
    """Keep a stable model session per conversation and independent task."""
    session_id = (sha256(f"{conversation_id}\0{namespace}".encode()).hexdigest()
                  if namespace else conversation_id)
    return replace(config, session_id=session_id)


def _official_endpoint(config: ProviderConfig, host: str, path: str, *, prefix: bool = False) -> bool:
    url = urlsplit(config.url)
    return (url.scheme == "https" and url.hostname == host and url.port in (None, 443)
            and not url.username and not url.password
            and (url.path.startswith(path) if prefix else url.path == path))


def apply_reasoning_off(config: ProviderConfig, body: dict) -> None:
    """Request no reasoning using the physical route's wire protocol."""
    if config.provider == 'openai':
        host = urlsplit(config.url).hostname
        if host == 'openrouter.ai':
            body['reasoning'] = {'effort': 'none'}
        elif host == 'api.deepseek.com':
            body['thinking'] = {'type': 'disabled'}
        else:
            body['reasoning_effort'] = 'none'
    elif config.provider == 'openai-responses':
        body['reasoning'] = {'effort': 'none'}
    elif config.provider == 'anthropic':
        body['thinking'] = {'type': 'disabled'}
    elif config.provider == 'google':
        body['generationConfig']['thinkingConfig'] = {'thinkingBudget': 0}


def _cache_session_id(config: ProviderConfig) -> str | None:
    session_id = config.session_id
    if session_id and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", session_id):
        return sha256(session_id.encode()).hexdigest()
    return session_id


def model_request_headers(config: ProviderConfig) -> dict[str, str]:
    headers = {"accept": "text/event-stream", "content-type": "application/json",
               "User-Agent": MODEL_USER_AGENT}
    session_id = _cache_session_id(config)
    if _official_endpoint(config, "opencode.ai", "/inference/", prefix=True):
        headers["x-opencode-client"] = "local-shell-mcp"
        if session_id:
            headers["x-opencode-session"] = session_id
    elif _official_endpoint(config, "openrouter.ai", "/api/v1/", prefix=True):
        # Identify the application, not the operator's private deployment.
        headers["HTTP-Referer"] = "https://github.com/fwerkor/local-shell-mcp"
        headers["X-OpenRouter-Title"] = "Local Shell MCP"
        if session_id:
            headers["x-session-id"] = session_id
    return headers


def _openai_legacy_cache_model(model: str) -> bool:
    # GPT-5.6 and later route automatically. Leave unknown/future model
    # families alone rather than guessing support for a vendor extension.
    return bool(re.match(r"^(?:gpt-4o|gpt-4\.1|gpt-5(?:\.[0-5])?|o[134])(?:-|$)", model))


def apply_model_cache_options(config: ProviderConfig, body: dict) -> None:
    """Enable the official provider's cache mechanism without changing messages."""
    session_id = _cache_session_id(config)
    if not session_id:
        return
    if (config.provider in {"openai", "openai-responses"}
            and any(_official_endpoint(config, "api.openai.com", path)
                    for path in ("/v1/chat/completions", "/v1/responses"))
            and _openai_legacy_cache_model(config.model)):
        body["prompt_cache_key"] = session_id
    elif config.provider == "anthropic" and _official_endpoint(config, "api.anthropic.com", "/v1/messages"):
        # Automatic caching advances the breakpoint with conversation history;
        # use the default ephemeral TTL rather than extending retention.
        body["cache_control"] = {"type": "ephemeral"}


def _require_https_or_loopback(value: str) -> str:
    parsed = urlsplit(value)
    if not parsed.netloc or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("Invalid model provider URL")
    if parsed.scheme == "https":
        return value
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
        return value
    raise ValueError("A model provider must use HTTPS or the local loopback interface")


def selected_provider(payload: dict, agent: dict | None = None) -> str:
    """Use the exact configured endpoint identity for history and Agents."""
    selected = (agent or {}).get("provider") or payload.get("provider")
    if selected:
        return str(selected)
    endpoint = payload.get("endpoint")
    return str(endpoint) if isinstance(endpoint, str) and endpoint not in {"agents", ""} else "openai"


def provider_config(provider: str, model: str | None = None) -> ProviderConfig:
    from .provider_network import network_mode
    from .provider_profiles import profile

    value = profile(provider)
    if value.get("enabled", True) is False:
        raise ValueError("Model channel is disabled: " + provider)
    kind = value["provider"]
    if kind == "virtual":
        from .virtual_channels import physical_members
        name = model or value["models"][0]
        members = list(physical_members(value, name, active_only=True))
        if name not in value["models"] or not members:
            raise ValueError("No available models in this virtual channel")
        output_limits = [(stored.get("model_output_limits") or {}).get(member["model"])
                         for member, stored in members]
        output_limits = [n for n in output_limits if type(n) is int and n > 0]
        return ProviderConfig(kind, name, "", "", sampling=(value.get("model_sampling") or {}).get(name, {}),
                              virtual_channel=value["name"], max_output_tokens=min(output_limits, default=None))
    token, base = value.get("api_key", ""), value["base_url"]
    plugin = value.get("provider_plugin")
    if value.get("oauth_id") and not plugin:
        raise ValueError("Legacy account channel: reconnect with a provider plugin")
    if not model and not value["models"]:
        raise ValueError("No available models in this channel")
    name = model or value["models"][0]
    binding = None
    wire_name = name
    if plugin:
        if name not in plugin["models"]:
            raise ValueError("Model is not available in the provider plugin")
        wire_name = plugin["models"][name]
        binding = {"plugin": plugin["plugin"], "provider": plugin["provider"],
                   "identity": plugin.get("identity"), "channel": value["name"],
                   "model": name, "wire_model": wire_name}
    if kind in {"openai", "openai-responses"}:
        if not token and not binding and urlsplit(base).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("An OpenAI-compatible model API key is required")
        url = _require_https_or_loopback(base.rstrip("/") + ("/responses" if kind == "openai-responses" else "/chat/completions"))
    elif kind == "anthropic":
        if not token and not binding:
            raise ValueError("ANTHROPIC_API_KEY is required")
        url = _require_https_or_loopback(base.rstrip("/") + "/messages")
    elif kind == "google":
        if not token and not binding:
            raise ValueError("GOOGLE_KEY or GOOGLE_API_KEY is required")
        if any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for char in wire_name):
            raise ValueError("Unsupported Gemini model identifier")
        url = _require_https_or_loopback(base.rstrip("/") + f"/models/{quote(wire_name)}:streamGenerateContent?alt=sse")
    else:
        raise ValueError("Unsupported model provider")
    return ProviderConfig(kind, name, url, token,
                          sampling=(value.get('model_sampling') or {}).get(name, {}),
                          account_id=plugin.get('identity') if plugin else None,
                          max_output_tokens=(value.get('model_output_limits') or {}).get(name), plugin=binding,
                          network_mode=network_mode(value), dns_override=value.get("dns_override", ""))


_MAX_SSE_FRAME_BYTES = 16 * 1024 * 1024


async def _data_frames(response, *, max_frame_bytes: int = _MAX_SSE_FRAME_BYTES) -> AsyncIterator[str]:
    """Parse multi-line SSE data frames, ignoring comments and heartbeat lines."""
    data: list[str] = []
    frame_bytes = 0
    async for raw in response.aiter_lines():
        line = raw.rstrip("\r")
        if line == "":
            if data:
                yield "\n".join(data)
                data.clear()
                frame_bytes = 0
        elif line.startswith("data:"):
            chunk = line[5:].lstrip(" ")
            frame_bytes += len(chunk.encode("utf-8", errors="replace")) + (1 if data else 0)
            if frame_bytes > max_frame_bytes:
                data.clear()
                raise ValueError(f"SSE data frame exceeded {max_frame_bytes} bytes")
            data.append(chunk)
    if data:
        yield "\n".join(data)


class UnsupportedImageInput(Exception):
    """Explicit pre-output provider rejection of image input."""


def image_input_rejected(problem: str) -> bool:
    text = problem.lower()
    return bool(re.search(
        r"(?:image|vision|multimodal|input_image|image_url).{0,100}(?:not support|unsupported|not allowed|not enabled|only supports text)"
        r"|(?:not support|unsupported|not allowed|only supports text).{0,100}(?:image|vision|multimodal|input_image|image_url)"
        r"|(?:text.only model|only text input)", text, re.DOTALL,
    ))


async def check_image_response(response) -> None:
    if response.status_code in {400, 415, 422}:
        problem = (await response.aread())[:8192].decode("utf-8", errors="replace")
        if image_input_rejected(problem):
            raise UnsupportedImageInput("Provider does not support image input")
    if response.is_error and response.status_code not in {400, 415, 422}:
        # Streaming errors otherwise have no body available to diagnostics.
        # Keep the HTTP status even if the error body cannot be read.
        import httpx

        with suppress(httpx.RequestError):
            await response.aread()
    response.raise_for_status()


@asynccontextmanager
async def _provider_stream(client, url: str, *, body: dict, headers: dict):
    """Request streaming usage where supported; retry only explicit unsupported-option errors.

    A 4xx caused by a key, model, or tool schema is never retried or hidden.
    The fallback starts before any tokens have been delivered to the caller.
    """
    async with client.stream("POST", url, json=body, headers=headers) as response:
        if response.status_code in {400, 422} and 'stream_options' in body:
            problem = (await response.aread())[:4096].lower()
            if b'stream_options' in problem or b'include_usage' in problem:
                without_usage = {key: value for key, value in body.items() if key != 'stream_options'}
                async with client.stream("POST", url, json=without_usage, headers=headers) as retry:
                    await check_image_response(retry)
                    yield retry
                return
        await check_image_response(response)
        yield response


def _messages_for_google(messages: list[dict]) -> tuple[list[dict], str]:
    from .provider_tool_protocols import native_messages

    return native_messages(messages, "google")


def _messages_for_anthropic(messages: list[dict]) -> tuple[list[dict], str]:
    from .provider_tool_protocols import native_messages

    return native_messages(messages, "anthropic")


def _anthropic_omits_sampling_parameters(model: str) -> bool:
    """Match LibreChat model-aware sampling restrictions for newer Claude models.

    Builder hides incompatible controls but retains saved Agent parameters.
    Accept both Claude version naming formats; do not parse model dates as minors.
    """
    if re.search(r"claude-(?:fable|mythos)[-.]?\d", model):
        return True
    for family, minimum in (("opus", (4, 7)), ("sonnet", (5, 0)), ("haiku", (5, 5))):
        expressions = (
            rf"claude-{family}[-.]?(\d+)(?:[-.](\d{{1,2}})(?!\d))?",
            rf"claude-(\d+)(?:[-.](\d{{1,2}})(?!\d))?-{family}",
        )
        for expression in expressions:
            match = re.search(expression, model)
            if match and (int(match[1]), int(match[2] or 0)) >= minimum:
                return True
    return False


@dataclass(frozen=True)
class ModelFinish:
    """Provider-reported stop reason, emitted only to explicit summary callers."""
    provider: str
    reason: str


@dataclass(frozen=True)
class ModelUsage:
    """Confirmed provider token counts, never a local token estimate."""
    provider: str
    input_tokens: int
    output_tokens: int
    cache_read: int | None = None
    cache_write: int | None = None
    channel: str | None = None
    model: str | None = None
    reasoning_tokens: int | None = None


def _usage_count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10**12 else None


def _usage_frame(provider: str, event: dict, previous: ModelUsage | None = None) -> ModelUsage | None:
    cached_read = None
    cached_write = None
    reasoning_tokens = None
    if provider == 'openai':
        usage = event.get('usage')
        if not isinstance(usage, dict):
            return previous
        raw_input = usage.get('prompt_tokens', usage.get('input_tokens'))
        raw_output = usage.get('completion_tokens', usage.get('output_tokens'))
        output_details = usage.get('completion_tokens_details', usage.get('output_tokens_details'))
        if isinstance(output_details, dict):
            reasoning_tokens = _usage_count(output_details.get('reasoning_tokens'))
        details = usage.get('prompt_tokens_details', usage.get('input_tokens_details'))
        if isinstance(details, dict):
            cached_read = _usage_count(details.get('cached_tokens'))
        if cached_read is None:
            cached_read = _usage_count(usage.get('prompt_cache_hit_tokens'))
    elif provider == 'anthropic':
        kind = event.get('type')
        if kind == 'message_start':
            metadata = event.get('message')
            usage = metadata.get('usage') if isinstance(metadata, dict) else None
            previous = None
        elif kind == 'message_delta':
            usage = event.get('usage')
        else:
            return previous
        if not isinstance(usage, dict):
            return previous
        cached_read = _usage_count(usage.get('cache_read_input_tokens',
                                             previous.cache_read if previous else None))
        cached_write = _usage_count(usage.get('cache_creation_input_tokens',
                                              previous.cache_write if previous else None))
        if any(key in usage and _usage_count(usage[key]) is None
               for key in ('cache_read_input_tokens', 'cache_creation_input_tokens')):
            return previous
        # Anthropic input_tokens excludes both cache portions, including in
        # cumulative message_delta usage frames.
        ordinary = _usage_count(usage.get('input_tokens'))
        if 'input_tokens' in usage and ordinary is None:
            return previous
        if ordinary is None and previous is not None:
            ordinary = previous.input_tokens - (previous.cache_read or 0) - (previous.cache_write or 0)
        raw_input = ordinary + (cached_read or 0) + (cached_write or 0) if ordinary is not None else None
        raw_output = usage.get('output_tokens', previous.output_tokens if previous else None)
    else:
        usage = event.get('usageMetadata')
        if not isinstance(usage, dict):
            return previous
        raw_input = usage.get('promptTokenCount')
        raw_output = usage.get('candidatesTokenCount')
        reasoning_tokens = _usage_count(usage.get('thoughtsTokenCount'))
        cached_read = _usage_count(usage.get('cachedContentTokenCount'))
    if _usage_count(raw_input) is None or _usage_count(raw_output) is None:
        return previous
    if (cached_read or 0) + (cached_write or 0) > raw_input:
        cached_read = cached_write = None
    return ModelUsage(provider, raw_input, raw_output, cached_read, cached_write, reasoning_tokens=reasoning_tokens)


def _openai_reasoning_fragments(delta: dict) -> list[str]:
    """Extract visible reasoning from common OpenAI-compatible chat deltas.

    Prefer the single text field when vendors also send structured copies;
    encrypted reasoning, signatures and token counts are not readable text.
    """
    for key in ("reasoning_content", "reasoning"):
        value = delta.get(key)
        if isinstance(value, str) and value:
            return [value]
    details = delta.get("reasoning_details")
    if not isinstance(details, list):
        return []
    return [part["text"] for part in details if isinstance(part, dict)
            and part.get("type") in {"reasoning.text", "text"}
            and isinstance(part.get("text"), str) and part["text"]]


async def stream_model(
    config: ProviderConfig,
    messages: list[dict],
    *,
    max_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    emit_finish_reason: bool = False,
    disable_reasoning: bool = False,
) -> AsyncIterator[str | ModelUsage | ModelFinish | ModelThought]:
    """Stream user-visible answer text without buffering the provider response."""
    if config.provider == "virtual":
        from .virtual_channels import stream_virtual
        async with aclosing(stream_virtual(config, messages, max_tokens=max_tokens,
                                           temperature=temperature, top_p=top_p,
                                           emit_finish_reason=emit_finish_reason,
                                           disable_reasoning=disable_reasoning)) as source:
            async for event in source:
                yield event
        return
    if config.provider == "openai-responses":
        from .provider_responses import stream_responses

        async for event in stream_responses(config, messages, tools=[], max_tokens=max_tokens,
                                            temperature=temperature, top_p=top_p,
                                            emit_finish_reason=emit_finish_reason,
                                            disable_reasoning=disable_reasoning):
            yield event
        return

    import httpx

    from .mcp_projection import openai_wire_messages, project_artifact_messages

    headers = model_request_headers(config)
    body: dict = {"model": config.model, "stream": True}
    if config.provider == "openai":
        if config.token:
            headers["Authorization"] = f"Bearer {config.token}"
        # Local OpenAI-compatible servers may run without an API key. An
        # empty `Bearer ` value is illegal HTTP and breaks streaming.
        body["messages"] = openai_wire_messages(project_artifact_messages(messages, config.provider))
        if max_tokens is not None:
            body["max_completion_tokens"] = max_tokens
        body['stream_options'] = {'include_usage': True}
        if temperature is not None:
            body["temperature"] = temperature
        if top_p is not None:
            body["top_p"] = top_p
    elif config.provider == "anthropic":
        headers["x-api-key"] = config.token
        headers["anthropic-version"] = "2023-06-01"
        items, instructions = _messages_for_anthropic(messages)
        body = {"model": config.model, "messages": items, "max_tokens": max_tokens if max_tokens is not None else 16384, "stream": True}
        if instructions:
            body["system"] = instructions
        if not _anthropic_omits_sampling_parameters(config.model):
            if temperature is not None:
                body["temperature"] = temperature
            if top_p is not None:
                body["top_p"] = top_p
    elif config.provider == "google":
        headers["x-goog-api-key"] = config.token
        items, instructions = _messages_for_google(messages)
        body = {"contents": items, "generationConfig": {}}
        if max_tokens is not None:
            body["generationConfig"]["maxOutputTokens"] = max_tokens
        if instructions:
            body["systemInstruction"] = {"parts": [{"text": instructions}]}
        if temperature is not None:
            body["generationConfig"]["temperature"] = temperature
        if top_p is not None:
            body["generationConfig"]["topP"] = top_p
    else:
        raise ValueError("Unsupported model provider")
    if disable_reasoning:
        apply_reasoning_off(config, body)
    apply_model_cache_options(config, body)
    timeout = httpx.Timeout(connect=20, read=config.timeout_s, write=30, pool=10)
    usage_snapshot = None
    finish_reason = None
    async with (
        httpx.AsyncClient(timeout=timeout, **client_options(config, disable_reasoning=disable_reasoning)) as http,
        _provider_stream(http, config.url, body=body, headers=headers) as response,
    ):
        async for frame in _data_frames(response):
            if frame == "[DONE]":
                break
            try:
                event = json.loads(frame)
            except json.JSONDecodeError:
                continue
            if event.get("error") is not None or event.get("type") == "error":
                if image_input_rejected(json.dumps(event)):
                    raise UnsupportedImageInput("Provider does not support image input")
                raise ProviderStreamError.from_event(event, response=response, credentials=(config.token,))
            usage_snapshot = _usage_frame(config.provider, event, usage_snapshot)
            if config.provider == "openai":
                for choice in event.get("choices", []):
                    if isinstance(choice.get('finish_reason'), str):
                        finish_reason = choice['finish_reason']
                    delta = choice.get("delta") or {}
                    for thought in _openai_reasoning_fragments(delta):
                        yield ModelThought("thinking", text=thought)
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        yield content
                    elif isinstance(content, list):
                        for part in content:
                            if isinstance(part, dict) and isinstance(part.get("text"), str):
                                yield part["text"]
            elif config.provider == "anthropic":
                if event.get('type') == 'message_delta':
                    reason = (event.get('delta') or {}).get('stop_reason')
                    if isinstance(reason, str):
                        finish_reason = reason
                if event.get("type") == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
                        yield ModelThought("thinking", text=delta["thinking"])
                    elif delta.get("type") == "signature_delta" and isinstance(delta.get("signature"), str):
                        yield ModelThought("signature", signature=delta["signature"])
                    text = delta.get("text")
                    if isinstance(text, str) and text:
                        yield text
            else:
                for candidate in event.get("candidates", []):
                    if isinstance(candidate.get('finishReason'), str):
                        finish_reason = candidate['finishReason']
                    for part in (candidate.get("content") or {}).get("parts", []):
                        text = part.get("text")
                        if isinstance(text, str) and text:
                            if part.get("thought"):
                                yield ModelThought("thinking", text=text)
                            else:
                                yield text

    if usage_snapshot is not None:
        yield usage_snapshot
    if emit_finish_reason:
        yield ModelFinish(config.provider, finish_reason or 'unknown')


@dataclass(frozen=True)
class ModelThought:
    """Provider reasoning event stored in canonical history, never UI answer text."""
    kind: str
    text: str = ""
    signature: str = ""
    data: str = ""
    provider_data: dict | None = None


@dataclass(frozen=True)
class ModelToolCall:
    """A complete model-requested function call, never partial SSE input."""

    call_id: str
    name: str
    arguments: dict
    provider_data: dict | None = None

    def history_metadata(self) -> dict:
        return {"provider_data": self.provider_data} if self.provider_data else {}


async def stream_model_with_tools(
    config: ProviderConfig,
    messages: list[dict],
    *,
    tools: list[dict],
    max_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
) -> AsyncIterator[str | ModelToolCall | ModelUsage]:
    """Stream OpenAI text and reconstruct complete tool calls, bounded by size.

    Unsupported providers do not receive tool declarations. Their ordinary
    text-stream behavior is preserved until their native tool protocols exist.
    """
    if config.provider == "virtual":
        from .virtual_channels import stream_virtual
        async with aclosing(stream_virtual(config, messages, tools=tools, max_tokens=max_tokens,
                                           temperature=temperature, top_p=top_p)) as source:
            async for event in source:
                yield event
        return
    if config.provider == "openai-responses":
        from .provider_responses import stream_responses

        async for event in stream_responses(config, messages, tools=tools, max_tokens=max_tokens,
                                            temperature=temperature, top_p=top_p):
            yield event
        return
    if tools and config.provider in {"anthropic", "google"}:
        from .provider_tool_protocols import stream_native_tools

        async for event in stream_native_tools(config, messages, tools=tools, max_tokens=max_tokens, temperature=temperature, top_p=top_p):
            yield event
        return
    if not tools or config.provider != "openai":
        async for event in stream_model(config, messages, max_tokens=max_tokens, temperature=temperature, top_p=top_p):
            yield event
        return

    import httpx

    from .mcp_projection import openai_wire_messages, project_artifact_messages

    messages = openai_wire_messages(project_artifact_messages(messages, config.provider))
    headers = model_request_headers(config)
    if config.token:
        headers["Authorization"] = f"Bearer {config.token}"
    body: dict = {
        "model": config.model, "stream": True, "messages": messages,
        "tools": tools,
        "tool_choice": "auto", "parallel_tool_calls": True,
    }
    if max_tokens is not None:
        body["max_completion_tokens"] = max_tokens
    body['stream_options'] = {'include_usage': True}
    if temperature is not None:
        body["temperature"] = temperature
    if top_p is not None:
        body["top_p"] = top_p
    apply_model_cache_options(config, body)
    timeout = httpx.Timeout(connect=20, read=config.timeout_s, write=30, pool=10)
    pending: dict[int, dict[str, str]] = {}
    usage_snapshot = None
    finish_reason: str | None = None
    stream_closed = False
    # An unusable tool call is model output, not a transport failure: record
    # what went wrong and keep draining, so the diagnostics still see the
    # provider's finish reason, while never accumulating further argument bytes.
    rejection: dict | None = None
    advertised = {tool.get("function", {}).get("name") for tool in tools
                  if isinstance(tool, dict) and isinstance(tool.get("function"), dict)}

    def reject(message: str, *, index=None, tool=None, cause=None, incomplete=False,
               error=ModelToolCallError) -> None:
        """Record the first unusable tool call; the stream keeps draining."""
        nonlocal rejection
        if rejection is None:
            rejection = {"message": message, "index": index,
                         "name": (tool or {}).get("name") or "",
                         "arguments": len((tool or {}).get("arguments") or ""),
                         "cause": cause, "incomplete": incomplete, "error": error}

    def fail(rejection: dict) -> ModelToolCallError:
        """Describe the recorded call structurally, never by echoing arguments."""
        message = rejection["message"]
        diagnostics = [
            f"Tool call index: {rejection['index'] if rejection['index'] is not None else 'unknown'}",
            f"Tool name: {rejection['name'] if rejection['name'] in advertised else '(not an advertised tool)'}",
            f"Finish reason: {finish_reason or 'unknown'}",
            f"Provider stream closed: {'yes' if stream_closed else 'no'}",
            f"Argument characters: {rejection['arguments']}",
        ]
        cause = rejection["cause"]
        if isinstance(cause, json.JSONDecodeError):
            # JSONDecodeError messages and positions are structural; they never
            # repeat the decoded text.
            diagnostics.append(f"JSON error: {cause.msg} at position {cause.pos}")
        truncated = (finish_reason or "").lower() in _TRUNCATED_FINISH_REASONS
        if rejection["incomplete"] and truncated:
            message += " (truncated by the provider output limit)"
        elif rejection["incomplete"] and not stream_closed:
            message += " (the provider stream ended before the tool call was complete)"
        return rejection["error"](message, diagnostics=tuple(diagnostics))

    async with (
        httpx.AsyncClient(timeout=timeout, **client_options(config)) as client,
        _provider_stream(client, config.url, body=body, headers=headers) as response,
    ):
        async for frame in _data_frames(response):
            if frame == "[DONE]":
                stream_closed = True
                break
            try:
                event = json.loads(frame)
            except json.JSONDecodeError:
                continue
            if event.get("error") is not None or event.get("type") == "error":
                if image_input_rejected(json.dumps(event)):
                    raise UnsupportedImageInput("Provider does not support image input")
                raise ProviderStreamError.from_event(event, response=response, credentials=(config.token,))
            usage_snapshot = _usage_frame(config.provider, event, usage_snapshot)
            for choice in event.get("choices", []):
                if isinstance(choice.get("finish_reason"), str):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}
                for thought in _openai_reasoning_fragments(delta):
                    yield ModelThought("thinking", text=thought)
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield content
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            yield part["text"]
                for fragment in delta.get("tool_calls") or []:
                    if rejection is not None:
                        # Already unusable: drain the stream for diagnostics only.
                        continue
                    index = fragment.get("index")
                    if type(index) is not int or index < 0:
                        reject("Invalid model tool call index", index=index)
                        continue
                    tool = pending.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if fragment.get("id"):
                        tool["id"] += str(fragment["id"])
                    function = fragment.get("function") or {}
                    tool["name"] += str(function.get("name") or "")
                    arguments = function.get("arguments")
                    if isinstance(arguments, str):
                        tool["arguments"] += arguments
                    elif isinstance(arguments, (dict, list)):
                        # Some OpenAI-compatible gateways send a complete object
                        # instead of the documented JSON string. Repr()-ing it
                        # produced unparseable Python syntax.
                        tool["arguments"] += json.dumps(arguments, ensure_ascii=False)
                    elif arguments not in (None, ""):
                        reject("Model tool call arguments must be a JSON string or object",
                               index=index, tool=tool)
                        continue
                    if len(tool["arguments"]) > _MAX_TOOL_ARGUMENTS:
                        reject("Model tool call arguments exceed the supported size",
                               index=index, tool=tool, incomplete=True)
    # Validate the whole batch before releasing any call: a partially released
    # batch would dispatch side effects from a turn LSM already knows is broken.
    completed: list[ModelToolCall] = []
    for index in sorted(pending):
        tool = pending[index]
        if not tool["id"] or not tool["name"]:
            reject("Incomplete model tool call", index=index, tool=tool, incomplete=True,
                   error=IncompleteModelToolCallError)
            break
        try:
            params = parse_tool_arguments(tool["arguments"] or "{}")
        except ToolArgumentsNotObject as exc:
            reject(str(exc), index=index, tool=tool)
            break
        except (ValueError, RecursionError) as exc:
            # A decoder failure or a non-standard constant. Its message and
            # position are structural and never repeat the decoded text.
            reject("Invalid JSON in model tool call", index=index, tool=tool,
                   cause=exc if isinstance(exc, json.JSONDecodeError) else None,
                   incomplete=isinstance(exc, json.JSONDecodeError))
            break
        completed.append(ModelToolCall(tool["id"], tool["name"], params))
    if rejection is not None:
        # Confirmed usage stays observable even for a turn that cannot be used.
        if usage_snapshot is not None:
            yield usage_snapshot
        raise fail(rejection)
    for call in completed:
        yield call
    if usage_snapshot is not None:
        yield usage_snapshot
