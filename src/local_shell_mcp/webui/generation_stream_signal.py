"""In-process wakeups for generation SSE consumers.

An SSE reader must not discover new events by polling the shared SQLite
database: every idle reader would repeat the same query several times a
second, and the Controller runs all of them on one event loop. Each appended
event instead wakes the readers of that run, so an idle reader costs nothing
and a busy one sees a delta as soon as it is committed.

Readers still keep a slow fallback poll. Events written by another Controller
process, or by a code path that does not publish, are only discovered by that
poll, so it must stay - it is a safety net, not the delivery mechanism.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager

_lock = threading.Lock()
_waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}


def publish(run_id: str) -> None:
    """Wake every SSE reader waiting for new events of ``run_id``.

    Safe to call from any thread and from a closed event loop: a reader whose
    loop is gone is skipped rather than raising into the writer's transaction.
    """
    if not isinstance(run_id, str) or not run_id:
        return
    with _lock:
        waiters = list(_waiters.get(run_id, ()))
    for loop, event in waiters:
        # A reader whose loop is closed cannot be woken; its subscription is
        # removed by the reader's own cleanup, which cannot run once the loop
        # is gone. Never raise into the writer's transaction.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(event.set)


@contextmanager
def subscribe(run_id: str) -> Iterator[asyncio.Event]:
    """Register a wakeup for ``run_id`` for the duration of the block.

    The returned event is set by :func:`publish`. Callers must clear it before
    reading, not after: an append that lands between the read and the wait
    would otherwise be missed.
    """
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    entry = (loop, event)
    with _lock:
        _waiters.setdefault(run_id, set()).add(entry)
    try:
        yield event
    finally:
        with _lock:
            waiters = _waiters.get(run_id)
            if waiters is not None:
                waiters.discard(entry)
                if not waiters:
                    _waiters.pop(run_id, None)
