"""Provider-visible SDK artifact projection for JSON-native MCP image results.

Source: agents 4.0.1 messages/core.ts projectArtifactPayload and
projectAnthropicArtifactContent. The original raw native JSON remains in owned
checkpoint writes; parsed ToolMessage artifacts remain in graph history. Only
this temporary projection is serialized to a model provider. Full provenance
and non-MCP artifact families belong to their separate Graph/Artifacts ports.
"""
from __future__ import annotations

import base64
import copy
import json
import math
import os
import re
from io import BytesIO

from .approval_runtime import truncate_approval_result
from .mcp_content import _limit, format_tool_content, mcp_result_envelope

HARD_MAX_TOOL_RESULT_CHARS = 400000
# Only registered native tools with a CallToolResult media contract.
NATIVE_MEDIA_TOOLS = frozenset({"image_view", "gui_state"})
# Stay below common per-image provider limits without resampling normal images.
_NATIVE_IMAGE_MAX_BYTES = 4 * 1024 * 1024
_ARTIFACT_PLACEHOLDER = "Tool response is included in the next message as a Human message"
_OMITTED_IMAGE_DATA = "[native image bytes omitted from the durable checkpoint]"


def _omit_image_payloads(value):
    """Replace native image block bytes, keeping every other field intact."""
    if isinstance(value, dict):
        if value.get("type") == "image" and isinstance(value.get("data"), str):
            omitted = {key: item for key, item in value.items() if key != "data"}
            omitted["data"] = _OMITTED_IMAGE_DATA
            omitted["bytes"] = len(value["data"]) * 3 // 4
            return omitted, True
        changed = False
        result = {}
        for key, item in value.items():
            replaced, hit = _omit_image_payloads(item)
            result[key] = replaced
            changed = changed or hit
        return (result, True) if changed else (value, False)
    if isinstance(value, list):
        changed = False
        result = []
        for item in value:
            replaced, hit = _omit_image_payloads(item)
            result.append(replaced)
            changed = changed or hit
        return (result, True) if changed else (value, False)
    return value, False


def _durable_raw_result(raw: str, value=None) -> str:
    """Persist a replay-safe envelope without duplicating native image bytes.

    `content` and `artifact` already carry the model-visible projection, and no
    provider serializer reads `raw_result`. Keeping the original base64 there as
    well doubled every viewed image inside the durable checkpoint and in
    `runs.state.modelSteps`, which is what pushed a single large screenshot past
    the durable checkpoint limit and aborted the whole generation. Every other
    field, including `structuredContent` and text blocks, is preserved verbatim.
    """
    if value is None:
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return raw
    slimmed, changed = _omit_image_payloads(value)
    if not changed:
        return raw
    return _compact_json(slimmed)


def _length(value: str) -> int:
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


def _compact_json(value) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    text = text.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="surrogatepass")
    return re.sub(r"[\ud800-\udfff]", lambda match: "\\u" + format(ord(match[0]), "04x"), text)


def _count(value) -> int:
    if isinstance(value, str):
        return _length(value)
    if isinstance(value, list) and all(isinstance(block, dict) and block.get("type") == "text"
                                      and isinstance(block.get("text"), str) for block in value):
        return sum(_length(block["text"]) for block in value) + max(0, len(value) - 1)
    return _length(_compact_json(value))


def _compact_segment(value, budget):
    """The source compactToolContent branches reached by parser image artifacts."""
    if isinstance(value, str):
        return truncate_approval_result(value, budget)
    if len(value) != 1 or value[0].get("type") not in {"image_url", "text"}:
        raise ValueError("Unsupported non-MCP artifact content")
    if _count(value) <= budget:
        return copy.deepcopy(value)
    block = value[0]
    if block["type"] == "text":
        return truncate_approval_result(block["text"], budget)
    # A single image that cannot fit its own segment cannot fit half of that
    # budget either. Mirror the SDK atomic-omission and structural allowance.
    preview = truncate_approval_result("[omitted 1 oversized atomic tool-content block: image_url]", max(0, budget - 32))
    if preview:
        return [{"type": "text", "text": preview}]
    return "[" if budget == 1 else []


