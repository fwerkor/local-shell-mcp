"""Provider-reported context counts guide adaptive summary retries."""
import pytest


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
