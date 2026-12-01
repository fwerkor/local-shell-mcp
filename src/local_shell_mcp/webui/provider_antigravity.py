"""Google Antigravity (Cloud Code Assist) transport for the shared Gemini DTO.

Antigravity speaks the same ``contents``/``tools``/``functionCall`` wire shape as
the Gemini API. Only the request envelope, the authorization header, the base
path (``:streamGenerateContent`` on the root rather than under ``/models/{id}``)
and the SSE framing (chunks wrapped in ``{"response": ...}``) differ, so this
module reuses the canonical message DTO and the native tool streaming loop from
``provider_tool_protocols`` instead of re-implementing a provider.

Streaming and tool calls go through one request path on purpose: the account
token, the project id and the ``thoughtSignature`` round-trip have to be resolved
identically whether or not the caller declared tools.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

from .provider_errors import ProviderStreamError, request_credentials
from .providers import (
    ModelFinish,
    ModelThought,
    ModelToolCall,
    ModelUsage,
    ProviderConfig,
    UnsupportedImageInput,
    _data_frames,
    _usage_frame,
    image_input_rejected,
)

# Both hosts serve the same API; the daily host receives model rollouts first.
DEFAULT_ENDPOINT = "https://daily-cloudcode-pa.googleapis.com"
ENDPOINT_FALLBACKS = (DEFAULT_ENDPOINT, "https://cloudcode-pa.googleapis.com")
API_VERSION = "v1internal"
STREAM_PATH = f"/{API_VERSION}:streamGenerateContent?alt=sse"
MODELS_PATH = f"/{API_VERSION}:fetchAvailableModels"
LOAD_CODE_ASSIST_PATH = f"/{API_VERSION}:loadCodeAssist"
USER_AGENT = "antigravity/cli/1.5.5 (aidev_client; os_type=linux; arch=amd64; cl=982146307; auth_method=consumer)"

_MAX_ERROR_BYTES = 8192
_PROJECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def endpoint(base_url: str) -> str:
    parsed = urlsplit(base_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError("Antigravity requires the official HTTPS endpoint")
    return f"{parsed.scheme}://{parsed.netloc}"


def endpoints(base_url: str) -> tuple[str, ...]:
    """Fall back to the production host only when the caller kept the default."""
    primary = endpoint(base_url)
    if primary == DEFAULT_ENDPOINT:
        return ENDPOINT_FALLBACKS
    return (primary,)


def _headers(token: str) -> dict[str, str]:
    return {
        "accept": "text/event-stream",
        "content-type": "application/json",
        "user-agent": USER_AGENT,
        "authorization": "Bearer " + token,
        "x-goog-api-client": "gl-python/3.12.0 gccl/1.5.5",
    }


def _project(value: object) -> str | None:
    """Read the project id the gateway reports; never invent one."""
    if not isinstance(value, dict):
        return None
    for key in (
        "antigravityProjectId",
        "projectId",
        "backendProjectId",
        "userDefinedCloudaicompanionProject",
        "cloudaicompanionProject",
        "project",
    ):
        candidate = value.get(key)
        if isinstance(candidate, dict):
            candidate = candidate.get("id")
        if isinstance(candidate, str) and _PROJECT_ID.fullmatch(candidate):
            return candidate
    return None


async def resolve_project(client, token: str, base_url: str) -> str | None:
    """Ask loadCodeAssist which Cloud Code project this account is provisioned on."""
    import httpx

    for endpoint in endpoints(base_url):
        try:
            response = await client.post(
                endpoint + LOAD_CODE_ASSIST_PATH,
                headers=_headers(token),
                json={"metadata": {"ideType": "ANTIGRAVITY"}},
            )
        except httpx.HTTPError:
            continue
        if response.status_code != 200:
            continue
        try:
            project = _project(response.json())
        except ValueError:
            continue
        if project:
            return project
    return None


def request_body(
    history: list[dict],
    instructions: str,
    *,
    tools: list[dict] | None,
    max_tokens: int | None,
    temperature: float | None,
    top_p: float | None,
) -> dict:
    """Build the Antigravity envelope around the shared Gemini conversation DTO."""
    request: dict[str, Any] = {"contents": history}
    if instructions:
        request["systemInstruction"] = {"role": "user", "parts": [{"text": instructions}]}
    generation: dict[str, Any] = {}
    if max_tokens is not None:
        generation["maxOutputTokens"] = max_tokens
    if temperature is not None:
        generation["temperature"] = temperature
    if top_p is not None:
        generation["topP"] = top_p
    # Thought summaries are opt-in; the model's reasoning strength is chosen by
    # picking its tier-specific model id from discovery, not by a request field.
    generation["thinkingConfig"] = {"includeThoughts": True}
    if generation:
        request["generationConfig"] = generation
    if tools:
        request["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": tool["function"]["name"],
                        "description": tool["function"].get("description", ""),
                        "parametersJsonSchema": tool["function"]["parameters"],
                    }
                    for tool in tools
                ]
            }
        ]
        request["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
    return request


def envelope(project: str, model: str, request: dict, *, tool: bool) -> dict:
    """Wrap the request the way the Antigravity runtime does."""
    step = max(1, len(request.get("contents") or []))
    request["sessionId"] = secrets.token_urlsafe(18)
    return {
        "project": project,
        "model": model,
        "request": request,
        "requestType": "agent" if tool else "generate",
        "userAgent": "antigravity",
        "requestId": f"{step}-{secrets.token_hex(8)}",
    }


def _chunk(frame: dict) -> dict:
    """Unwrap the gateway envelope; ``response`` carries the Gemini payload."""
    payload = frame.get("response")
    return payload if isinstance(payload, dict) else frame


def _error(frame: dict) -> dict | None:
    payload = _chunk(frame)
    error = payload.get("error")
    return error if isinstance(error, dict) else None


async def _failure(response, body: bytes) -> Exception:
    """Turn a rejected request into a credential-safe provider error."""
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    credentials = request_credentials(response)
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        return ProviderStreamError.from_event(payload, response=response, credentials=credentials)
    return ProviderStreamError("http_" + str(response.status_code), credentials=credentials)


async def stream(
    config: ProviderConfig,
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    emit_finish_reason: bool = False,
) -> AsyncIterator[str | ModelToolCall | ModelUsage | ModelFinish | ModelThought]:
    """Stream text, reasoning and native tool calls from an authorized account."""
    import httpx

    from .model_oauth import access_token, adapter
    from .provider_tool_protocols import native_messages
    from .routes import _repo

    auth = adapter(config.auth_method)
    if config.url != auth.stream_url:
        raise ValueError("Account authorization cannot be used at a different API endpoint")
    history, instructions = native_messages(messages, "google")
    if not history:
        raise ValueError("Antigravity requires at least one message")
    timeout = httpx.Timeout(connect=20, read=config.timeout_s, write=30, pool=10)
    database = _repo().database
    token = await access_token(database, config.account_channel, config.account_id)
    pending: dict[int, dict] = {}
    usage = None
    finish = None
    async with httpx.AsyncClient(timeout=timeout) as client:
        base = f"{urlsplit(config.url).scheme}://{urlsplit(config.url).netloc}"
        project = await resolve_project(client, token, base)
        if not project:
            raise ProviderStreamError("account_not_provisioned", credentials=(token,))
        body = envelope(
            project,
            config.model,
            request_body(
                history,
                instructions,
                tools=tools,
                max_tokens=max_tokens,
                temperature=temperature,
                top_p=top_p,
            ),
            tool=bool(tools),
        )
        for attempt in range(2):
            response = await _open(client, config, body, token, base)
            if response.status_code == 401 and not attempt:
                await response.aclose()
                token = await access_token(
                    database, config.account_channel, config.account_id, rejected=token
                )
                continue
            break
        try:
            await _checked(response)
            async for frame in _data_frames(response):
                try:
                    event = json.loads(frame)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if _error(event) is not None:
                    if image_input_rejected(json.dumps(event)):
                        raise UnsupportedImageInput("Provider does not support image input")
                    raise ProviderStreamError.from_event(
                        event, response=response, credentials=(token,)
                    )
                payload = _chunk(event)
                usage = _usage_frame("google", payload, usage)
                for candidate in payload.get("candidates") or []:
                    if not isinstance(candidate, dict):
                        continue
                    if isinstance(candidate.get("finishReason"), str):
                        finish = candidate["finishReason"]
                    for part in (candidate.get("content") or {}).get("parts") or []:
                        if not isinstance(part, dict):
                            continue
                        if isinstance(part.get("text"), str):
                            if part.get("thought"):
                                yield ModelThought("thinking", text=part["text"])
                            else:
                                yield part["text"]
                        function = part.get("functionCall")
                        if isinstance(function, dict):
                            pending[len(pending)] = {
                                "id": "call_" + secrets.token_hex(12),
                                "name": function.get("name"),
                                "arguments": function.get("args", {}),
                                "metadata": (
                                    {"thoughtSignature": part["thoughtSignature"]}
                                    if part.get("thoughtSignature")
                                    else None
                                ),
                            }
        finally:
            await response.aclose()
    for item in pending.values():
        arguments = item["arguments"]
        if not isinstance(arguments, dict) or not isinstance(item["name"], str) or not item["name"]:
            raise ValueError("Invalid model tool call")
        yield ModelToolCall(item["id"], item["name"], arguments, item["metadata"])
    if usage is not None:
        yield usage
    if emit_finish_reason:
        yield ModelFinish(config.provider, finish or "unknown")


async def _open(client, config: ProviderConfig, body: dict, token: str, base: str):
    """Post to the first host that answers, without retrying a rejected body."""
    for host in endpoints(base):
        response = await client.send(
            client.build_request("POST", host + STREAM_PATH, json=body, headers=_headers(token)),
            stream=True,
        )
        if response.status_code < 500:
            return response
        await response.aclose()
    raise ProviderStreamError("upstream_unavailable", credentials=(token,))


async def _checked(response) -> None:
    if response.status_code == 200:
        return
    body = await response.aread()
    raise await _failure(response, body[:_MAX_ERROR_BYTES])


async def fetch_models(client, token: str, base_url: str) -> dict:
    """Return the models this account may use, with the metadata the API reports."""
    import httpx

    project = await resolve_project(client, token, base_url)
    if not project:
        raise ProviderStreamError("account_not_provisioned", credentials=(token,))
    merged: dict[str, dict] = {}
    for endpoint in endpoints(base_url):
        try:
            response = await client.post(
                endpoint + MODELS_PATH, headers=_headers(token), json={"project": project}
            )
        except httpx.HTTPError:
            continue
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
        except ValueError:
            continue
        models = payload.get("models") if isinstance(payload, dict) else None
        if isinstance(models, dict):
            for name, info in models.items():
                if isinstance(name, str) and name and isinstance(info, dict):
                    merged.setdefault(name, info)
    models, contexts, outputs = [], {}, {}
    for name, info in merged.items():
        if info.get("disabled") is True or info.get("isInternal") is True:
            continue
        models.append(name)
        context = _limit(
            info,
            (
                "maxInputTokens",
                "inputTokenLimit",
                "contextWindow",
                "maxContextTokens",
                "contextWindowTokens",
            ),
        )
        if context:
            contexts[name] = context
        output = _limit(info, ("maxOutputTokens", "outputTokenLimit"))
        if output:
            outputs[name] = output
    return {
        "models": sorted(models),
        "model_contexts": contexts,
        **({"model_output_limits": outputs} if outputs else {}),
    }


def _limit(info: dict, keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = info.get(key)
        if type(value) is int and 0 < value <= 2_000_000:
            return value
    return None
