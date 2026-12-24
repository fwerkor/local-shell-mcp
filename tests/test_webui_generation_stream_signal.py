"""SSE readers must wake on writes instead of polling SQLite on a fixed timer.

An idle reader used to re-query the event log every 150 ms, and each query
blocked the single event loop that also delivers the stream. These tests pin
the two properties that replaced it: a write reaches an idle reader
immediately, and an idle reader issues no queries at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time

import pytest

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui import generation_routes, generation_stream_signal
from local_shell_mcp.webui.generations import GenerationStore


@pytest.fixture
def live_run(tmp_path):
    db = SQLiteDatabase(tmp_path / ".local-shell-mcp")
    store = GenerationStore(db)
    job, fresh = store.begin("alice", {"text": "stream me"})
    assert fresh
    return db, store, job


def _last_seq(store, run_id):
    with store.database.connect() as conn:
        return conn.execute(
            "SELECT coalesce(max(seq), 0) FROM generation_events WHERE run_id=?",
            (run_id,)).fetchone()[0]


async def _start_reader(owner, job, *, after):
    """Run _events in a task, collecting the bytes it yields."""
    queue: asyncio.Queue = asyncio.Queue()
    done = asyncio.Event()

    async def pump():
        async for chunk in generation_routes._events(owner, job, after):
            await queue.put(chunk)
        done.set()

    task = asyncio.create_task(pump())
    return queue, task, done


async def _next_event(queue, needle, timeout=5.0):
    """Collect SSE bytes until one contains ``needle``."""
    collected = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chunk = await asyncio.wait_for(
                queue.get(), max(0.05, deadline - time.monotonic()))
        except TimeoutError:
            break
        collected += chunk
        if needle in collected:
            return collected
    raise AssertionError(f"{needle!r} never arrived; got {collected[-400:]!r}")


@pytest.mark.asyncio
async def test_idle_reader_issues_no_queries_until_an_event_is_written(live_run, monkeypatch):
    """The regression this fixes: idle readers must not poll the database."""
    _, store, job = live_run
    calls = []
    real_events = store.events

    def counting_events(owner, run_id, after=0, limit=200):
        calls.append(after)
        return real_events(owner, run_id, after, limit)

    monkeypatch.setattr(store, "events", counting_events)
    monkeypatch.setattr(generation_routes, "_generation_store", lambda: store)
    # A slow safety net keeps this test about wakeups, not about the fallback.
    monkeypatch.setattr(generation_routes, "_STREAM_FALLBACK_POLL_S", 30.0)

    after = _last_seq(store, job.run_id)
    queue, task, done = await _start_reader("alice", job, after=after)
    try:
        # Give the reader far more than the old 150 ms poll interval to run.
        await asyncio.sleep(0.6)
        assert calls == [after], f"idle reader queried {len(calls)} times: {calls}"
        assert queue.empty()

        store.append("alice", job.run_id, {"event": "on_message_delta", "data": {"delta": "hi"}})
        await _next_event(queue, b"on_message_delta")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_written_event_reaches_an_idle_reader_without_waiting_for_the_fallback(
        live_run, monkeypatch):
    """A wakeup must deliver promptly, not on the safety-net interval."""
    _, store, job = live_run
    monkeypatch.setattr(generation_routes, "_generation_store", lambda: store)
    # A fallback this long would make a polling reader look obviously slow.
    monkeypatch.setattr(generation_routes, "_STREAM_FALLBACK_POLL_S", 30.0)

    after = _last_seq(store, job.run_id)
    queue, task, done = await _start_reader("alice", job, after=after)
    try:
        await asyncio.sleep(0.05)
        started = time.monotonic()
        store.append("alice", job.run_id, {"event": "on_message_delta", "data": {"delta": "x"}})
        await _next_event(queue, b"on_message_delta")
        elapsed = time.monotonic() - started
        assert elapsed < 5, f"reader woke after {elapsed:.2f}s; it is still polling"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_terminal_run_ends_the_stream_without_waiting_for_the_fallback(
        live_run, monkeypatch):
    """A finished run must close the stream promptly, including its last events."""
    _, store, job = live_run
    monkeypatch.setattr(generation_routes, "_generation_store", lambda: store)
    monkeypatch.setattr(generation_routes, "_STREAM_FALLBACK_POLL_S", 30.0)

    after = _last_seq(store, job.run_id)
    queue, task, done = await _start_reader("alice", job, after=after)
    try:
        await asyncio.sleep(0.05)
        started = time.monotonic()
        assert store.finish("alice", job.run_id, status="complete", text="done")
        await asyncio.wait_for(done.wait(), 5)
        elapsed = time.monotonic() - started
        assert b"final" in _drain_all(queue)
        assert elapsed < 5, f"stream closed after {elapsed:.2f}s; it is still polling"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _drain_all(queue):
    chunks = []
    while not queue.empty():
        chunks.append(queue.get_nowait())
    return b"".join(chunks)


@pytest.mark.asyncio
async def test_unpublished_event_is_still_delivered_by_the_fallback_poll(
        live_run, monkeypatch):
    """Another Controller process publishes nothing here; the safety net must hold."""
    db, store, job = live_run
    monkeypatch.setattr(generation_routes, "_generation_store", lambda: store)
    monkeypatch.setattr(generation_routes, "_STREAM_FALLBACK_POLL_S", 0.2)

    after = _last_seq(store, job.run_id)
    queue, task, done = await _start_reader("alice", job, after=after)
    try:
        await asyncio.sleep(0.05)
        # Bypass every publishing writer, exactly as a second Controller would.
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
                (job.run_id, '{"event": "on_message_delta", "data": {"delta": "remote"}}'))
        await _next_event(queue, b"remote")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_reader_does_not_stall_when_more_than_one_page_is_already_committed(
        live_run, monkeypatch):
    """A replaying reader must page through the backlog without waiting to be woken."""
    _, store, job = live_run
    monkeypatch.setattr(generation_routes, "_generation_store", lambda: store)
    monkeypatch.setattr(generation_routes, "_STREAM_FALLBACK_POLL_S", 30.0)

    delta = json.dumps({"event": "on_message_delta", "data": {"delta": "y"}})
    total = generation_routes._EVENT_PAGE + 25
    # Seed more than one page directly, so nothing publishes a wakeup for them.
    with store.database.connect() as conn:
        conn.executemany(
            "INSERT INTO generation_events(run_id,data) VALUES(?,?)",
            ((job.run_id, delta) for _ in range(total)))

    after = _last_seq(store, job.run_id) - total
    queue, task, done = await _start_reader("alice", job, after=after)
    try:
        collected = b""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and collected.count(b"on_message_delta") < total:
            try:
                collected += await asyncio.wait_for(queue.get(), 1)
            except TimeoutError:
                break
        assert collected.count(b"on_message_delta") == total, (
            f"reader delivered {collected.count(b'on_message_delta')}/{total} events; "
            "it stalled instead of paging through the committed backlog")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_status_read_does_not_deserialize_the_run_state(live_run):
    """The poll target must stay cheap even when run state grows large."""
    _, store, job = live_run
    # Inflate state the way checkpointed tool arguments do in a long turn.
    with store.database.connect() as conn:
        state = json.loads(conn.execute(
            "SELECT state FROM runs WHERE id=?", (job.run_id,)).fetchone()["state"])
        state["completedToolArguments"] = {
            "call": {"name": "t", "arguments": {"blob": "z" * 400_000}}}
        conn.execute("UPDATE runs SET state=? WHERE id=?",
                     (json.dumps(state), job.run_id))

    assert store.status("alice", job.run_id) == "running"
    assert store.status("bob", job.run_id) is None
    assert store.status("alice", "run_missing") is None


def test_status_query_does_not_select_the_state_column(live_run, monkeypatch):
    """Prove the status read stays small at the SQL level, not just in effect."""
    _, store, job = live_run
    seen = []
    original = store.database.connect

    class _Recording:
        def __init__(self, db):
            self._db = db

        def execute(self, sql, *args, **kwargs):
            seen.append(sql)
            return self._db.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._db, name)

    @contextlib.contextmanager
    def recording_connect():
        with original() as db:
            yield _Recording(db)

    monkeypatch.setattr(store.database, "connect", recording_connect)
    assert store.status("alice", job.run_id) == "running"
    assert seen, "status() issued no query"
    for sql in seen:
        selected = sql.split(" FROM ")[0]
        assert "state" not in selected, f"status() selected run state: {sql}"


def test_publish_tolerates_a_closed_reader_loop():
    """A stale subscriber must never raise into a writer's transaction."""
    async def subscribe_then_close():
        with generation_stream_signal.subscribe("run_closed") as event:
            return event

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(subscribe_then_close())
    finally:
        loop.close()

    # The waiter is still registered while its loop is closed; publishing must
    # not raise, or a writer would fail after having committed its event.
    generation_stream_signal.publish("run_closed")
    generation_stream_signal.publish("run_never_subscribed")
    generation_stream_signal.publish("")


@pytest.mark.asyncio
async def test_subscription_is_removed_when_a_reader_disconnects():
    """Readers that go away must not accumulate wakeup registrations."""
    with generation_stream_signal.subscribe("run_gone") as event:
        assert not event.is_set()
        generation_stream_signal.publish("run_gone")
        await asyncio.wait_for(event.wait(), 1)
    assert "run_gone" not in generation_stream_signal._waiters


@pytest.mark.asyncio
async def test_append_publishes_only_after_the_event_is_committed(live_run):
    """A reader woken too early would read an empty log and lose the event."""
    _, store, job = live_run
    seen = []

    async def watch():
        with generation_stream_signal.subscribe(job.run_id) as event:
            await event.wait()
            # Whatever the writer committed before waking us must be readable.
            seen.append(store.events("alice", job.run_id, 0))

    task = asyncio.create_task(watch())
    await asyncio.sleep(0.05)
    store.append("alice", job.run_id, {"event": "on_message_delta", "data": {"delta": "z"}})
    await asyncio.wait_for(task, 5)
    assert seen, "the subscriber was never woken"
    assert any(value.get("event") == "on_message_delta" for _, value in seen[0]), seen
