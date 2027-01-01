"""Strict Anthropic/Gemini wire projections for the shared canonical message DTO.

Sources: LibreChat @librechat/agents 4.0.1 source and its pinned
@langchain/anthropic/@langchain/google-genai adapters. Do not serialize
checkpoint-local raw_result, UI metadata or unsupported content blocks.
"""
from __future__ import annotations

import copy
import json
import re
import secrets
from collections.abc import AsyncIterator

from .approval_runtime import truncate_approval_result
from .provider_errors import (
    IncompleteModelToolCallError,
    ModelToolCallError,
    ProviderStreamError,
)
from .provider_plugins.runtime import client_options
from .providers import (
    ModelFinish,
    ModelThought,
    ModelToolCall,
    ModelUsage,
    ProviderConfig,
    ToolArgumentsNotObject,
    UnsupportedImageInput,
    _anthropic_omits_sampling_parameters,
    _data_frames,
    _usage_frame,
    apply_model_cache_options,
    apply_reasoning_off,
    check_image_response,
    image_input_rejected,
    model_request_headers,
    object_tool_arguments,
    parse_tool_arguments,
)


def _content_blocks(blocks: list[dict], provider: str) -> list[dict]:
    """Only model-supported types are admitted to the vendor wire request."""
    result = []
    for block in blocks:
        kind = block.get("type")
        if kind == "text":
            result.append({"type": "text", "text": block["text"]} if provider == "anthropic"
                          else {"text": block["text"]})
        elif kind == "image_url":
            image = block["image_url"]
            url = image if isinstance(image, str) else image["url"]
            if provider == "google":
                match = re.fullmatch(r"data:([^;,]+);base64,([A-Za-z0-9+/]+=*)", url)
                if not match:
                    raise ValueError("Gemini requires base64 image data URLs")
                result.append({"inlineData": {"mimeType": match[1], "data": match[2]}})
            else:
                match = re.fullmatch(r"data:([^;,]+);base64,([A-Za-z0-9+/]+=*)", url)
                if match:
                    source = {"type": "base64", "media_type": match[1], "data": match[2]}
                elif url.startswith(("https://", "http://")):
                    source = {"type": "url", "url": url}
                else:
                    raise ValueError("Anthropic requires a URL or base64 encoded image")
                result.append({"type": "image", "source": source})
        elif kind == "file":
            # Steer media is already an owner-authorized, validated data URL.
            # Preserve the main serializer's strict image/thinking handling,
            # extending its content type surface for native PDF attachments.
            from .provider_multimodal import native_content_parts

            converted = native_content_parts([block], provider)
            if not converted:
                raise ValueError("Unsupported provider file content")
            result.extend(converted)
        elif kind in {"thinking", "redacted_thinking"} and provider == "anthropic" or kind == "image" and provider == "anthropic" and "source" in block:
            result.append(copy.deepcopy(block))
        else:
            raise ValueError(f"Unsupported {provider} content block: {kind}")
    return result


def _reasoning_blocks(message, provider):
    if provider != "anthropic":
        return []
    blocks = []
    for part in message.get("reasoning") or []:
        if part.get("type") == "thinking" and part.get("signature"):
            blocks.append({"type": "thinking", "thinking": part.get("thinking", ""), "signature": part["signature"]})
        elif part.get("type") == "redacted_thinking" and part.get("data"):
            blocks.append({"type": "redacted_thinking", "data": part["data"]})
    return blocks


