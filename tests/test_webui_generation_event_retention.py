"""Terminal SSE retention must not sacrifice durable history or live runs."""
from __future__ import annotations

import json

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui.generation_event_retention import (
    RETENTION_SECONDS,
    compact_generation_events,
)
from local_shell_mcp.webui.generations import GenerationStore
from local_shell_mcp.webui.storage import _now
from local_shell_mcp.webui.tool_attachments import response_attachments


def _answer(store, job):
    return store.append("alice", job.run_id, {"event": "on_message_delta", "data": {
        "id": "answer", "delta": {"content": {"type": "text", "text": "Done"}}}})


def _future():
    return _now() + (RETENTION_SECONDS + 1) * 1_000_000


def test_terminal_log_retires_without_losing_history_or_cursor(tmp_path):
    db = SQLiteDatabase(tmp_path)
    store = GenerationStore(db)
    job, _ = store.begin("alice", {"text": "Task"})
    artifact = {"event": "attachment", "data": {
        "type": "memory", "memory": {"key": "preference", "value": "value"},
        "messageId": job.response_message_id, "conversationId": job.conversation_id}}
    store.append("alice", job.run_id, artifact)
    seq = _answer(store, job)
    assert store.finish("alice", job.run_id, status="complete", text="Done")
    terminal = store.events("alice", job.run_id, seq)[0]
    history = store.history("alice", job.conversation_id)
    assert compact_generation_events(db) == 0
    assert compact_generation_events(db, now=_future()) == 1
    assert compact_generation_events(db, now=_future()) == 0
    assert store.events("alice", job.run_id, seq) == [terminal]
    assert store.events("bob", job.run_id) == []
    snapshot, watermark = store.resume_snapshot("alice", job.run_id)
    assert watermark == terminal[0]
    assert snapshot["aggregatedContent"] == terminal[1]["responseMessage"]["content"]
    assert store.accumulated_text("alice", job.run_id) == "Done"
    assert store.accumulated_text("bob", job.run_id) == ""
    assert store.history("alice", job.conversation_id) == history
    with db.connect() as conn:
        rows = conn.execute("SELECT data FROM generation_events WHERE run_id=? ORDER BY seq",
                            (job.run_id,)).fetchall()
        assert len(rows) == 2
        assert json.loads(rows[0]["data"]) == artifact
        assert json.loads(rows[1]["data"])["responseMessage"] == {"messageId": job.response_message_id}
        assert response_attachments(conn, "alice", [job.response_message_id])[job.response_message_id] == [artifact["data"]]


def test_retention_keeps_active_waiting_and_incomplete_legacy_runs(tmp_path):
    db = SQLiteDatabase(tmp_path)
    store = GenerationStore(db)
    running, _ = store.begin("alice", {"text": "running"})
    waiting, _ = store.begin("alice", {"text": "waiting"})
    legacy, _ = store.begin("alice", {"text": "legacy"})
    for job in (running, waiting, legacy):
        _answer(store, job)
    with db.connect() as conn:
        conn.execute("UPDATE runs SET status='requires_action',terminal_at=1 WHERE id=?", (waiting.run_id,))
        conn.execute("UPDATE runs SET status='interrupted',terminal_at=1 WHERE id=?", (legacy.run_id,))
    before = {job.run_id: store.events("alice", job.run_id) for job in (running, waiting, legacy)}
    assert compact_generation_events(db, now=_future()) == 0
    assert {run_id: store.events("alice", run_id) for run_id in before} == before
    assert store.finish("alice", running.run_id, status="aborted", text="Done")
    assert compact_generation_events(db, now=_future()) == 1
    assert store.events("alice", running.run_id)[-1][1]["aborted"] is True


def test_retention_reclaims_large_terminal_stream(tmp_path):
    db = SQLiteDatabase(tmp_path)
    store = GenerationStore(db)
    job, _ = store.begin("alice", {"text": "long stream"})
    event = json.dumps({"event": "on_reasoning_delta", "data": {
        "id": "think", "delta": {"content": {"type": "think", "think": "x" * 1024}}}})
    with db.connect() as conn:
        conn.executemany("INSERT INTO generation_events(run_id,data) VALUES(?,?)",
                         [(job.run_id, event)] * 2000)
    assert store.finish("alice", job.run_id, status="complete")
    with db.connect() as conn:
        original = conn.execute("SELECT sum(length(data)) FROM generation_events").fetchone()[0]
    assert compact_generation_events(db, now=_future()) == 1
    with db.connect() as conn:
        remaining = conn.execute("SELECT sum(length(data)) FROM generation_events").fetchone()[0]
        assert remaining < original / 100


def test_pending_delivery_keeps_tool_evidence_until_settled(tmp_path):
    from local_shell_mcp.webui.agents import AgentRepository
    from local_shell_mcp.webui.event_triggers import enqueue_event, mint_source_key

    db = SQLiteDatabase(tmp_path)
    store = GenerationStore(db)
    agent = AgentRepository(db).create("alice", {"name": "root", "provider": "openai",
                                                 "model": "example", "tools": []})
    key = mint_source_key(db, "alice", permissions=("fire",))
    delivery = enqueue_event(db, "alice", key["id"], "idempotency", {
        "mode": "fire", "event": {"id": "event", "type": "resource.ready", "occurredAt": 123},
        "target": {"agentId": agent["id"]}, "input": "Research",
    })
    job, _ = store.begin("alice", {"text": "Task"})
    _answer(store, job)
    assert store.finish("alice", job.run_id, status="complete", text="Done")
    with db.connect() as conn:
        conn.execute("UPDATE agent_event_deliveries SET run_id=?,status='leased' WHERE id=?",
                     (job.run_id, delivery["id"]))
    before = store.events("alice", job.run_id)
    assert compact_generation_events(db, now=_future()) == 0
    assert store.events("alice", job.run_id) == before
    with db.connect() as conn:
        conn.execute("UPDATE agent_event_deliveries SET status='succeeded' WHERE id=?", (delivery["id"],))
    assert compact_generation_events(db, now=_future()) == 1
    assert store.events("alice", job.run_id) == [before[-1]]


def test_terminal_hydration_drops_deleted_messages_and_preserves_full_payload(tmp_path):
    from local_shell_mcp.webui.generation_event_retention import hydrate_terminal_event

    db = SQLiteDatabase(tmp_path)
    event = {"requestMessage": {"messageId": "deleted"},
             "responseMessage": {"messageId": "existing", "content": []}}
    with db.connect() as conn:
        assert hydrate_terminal_event(conn, "thread", event) == {
            "responseMessage": {"messageId": "existing", "content": []}}
        assert hydrate_terminal_event(conn, "thread", {}) == {}


async def test_retention_service_drains_backlog_and_recovers_from_error(monkeypatch, caplog):
    import asyncio

    import pytest

    from local_shell_mcp.webui import generation_event_retention as retention

    batches = iter((retention.BATCH_SIZE, RuntimeError("temporary database error"), 0))
    calls = []

    def compact(database):
        calls.append(database)
        result = next(batches)
        if isinstance(result, Exception):
            raise result
        return result

    delays = []

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(retention, "compact_generation_events", compact)
    monkeypatch.setattr(retention.asyncio, "sleep", sleep)
    database = object()
    with pytest.raises(asyncio.CancelledError):
        await retention.serve_generation_event_retention(database)
    assert calls == [database] * 3
    assert delays == [0.1, retention.MAINTENANCE_SECONDS, retention.MAINTENANCE_SECONDS]
    assert "Generation event retention failed" in caplog.text
