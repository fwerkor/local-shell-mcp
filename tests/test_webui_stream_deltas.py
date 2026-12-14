import asyncio
from contextlib import aclosing

import pytest

from local_shell_mcp.webui.providers import ModelThought, ModelToolCall, ModelUsage
from local_shell_mcp.webui.stream_deltas import coalesce_deltas


async def source(items):
    for item in items:
        yield item


@pytest.mark.asyncio
async def test_coalescing_preserves_barriers_and_reduces_events():
    tool = ModelToolCall("call", "read", {})
    usage = ModelUsage("openai", 10, 2)
    signature = ModelThought("signature", signature="signed")
    scoped = ModelThought("thinking", "scoped", provider_data={"route_scope": "a"})
    items = ["a", "b", "c", tool, ModelThought("thinking", "d"),
             ModelThought("thinking", "e"), ModelThought("thinking", "f"),
             signature, scoped, "g", "h", usage]
    result = [item async for item in coalesce_deltas(source(items), interval=10)]
    assert result == ["a", "bc", tool, ModelThought("thinking", "d"),
                      ModelThought("thinking", "ef"), signature, scoped, "g", "h", usage]


@pytest.mark.asyncio
async def test_flushes_during_stall_and_closes_on_cancel():
    release = asyncio.Event()
    closed = asyncio.Event()

    async def stalled():
        try:
            yield "first"
            yield "second"
            await release.wait()
        finally:
            closed.set()

    async with aclosing(coalesce_deltas(stalled(), interval=0.01)) as stream:
        assert await asyncio.wait_for(anext(stream), 1) == "first"
        assert await asyncio.wait_for(anext(stream), 1) == "second"
    assert closed.is_set()


@pytest.mark.asyncio
async def test_partial_content_flushed_before_error():
    async def failed():
        yield "a"
        yield "b"
        raise ValueError("upstream")

    result = []
    with pytest.raises(ValueError, match="upstream"):
        async for item in coalesce_deltas(failed(), interval=10):
            result.append(item)
    assert "".join(result) == "ab"


@pytest.mark.asyncio
async def test_utf8_limit_and_empty_events_preserved():
    items = ["a", "中", "文", "", "z"]
    result = [item async for item in coalesce_deltas(
        source(items), interval=10, max_bytes=5,
    )]
    assert result == items


@pytest.mark.asyncio
async def test_many_small_deltas():
    items = ["x"] * 1000
    result = [item async for item in coalesce_deltas(
        source(items), interval=10, max_bytes=128,
    )]
    assert "".join(result) == "".join(items)
    assert max(map(len, result)) <= 128
    assert len(result) <= 10


@pytest.mark.asyncio
async def test_upstream_cancellation_flushes_and_propagates():
    async def cancelled():
        yield "a"
        yield "b"
        raise asyncio.CancelledError("upstream cancelled")

    result = []

    async def collect():
        async for item in coalesce_deltas(cancelled(), interval=10):
            result.append(item)

    with pytest.raises(asyncio.CancelledError, match="upstream cancelled"):
        await asyncio.wait_for(collect(), 1)
    assert result == ["a", "b"]


@pytest.mark.asyncio
async def test_downstream_close_with_full_queue():
    blocked = asyncio.Event()
    closed = asyncio.Event()

    async def upstream():
        try:
            yield "first"
            yield "queued"
            blocked.set()
            yield "blocked"
        finally:
            closed.set()

    stream = coalesce_deltas(upstream(), interval=10)
    try:
        assert await asyncio.wait_for(anext(stream), 1) == "first"
        await asyncio.wait_for(blocked.wait(), 1)
    finally:
        await asyncio.wait_for(stream.aclose(), 1)
    assert closed.is_set()


@pytest.mark.asyncio
async def test_oversized_upstream_delta_passes_through():
    items = ["a", "b", "中" * 10, "c"]
    result = [item async for item in coalesce_deltas(
        source(items), interval=10, max_bytes=5,
    )]
    assert result == items