def native_messages(messages: list[dict], provider: str) -> tuple[list[dict], str]:
    """Serialize ordered assistant/tool/steer messages without lossy str()."""
    from .mcp_projection import project_artifact_messages

    messages = project_artifact_messages(messages, provider)
    result: list[dict] = []
    systems: list[str] = []
    names: dict[str, str] = {}
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            if isinstance(content, str):
                systems.append(content)
            elif isinstance(content, list):
                systems.extend(part.get("text", "") for part in content if part.get("type") == "text")
            else:
                raise ValueError("Invalid system instruction")
            continue
        if role not in {"user", "assistant", "tool"}:
            raise ValueError("Unsupported message role")
        parts = []
        if role == "tool":
            identity = message.get("tool_call_id")
            if not isinstance(identity, str) or not identity:
                raise ValueError("Tool result missing call ID")
            if isinstance(content, str):
                rendered = truncate_approval_result(content, 400_000)
            elif isinstance(content, list):
                rendered = _content_blocks(content, provider)
            else:
                raise ValueError("Invalid tool content")
            if provider == "anthropic":
                parts = [{"type": "tool_result", "tool_use_id": identity, "content": rendered,
                          **({"is_error": True} if message.get("is_error") else {})}]
            else:
                if identity not in names:
                    raise ValueError("Gemini function response has no matching function call")
                response = {"result": rendered}
                if message.get("is_error"):
                    response["is_error"] = True
                parts = [{"functionResponse": {"name": names[identity], "response": response}}]
            native_role = "user"
        else:
            native_role = "model" if provider == "google" and role == "assistant" else role
            if isinstance(content, str):
                if content:
                    parts.append({"type": "text", "text": content} if provider == "anthropic" else {"text": content})
            elif isinstance(content, list):
                parts.extend(_content_blocks(content, provider))
            elif content is not None:
                raise ValueError("Invalid message content")
            if role == "assistant":
                parts = [*_reasoning_blocks(message, provider), *parts]
            for call in message.get("tool_calls") or []:
                function = call["function"]
                identity = call["id"]
                names[identity] = function["name"]
                arguments = function["arguments"]
                arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
                if not isinstance(arguments, dict):
                    raise ValueError("Tool call arguments must be an object")
                if provider == "anthropic":
                    parts.append({"type": "tool_use", "id": identity, "name": function["name"], "input": arguments})
                else:
                    item = {"functionCall": {"name": function["name"], "args": arguments}}
                    signature = (call.get("provider_data") or {}).get("thoughtSignature")
                    if signature:
                        item["thoughtSignature"] = signature
                    parts.append(item)
        key = "content" if provider == "anthropic" else "parts"
        if not parts:
            continue
        # Original Anthropic adapter uses strings for ordinary text-only turns.
        if provider == "anthropic" and role in {"user", "assistant"} and isinstance(content, str) and content and not message.get("tool_calls") and not _reasoning_blocks(message, provider):
            parts = content
        # Anthropic permits multiple adjacent tool_result blocks in one user
        # message. Gemini requires functionResponse parts in its own user turn.
        if provider == "anthropic" and role == "tool" and result and result[-1]["role"] == "user" and isinstance(result[-1][key], list) and all(
            part.get("type") == "tool_result" for part in result[-1][key]
        ):
            result[-1][key].extend(parts)
        elif result and result[-1]["role"] == native_role:
            existing = result[-1][key]
            if isinstance(existing, str):
                existing = [{"type": "text", "text": existing}] if provider == "anthropic" else [{"text": existing}]
            if isinstance(parts, str):
                parts = [{"type": "text", "text": parts}] if provider == "anthropic" else [{"text": parts}]
            existing.extend(parts)
            result[-1][key] = existing
        else:
            result.append({"role": native_role, key: parts})
    return result, "\n".join(systems)


