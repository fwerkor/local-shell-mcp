"""Regression: image_view x N must not grow the provider request without bound.

Reproduces the production incident where an agent viewing six PDF page
images died with HTTP 413 (body > 5 MiB) because every historical tool
image was re-projected into every provider request.
"""
import base64
import io
import json

import pytest
from PIL import Image

from local_shell_mcp.webui.mcp_projection import (
    mcp_tool_history_message,
    openai_wire_messages,
    project_artifact_messages,
)
from local_shell_mcp.webui.providers import ModelToolCall


def _png_b64(seed: int, size=(400, 400)) -> str:
    import random
    pixels = random.Random(seed).randbytes(size[0] * size[1] * 3)
    out = io.BytesIO()
    Image.frombytes("RGB", size, pixels).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


def _history_with_images(n: int) -> list[dict]:
    """Build a canonical history with n separate image_view tool batches."""
    history = [{"role": "user", "content": "Summarize this PDF"}]
    for i in range(n):
        b64 = _png_b64(seed=i)
        raw = json.dumps({
            "content": [{"type": "image", "mimeType": "image/png", "data": b64},
                        {"type": "text", "text": f"/tmp/page{i}.png"}],
            "structuredContent": {"ok": True, "path": f"/tmp/page{i}.png"},
            "isError": False,
        })
        call = ModelToolCall(f"call{i}", "image_view", {"path": f"/tmp/page{i}.png"})
        tool = mcp_tool_history_message(call, raw, "openai")
        history.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"call{i}", "type": "function",
             "function": {"name": "image_view", "arguments": json.dumps({"path": f"/tmp/page{i}.png"})}}]})
        history.append(tool)
        history.append({"role": "assistant", "content": f"Page {i} notes..."})
        history.append({"role": "user", "content": "Continue"})
    return history


def test_six_images_bounded_request_body():
    """Six ~480KB images must not produce a >3MB request body."""
    history = _history_with_images(6)
    wire = openai_wire_messages(history)
    body = json.dumps(wire).encode("utf-8")
    # Unbounded projection would be ~3.5MB+ of base64 (6 * ~600KB encoded).
    # With the default 2 MiB budget, only the newest images survive.
    assert len(body) < 3 * 1024 * 1024, f"body too large: {len(body)} bytes"


def test_newest_images_kept_oldest_replaced():
    history = _history_with_images(4)
    projected = project_artifact_messages(history, "openai")
    # The final aggregate user message should still carry image blocks (the
    # most recent batch); earlier aggregate messages should be text-only.
    aggregates = [m for m in projected if m.get("role") == "user"
                  and isinstance(m.get("content"), list)]
    assert aggregates, "expected at least one aggregate user message"
    last = aggregates[-1]
    kinds = {block.get("type") for block in last["content"]}
    assert "image_url" in kinds, "newest images must be preserved"
    # At least one earlier aggregate should have had its image replaced.
    earlier = aggregates[:-1]
    replaced = any(
        any(block.get("type") == "text" and "omitted" in (block.get("text") or "")
            for block in m["content"])
        for m in earlier
    )
    assert replaced, "older images should be replaced with a text placeholder"


def test_placeholder_leaves_no_base64_behind():
    history = _history_with_images(5)
    wire = openai_wire_messages(history)
    text = json.dumps(wire)
    # Collect every data: URL still present.
    import re
    urls = re.findall(r'data:image/png;base64,([A-Za-z0-9+/=]+)', text)
    total_encoded = sum(len(u) for u in urls)
    # Default budget is 2 MiB; allow overhead for the data: prefix per image.
    assert total_encoded <= 2 * 1024 * 1024 + 64 * len(urls)


def test_budget_zero_drops_all_images():
    history = _history_with_images(3)
    projected = project_artifact_messages(history, "openai", image_budget=0)
    text = json.dumps(projected)
    assert "data:image" not in text
    assert "[image omitted from history]" in text


def test_input_history_not_mutated():
    history = _history_with_images(4)
    snapshot = json.dumps(history)
    project_artifact_messages(history, "openai")
    assert json.dumps(history) == snapshot