class _Accumulator:
    def __init__(self, max_chars):
        self.blocks = []
        self.has_content = False
        self.media_remaining = _limit() * 2  # independent encoded-media budget per batch
        self.remaining = max(0, math.floor(max_chars)) if math.isfinite(max_chars) else 9007199254740991

    def append(self, value):
        if isinstance(value, list):
            for block in value:
                if block.get("type") == "image_url":
                    self._image(block)
                else:
                    self._segment([block])
        else:
            self._segment(value)

    def _image(self, block):
        # Images are atomic; their encoded length is not a text-token budget.
        image = block.get("image_url")
        url = image.get("url") if isinstance(image, dict) else image
        if not isinstance(url, str) or len(url) > self.media_remaining:
            # Explicit notice even if the text budget was already consumed.
            if not any(b.get("text") == "[Tool image omitted: media size limit]" for b in self.blocks):
                self.blocks.append({"type": "text", "text": "[Tool image omitted: media size limit]"})
                self.has_content = True
            return
        self.blocks.append(copy.deepcopy(block))
        self.has_content = True
        self.media_remaining -= len(url)

    def _segment(self, value):
        separator = int(self.has_content)
        available = self.remaining - separator
        if _count(value) <= 0 or available <= 0:
            return
        compacted = _compact_segment(value, available)
        appended = min(available, _count(compacted))
        if appended <= 0:
            return
        self.blocks.extend([{"type": "text", "text": compacted}] if isinstance(compacted, str) else compacted)
        self.has_content = True
        self.remaining -= separator + appended


def _default_image_budget() -> int:
    """Global base64 image budget per provider request (encoded bytes).

    Qoder and several OpenAI-compatible gateways reject bodies above 5 MiB.
    A 1.5 MiB image budget leaves >3 MiB of headroom for system prompts,
    tool schemas and textual history even in the worst case.
    """
    try:
        value = int(os.environ.get("WEBUI_TOOL_IMAGE_REQUEST_BUDGET_BYTES", str(1536 * 1024)))
        return value if value >= 0 else 1536 * 1024
    except ValueError:
        return 1536 * 1024


