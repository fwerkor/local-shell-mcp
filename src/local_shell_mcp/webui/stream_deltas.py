"""Bounded coalescing of adjacent model deltas before WebUI persistence."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing

from .providers import ModelThought


def _kind(event):
    if isinstance(event, str) and event:
        return "text"
    if (isinstance(event, ModelThought) and event.kind == "thinking"
            and event.text and not event.signature and not event.data
            and event.provider_data is None):
        return "thinking"
    return None


def _text(event):
    return event if isinstance(event, str) else event.text


async def coalesce_deltas(
    source: AsyncIterator, *, interval: float = 0.04, max_bytes: int = 2048,
) -> AsyncIterator:
    """Send the first delta immediately; bound subsequent latency and aggregate size.

    Oversized individual upstream events pass through unchanged.

    Non-delta events are ordering barriers. The single producer owns the
    upstream iterator for its entire lifetime (including cancellation).
    The bounded queue provides backpressure without buffering whole turns.
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    done = object()
    closing = False

    async def produce():
        try:
            async with aclosing(source):
                async for event in source:
                    await queue.put(event)
        except (Exception, asyncio.CancelledError) as exc:
            # A downstream close must not enqueue into a queue nobody reads.
            if closing:
                raise
            await queue.put(exc)
            return
        if not closing:
            await queue.put(done)

    task = asyncio.create_task(produce())
    loop = asyncio.get_running_loop()
    kind = None
    deadline = 0.0
    parts: list[str] = []
    size = 0

    def flush():
        nonlocal size
        text = "".join(parts)
        parts.clear()
        size = 0
        return text if kind == "text" else ModelThought("thinking", text)

    try:
        while True:
            if parts:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    yield flush()
                    deadline = loop.time() + interval
                    continue
                try:
                    event = await asyncio.wait_for(queue.get(), remaining)
                except TimeoutError:
                    yield flush()
                    deadline = loop.time() + interval
                    continue
            else:
                event = await queue.get()
            event_kind = _kind(event)
            if event_kind != kind or event_kind is None:
                if parts:
                    yield flush()
                kind = None
            if event is done:
                return
            if isinstance(event, (Exception, asyncio.CancelledError)):
                raise event
            if event_kind is None:
                yield event
                continue
            now = loop.time()
            if kind is None or (not parts and now >= deadline):
                kind = event_kind
                yield event
                deadline = loop.time() + interval
                continue
            text = _text(event)
            event_size = len(text.encode("utf-8"))
            if parts and size + event_size > max_bytes:
                yield flush()
                deadline = loop.time() + interval
            if event_size >= max_bytes:
                yield event
                deadline = loop.time() + interval
                continue
            parts.append(text)
            size += event_size
            if size >= max_bytes:
                yield flush()
                deadline = loop.time() + interval
    finally:
        closing = True
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
