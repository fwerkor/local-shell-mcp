"""Regression coverage for provider credentials, native media and policy boundaries."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from local_shell_mcp.webui import content_filters, machine_permissions
from local_shell_mcp.webui.mcp_projection import mcp_tool_history_message, project_artifact_messages
from local_shell_mcp.webui.providers import ModelToolCall


@pytest.mark.parametrize("raw", ["not JSON", "null", '{"content": [{"type": "resource"}]}'])
def test_unrecognized_native_result_is_not_reinterpreted(raw):
    result = mcp_tool_history_message(ModelToolCall("media", "image_view", {}), raw, "openai")
    assert result == {"role": "tool", "tool_call_id": "media", "content": raw}


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_mixed_image_and_text_tool_batch_keeps_text_result(provider):
    calls = [
        {"id": "media", "type": "function", "function": {"name": "image_view", "arguments": "{}"}},
        {"id": "plain", "type": "function", "function": {"name": "file_read", "arguments": "{}"}},
    ]
    media = mcp_tool_history_message(ModelToolCall("media", "image_view", {}),
                                    json.dumps([{"type": "image", "mimeType": "image/png", "data": "AAAA"}]),
                                    provider)
    plain = {"role": "tool", "tool_call_id": "plain", "content": "plain result"}
    history = [{"role": "assistant", "content": "", "tool_calls": calls}, media, plain]
    result = project_artifact_messages(history, provider)
    assert result[2] == plain
    assert history[1] == media
    assert result[1]["artifact"]["content"] == []


def test_registry_failure_and_invalid_worker_names_do_not_grant_access(monkeypatch):
    def unavailable():
        raise RuntimeError("Registry unavailable")
    monkeypatch.setattr("local_shell_mcp.remote.remote_manager", unavailable)
    assert machine_permissions._registered_defaults() == {"local": "write"}
    registry = SimpleNamespace(list_machines=lambda: {
        "machines": [None, {"name": "../unknown"}, {"name": "worker"}],
    })
    monkeypatch.setattr("local_shell_mcp.remote.remote_manager", lambda: registry)
    assert machine_permissions._registered_defaults() == {"local": "write", "worker": "write"}


def test_malformed_provider_context_is_not_treated_as_valid_text():
    fragments = content_filters.model_message_fragments([
        None, {"role": "unknown", "content": "ignored"},
        {"role": "user", "content": [None, {"type": "text", "text": 123}]},
        {"role": "assistant", "tool_calls": [None, {"function": "invalid"}]},
    ])
    assert len(fragments) == 1
    assert len(fragments[0].text) > content_filters._MAX_FIELD_CHARS


def test_parameter_wrapper_cycle_is_bounded_and_malformed_wrapper_scanned():
    parameters = {"options": "secret"}
    parameters["model_parameters"] = parameters
    fragments = content_filters.model_parameter_fragments(parameters)
    assert [(part.field, part.text) for part in fragments] == [("request_fields", "secret")]


def test_oversized_provider_context_and_nested_parameters_fail_closed():
    count = content_filters._MAX_NODES + 1
    excessive = ["private"] * count
    fragments = content_filters.model_message_fragments([
        {"role": "user", "content": [{"type": "text", "text": "part"}] * count},
        {"role": "assistant", "reasoning": excessive, "tool_calls": [
            {"function": {"name": "file_read", "arguments": excessive}},
        ]},
    ])
    assert len(fragments) == 3
    assert all(len(fragment.text) > content_filters._MAX_FIELD_CHARS for fragment in fragments)
    fragments = content_filters.model_parameter_fragments({"metadata": excessive})
    assert len(fragments) == 1
    assert len(fragments[0].text) > content_filters._MAX_FIELD_CHARS
    fragments = content_filters.model_parameter_fragments({"metadata": {str(i): "secret" for i in range(count)}})
    assert len(fragments) == 1
    assert len(fragments[0].text) > content_filters._MAX_FIELD_CHARS


def test_parameter_wrapper_depth_budget_protects_every_relevant_field(monkeypatch):
    monkeypatch.setattr(content_filters, "_MAX_DEPTH", 2)
    fragments = content_filters.model_parameter_fragments({
        "options": {"options": {"options": {"metadata": "secret"}}},
    })
    assert {part.field for part in fragments} == {"stop", "request_fields", "response_format", "metadata"}
    assert all(len(part.text) > content_filters._MAX_FIELD_CHARS for part in fragments)


def test_native_media_budget_cannot_decode_excessive_pixels_or_emit_oversized_image(monkeypatch):
    import base64
    from io import BytesIO

    from PIL import Image

    from local_shell_mcp import image_ops
    from local_shell_mcp.webui import mcp_projection

    image = Image.new("RGB", (16, 16), color="red")
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    block = {"type": "image", "mimeType": "image/png",
             "data": base64.b64encode(buffer.getvalue()).decode()}
    monkeypatch.setattr(mcp_projection, "_NATIVE_IMAGE_MAX_BYTES", 20)
    with monkeypatch.context() as patch:
        patch.setattr(image_ops, "MAX_PREVIEW_SOURCE_PIXELS", 100)
        with pytest.raises(ValueError, match="decode dimensions"):
            mcp_projection._bounded_native_image(block)
    with pytest.raises(ValueError, match="cannot fit media budget"):
        mcp_projection._bounded_native_image(block)