def project_artifact_messages(messages: list[dict], provider: str, max_chars=HARD_MAX_TOOL_RESULT_CHARS,
                              image_budget: int | None = None) -> list[dict]:
    """Project all completed tool batches at their original history positions.

    The SDK projects immediately after each ToolMessage in a live graph. A
    reloaded conversation ends in the *next* HumanMessage, so testing only
    messages[-1] would silently lose all earlier images on SQLite replay.
    The stored DTO is never mutated.

    A global *image_budget* (in encoded bytes) bounds how many base64 images
    are included. The most recent images are kept; older ones are replaced
    with a text placeholder so the provider request body stays bounded
    regardless of how many images were viewed earlier in the conversation.
    """
    if image_budget is None:
        image_budget = _default_image_budget()
    # --- Pass 1: full projection, collecting image locations and sizes. ---
    projected = []
    changed = False
    index = 0
    # Each entry: (projected_index, kind, batch_item_index, block_index, url_length)
    # kind is "aggregate" for the trailing user message, "anthropic" for
    # inline tool_result content, or "tool" for the tool message itself.
    image_refs = []
    while index < len(messages):
        message = messages[index]
        projected.append(message)
        index += 1
        if message.get("role") != "assistant" or not message.get("tool_calls"):
            continue
        call_names = {call.get("id"): (call.get("function") or {}).get("name") for call in message["tool_calls"]}
        call_ids = set(call_names)
        batch = []
        while index < len(messages) and messages[index].get("role") == "tool" and messages[index].get("tool_call_id") in call_ids:
            item = messages[index]
            name = call_names.get(item.get("tool_call_id"))
            if name in NATIVE_MEDIA_TOOLS and "raw_result" not in item and not item.get("artifact") and isinstance(item.get("content"), str):
                parsed = _native_history_message(item, item["content"], provider)
                if parsed is not item:
                    changed = True
                    item = parsed
            batch.append(item)
            index += 1
        with_artifacts = [msg for msg in batch if isinstance(msg.get("artifact"), dict) and msg["artifact"].get("content")]
        if not with_artifacts:
            projected.extend(batch)
            continue
        changed = True
        aggregate = _Accumulator(max_chars)
        for item in batch:
            artifact = item.get("artifact")
            if not isinstance(artifact, dict) or not artifact.get("content"):
                projected.append(item)
                continue
            clone = copy.deepcopy(item)
            clone["artifact"] = {**copy.deepcopy(artifact), "content": []}
            if provider == "anthropic":
                current = _Accumulator(max_chars)
                base = item.get("content", "")
                # Anthropic rejects empty text blocks in tool_result content.
                if base:
                    current.append(base)
                current.append(artifact["content"])
                clone["content"] = current.blocks
                # Record image locations inside the tool_result content.
                for bi, block in enumerate(current.blocks):
                    if isinstance(block, dict) and block.get("type") in {"image", "image_url"}:
                        url = block.get("image_url", {}).get("url") if block["type"] == "image_url" else block.get("source", {}).get("data", "")
                        image_refs.append((len(projected), "anthropic", bi, len(url)))
            else:
                aggregate.append(item.get("content", ""))
                clone["content"] = _ARTIFACT_PLACEHOLDER
                aggregate.append(artifact["content"])
            projected.append(clone)
        if provider != "anthropic" and aggregate.has_content:
            agg_msg = {"role": "user", "content": aggregate.blocks}
            projected.append(agg_msg)
            for bi, block in enumerate(aggregate.blocks):
                if isinstance(block, dict) and block.get("type") in {"image", "image_url"}:
                    url = block.get("image_url", {}).get("url") if block["type"] == "image_url" else block.get("source", {}).get("data", "")
                    image_refs.append((len(projected) - 1, "aggregate", bi, len(url)))

    if not changed:
        return messages
    if not image_refs:
        return projected

    # --- Pass 2: enforce the global image budget, newest first. ---
    # Sort by projected position descending (newest last in the list).
    image_refs.sort(key=lambda ref: ref[0], reverse=True)
    kept = set()
    used = 0
    for ref in image_refs:
        if used + ref[3] <= image_budget:
            kept.add(ref)
            used += ref[3]

    # Replace images that exceed the budget with a text placeholder.
    for ref in image_refs:
        if ref in kept:
            continue
        pidx, kind, bi, _ = ref
        if kind == "aggregate":
            block = projected[pidx]["content"][bi]
            projected[pidx]["content"][bi] = {"type": "text", "text": "[image omitted from history]"}
        elif kind == "anthropic":
            block = projected[pidx]["content"][bi]
            projected[pidx]["content"][bi] = {"type": "text", "text": "[image omitted from history]"}

    return projected


def _mcp_envelope(value, name):
    if isinstance(value, dict) and isinstance(value.get("content"), list) and all(
            isinstance(block, dict) and isinstance(block.get("type"), str) for block in value["content"]):
        return value
    return mcp_result_envelope(value, name)


def _bounded_native_image(block):
    data = base64.b64decode(block["data"], validate=True)
    limit = min(_limit(), _NATIVE_IMAGE_MAX_BYTES)
    if len(data) <= limit:
        return block
    from PIL import Image, ImageOps

    from ..image_ops import MAX_PREVIEW_SOURCE_PIXELS

    try:
        opened = Image.open(BytesIO(data))
    except Image.DecompressionBombError as exc:
        raise ValueError("Tool image exceeds safe decode dimensions") from exc
    with opened:
        if opened.width * opened.height > MAX_PREVIEW_SOURCE_PIXELS:
            raise ValueError("Tool image exceeds safe decode dimensions")
        frame = ImageOps.exif_transpose(opened)
        if "A" in frame.getbands() or "transparency" in frame.info:
            rgba = frame.convert("RGBA")
            frame = Image.new("RGB", rgba.size, "white")
            frame.paste(rgba, mask=rgba.getchannel("A"))
        else:
            frame = frame.convert("RGB")
        frame.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
        while True:
            out = BytesIO()
            frame.save(out, format="JPEG", quality=90, optimize=True)
            if out.tell() <= limit:
                return {"type": "image", "mimeType": "image/jpeg",
                        "data": base64.b64encode(out.getvalue()).decode("ascii")}
            if max(frame.size) <= 64:
                raise ValueError("Tool image cannot fit media budget")
            frame.thumbnail(tuple(max(1, int(dim * 0.7)) for dim in frame.size), Image.Resampling.LANCZOS)


