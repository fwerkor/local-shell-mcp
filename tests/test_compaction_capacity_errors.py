"""Capacity handling must not retry unrelated provider errors."""
import httpx
import pytest

from local_shell_mcp.webui.compaction import (
    rejected_summary_output_limit,
    resolve_checkpoint_message,
    strip_unusable_summary_parts,
    summary_context_rejected,
)


@pytest.mark.parametrize(
    ("status", "content", "expected"),
    [(413, b"", True), (400, b"not JSON", False), (422, b'{"error":"context window exceeded"}', True),
     (429, b'{"error":"context window exceeded"}', False)],
)
def test_http_capacity_error_classification(status, content, expected):
    request = httpx.Request("POST", "https://example.invalid/v1")
    response = httpx.Response(status, request=request, content=content)
    error = httpx.HTTPStatusError("request failed", request=request, response=response)
    assert summary_context_rejected(error) is expected


def test_output_ceiling_without_usable_numeric_limit():
    assert rejected_summary_output_limit(ValueError("max output tokens must be at most 900"), 100) == 50
    assert rejected_summary_output_limit(ValueError("max output tokens must be positive"), 100) == 50


def test_legacy_checkpoint_with_and_without_token_count():
    message = {"summary": "legacy checkpoint", "tokenCount": 12}
    assert resolve_checkpoint_message(message)["tokenCount"] == 12
    assert "tokenCount" not in resolve_checkpoint_message({"summary": "legacy checkpoint"})
    marker = {"unexpected": True}
    assert strip_unusable_summary_parts(marker) is marker


@pytest.mark.parametrize(('message', 'requested', 'expected'), [
    ('context window exceeded', 10, None),
    ('maximum context length is 100 tokens; 150 tokens in the messages', None, (100, 150)),
    ('maximum context length is 100 tokens; 150 tokens in the messages', 10, (100, 150)),
    ('maximum context length is 100 tokens; input and output limit come to at least 150 tokens', 20, (100, 130)),
    ('maximum context length is 100 tokens; input and output limit come to at least 150 tokens', None, None),
    ('maximum context length is 100 tokens; input and output limit come to at least 150 tokens', 200, None),
    ('maximum context length is 0 tokens; 150 tokens in the messages', 10, None),
    ('maximum context length is 100 tokens; no token counts', 10, None),
])
def test_context_rejection_counts(message, requested, expected):
    from local_shell_mcp.webui.compaction import rejected_summary_context_usage

    assert rejected_summary_context_usage(ValueError(message), requested) == expected