async def stream_native_tools(config: ProviderConfig, messages: list[dict], *, tools: list[dict],
                              max_tokens: int | None, temperature: float | None,
                              top_p: float | None = None,
                              emit_finish_reason: bool = False,
                              disable_reasoning: bool = False) -> AsyncIterator[str | ModelToolCall | ModelUsage | ModelFinish | ModelThought]:
    import httpx

    history, instructions = native_messages(messages, config.provider)
    headers = model_request_headers(config)
    if config.provider == "anthropic":
        headers.update({"x-api-key": config.token, "anthropic-version": "2023-06-01"})
        body = {"model": config.model, "stream": True, "messages": history, "max_tokens": max_tokens if max_tokens is not None else 16384,
                "tools": [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                           "input_schema": t["function"]["parameters"]} for t in tools]}
        if instructions:
            body["system"] = instructions
        if not _anthropic_omits_sampling_parameters(config.model):
            if temperature is not None:
                body["temperature"] = temperature
            if top_p is not None:
                body["top_p"] = top_p
    elif config.provider == "google":
        headers["x-goog-api-key"] = config.token
        body = {"contents": history, "generationConfig": {},
                "tools": [{"functionDeclarations": [
                    {"name": t["function"]["name"], "description": t["function"].get("description", ""),
                     "parametersJsonSchema": t["function"]["parameters"]} for t in tools]}]}
        if instructions:
            body["systemInstruction"] = {"parts": [{"text": instructions}]}
        if max_tokens is not None:
            body["generationConfig"]["maxOutputTokens"] = max_tokens
        if temperature is not None:
            body["generationConfig"]["temperature"] = temperature
        if top_p is not None:
            body["generationConfig"]["topP"] = top_p
    else:
        raise ValueError('Unsupported model provider')
    pending: dict[int, dict] = {}
    usage_snapshot = None
    finish_reason = None
    # An unusable tool call is model output, not a transport failure: record it
    # and keep draining for the provider's finish reason, without accumulating
    # further argument bytes.
    rejection: ModelToolCallError | None = None
    if disable_reasoning:
        apply_reasoning_off(config, body)
    apply_model_cache_options(config, body)
    timeout = httpx.Timeout(connect=20, read=config.timeout_s, write=30, pool=10)
    async with httpx.AsyncClient(
        timeout=timeout, **client_options(config, disable_reasoning=disable_reasoning),
    ) as client, client.stream(
        "POST", config.url, headers=headers, json=body,
    ) as response:
        await check_image_response(response)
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
            if config.provider == "anthropic":
                kind = event.get("type")
                if kind == 'message_delta':
                    reason = (event.get('delta') or {}).get('stop_reason')
                    if isinstance(reason, str):
                        finish_reason = reason
                index = event.get("index")
                if kind == "content_block_start":
                    block = event.get("content_block") or {}
                    if block.get("type") == "tool_use":
                        if rejection is not None:
                            continue
                        if type(index) is not int or index < 0 or index in pending:
                            rejection = ModelToolCallError("Invalid model tool call index")
                            continue
                        pending[index] = {"id": block.get("id"), "name": block.get("name"),
                                          "arguments": "", "initial": block.get("input", {})}
                    elif block.get("type") == "redacted_thinking":
                        yield ModelThought("redacted_thinking", data=block.get("data", ""))
                elif kind == "content_block_delta":
                    delta = event.get("delta") or {}
                    change = delta.get("type")
                    if change == "text_delta" and isinstance(delta.get("text"), str):
                        yield delta["text"]
                    elif change == "thinking_delta":
                        yield ModelThought("thinking", text=delta.get("thinking", ""))
                    elif change == "signature_delta":
                        yield ModelThought("signature", signature=delta.get("signature", ""))
                    elif change == "input_json_delta":
                        if rejection is not None:
                            continue
                        if index not in pending:
                            rejection = ModelToolCallError("Tool arguments arrived before tool declaration")
                            continue
                        pending[index]["arguments"] += delta.get("partial_json") or ""
            else:
                for candidate in event.get("candidates", [])[:1]:
                    if isinstance(candidate.get('finishReason'), str):
                        finish_reason = candidate['finishReason']
                    for part in (candidate.get("content") or {}).get("parts", []):
                        if isinstance(part.get("text"), str):
                            if part.get("thought"):
                                yield ModelThought("thinking", text=part["text"])
                            else:
                                yield part["text"]
                        function = part.get("functionCall")
                        if function is not None and rejection is None:
                            if not isinstance(function, dict):
                                rejection = ModelToolCallError("Invalid model tool call")
                                continue
                            pending[len(pending)] = {"id": "call_" + secrets.token_hex(12),
                                "name": function.get("name"), "initial": function.get("args", {}),
                                "arguments": "", "metadata": {"thoughtSignature": part.get("thoughtSignature")}}
    # Validate the whole batch before releasing any call: a partially released
    # batch would dispatch side effects from a turn LSM already knows is broken.
    completed: list[ModelToolCall] = []
    for item in pending.values():
        try:
            arguments = (parse_tool_arguments(item["arguments"]) if item["arguments"]
                         else object_tool_arguments(item["initial"]))
        except ToolArgumentsNotObject:
            rejection = ModelToolCallError("Model tool arguments must be an object")
            break
        except (ValueError, RecursionError):
            rejection = ModelToolCallError("Invalid JSON in model tool call")
            break
        if (not isinstance(item["name"], str) or not item["name"] or
                not isinstance(item["id"], str) or not item["id"]):
            rejection = IncompleteModelToolCallError("Incomplete model tool call")
            break
        completed.append(ModelToolCall(item["id"], item["name"], arguments, item.get("metadata")))
    if rejection is not None:
        # Confirmed usage stays observable even for a turn that cannot be used.
        if usage_snapshot is not None:
            yield usage_snapshot
        raise rejection
    for call in completed:
        yield call
    if usage_snapshot is not None:
        yield usage_snapshot
    if emit_finish_reason:
        yield ModelFinish(config.provider, finish_reason or 'unknown')