def _native_history_message(message, raw, provider):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return message
    # FastMCP can return a list of content blocks or a CallToolResult.
    if isinstance(value, list):
        value = {"content": value}
    if not isinstance(value, dict) or not isinstance(value.get("content"), list):
        return message
    if not all(isinstance(block, dict) and block.get("type") in {"text", "image"}
               for block in value["content"]):
        return message
    # Keep the metadata (machine, path, GUI state ID and TTL), but never
    # serialize image bytes as model-facing JSON.
    blocks = []
    for block in value["content"]:
        if block["type"] != "image":
            blocks.append(block)
            continue
        try:
            bounded = _bounded_native_image(block)
        except (ValueError, TypeError, KeyError, OSError):
            blocks.append({"type": "text", "text": "[Tool image unavailable: invalid or oversized image data]"})
            continue
        blocks.append(bounded)
        if bounded is not block:
            blocks.append({"type": "text", "text": "[Tool image resized/compressed to fit media limit; original file retained]"})
    text, artifact = format_tool_content({**value, "content": blocks}, provider)
    metadata = value.get("structuredContent")
    if isinstance(metadata, dict):
        text = "\n".join(filter(None, (text, _compact_json(metadata))))
    result = {**message, "content": text, "raw_result": _durable_raw_result(raw, value),
              "is_error": bool(value.get("isError", value.get("is_error", False)))}
    if artifact is not None:
        result["artifact"] = artifact
    return result


def mcp_tool_history_message(call, raw: str, provider: str) -> dict:
    """Split a real native MCP envelope before any text-only context clipping."""
    message = {"role": "tool", "tool_call_id": call.call_id, "content": raw}
    if call.name in NATIVE_MEDIA_TOOLS:
        return _native_history_message(message, raw, provider)
    # Do not interpret arbitrary file_read/shell JSON as trusted media.
    if call.name != "mcp_tool_call":
        return message
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        message["raw_result"] = raw
        return message
    message["raw_result"] = _durable_raw_result(raw, parsed)
    try:
        envelope = _mcp_envelope(parsed, call.name)
    except (ValueError, TypeError):
        return message
    if envelope is None:
        return message
    text, artifact = format_tool_content(envelope, provider)
    message["content"] = text
    message["is_error"] = bool(envelope.get("isError", envelope.get("is_error", False)))
    if artifact is not None:
        message["artifact"] = artifact
    return message


def openai_wire_messages(messages: list[dict]) -> list[dict]:
    """Provider serialization drops checkpoint-local artifact/id/provenance."""
    result = []
    for message in project_artifact_messages(messages, "openai"):
        item = {key: copy.deepcopy(message[key]) for key in ("role", "content", "name", "tool_call_id") if key in message}
        if message.get("role") == "tool" and isinstance(item.get("content"), str):
            # Source @librechat/agents utils/truncation.ts: bounded model
            # ingestion. The persisted raw result remains completely intact.
            item["content"] = truncate_approval_result(item["content"], HARD_MAX_TOOL_RESULT_CHARS)
        if message.get("tool_calls"):
            item["tool_calls"] = [{"id": call["id"], "type": "function", "function": copy.deepcopy(call["function"])}
                                  for call in message["tool_calls"]]
        result.append(item)
    return result
