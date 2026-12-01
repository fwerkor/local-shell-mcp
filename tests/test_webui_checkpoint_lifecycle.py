"""Bounded checkpoint storage and lifecycle recovery against real SQLite."""

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui.checkpoints import (
    RUNTIME_HISTORY,
    TERMINAL_GRACE_SECONDS,
    SQLiteCheckpointSaver,
    maintain_checkpoints,
    reclaim_free_pages,
)


def _checkpoint(i, message=""):
    return {"id": f"{i:020d}", "channel_values": {"messages": [{"content": message}]}}


def _run(db, run_id, status, *, owner="alice", thread="thread", terminal_at=None):
    with db.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO conversations(id,owner,title) VALUES(?,?,?)",
                     (thread, owner, "test"))
        conn.execute("INSERT INTO runs(id,conversation_id,status,terminal_at) VALUES(?,?,?,?)",
                     (run_id, thread, status, terminal_at))


def test_rolling_snapshots_bound_disk_growth_and_keep_pending_writes(tmp_path):
    db = SQLiteDatabase(tmp_path)
    _run(db, "run", "running")
    saver = SQLiteCheckpointSaver(db, "alice", history_limit=RUNTIME_HISTORY)
    base = saver.config("thread", "run", event_actor=True)
    current = base
    for i in range(100):
        current = saver.put(current, _checkpoint(i, "x" * 256_000), {})
        saver.put_writes(current, [("messages", {"tool_call_id": str(i)})], str(i))
    # The physical file reuses pages as snapshots are retired.
    assert db.path.stat().st_size < 4 * 1024 * 1024
    reopened = SQLiteCheckpointSaver(SQLiteDatabase(tmp_path), "alice", history_limit=RUNTIME_HISTORY)
    head = reopened.get_tuple(base)
    assert head["checkpoint"]["id"] == _checkpoint(99)["id"]
    assert head["pendingWrites"] == [("99", "messages", {"tool_call_id": "99"})]
    assert reopened.get_tuple(head["parentConfig"])["checkpoint"]["id"] == _checkpoint(98)["id"]
    assert len(list(reopened.list(base))) == RUNTIME_HISTORY
    # Late writes for a retired superstep cannot resurrect a placeholder.
    retired = saver.config("thread", "run", event_actor=True, checkpoint_id=_checkpoint(0)["id"])
    reopened.put_writes(retired, [("messages", "late")], "old")
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM agent_checkpoints").fetchone()[0] == RUNTIME_HISTORY
        assert conn.execute("SELECT count(*) FROM agent_checkpoint_writes").fetchone()[0] == RUNTIME_HISTORY


def test_maintenance_removes_legacy_chains_but_preserves_paused_and_active(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path)
    now = time.time()
    # Freeze the checkpoint clock before writing the legacy chain. On slow
    # runners populating the database can otherwise outlive the simulated TTL.
    monkeypatch.setattr("local_shell_mcp.webui.checkpoints.time.time", lambda: now)
    terminal = int((now - TERMINAL_GRACE_SECONDS - 1) * 1_000_000)
    _run(db, "done", "complete", terminal_at=terminal)
    _run(db, "failed", "error", terminal_at=terminal)
    _run(db, "recent", "aborted", terminal_at=int(now * 1_000_000))
    _run(db, "live", "running")
    _run(db, "paused", "requires_action")
    _run(db, "other", "running", owner="bob", thread="bob-thread")
    saver = SQLiteCheckpointSaver(db, "alice", ttl_seconds=1)
    bob = SQLiteCheckpointSaver(db, "bob", ttl_seconds=1)
    scopes = [
        (saver, "thread", "done"), (saver, "thread", "done:graph:"),
        (saver, "thread", "failed|nested"), (saver, "thread", "recent"),
        (saver, "thread", "live"), (saver, "thread", "paused"),
        (saver, "thread", "orphan"), (bob, "bob-thread", "other"),
    ]
    for storage, thread, namespace in scopes:
        # Old implementations wrote the entire chain.
        config = storage.config(thread, namespace, event_actor=True)
        for i in range(20):
            config = storage.put(config, _checkpoint(i, str(i)), {})
            storage.put_writes(config, [("messages", i)], str(i))
    assert maintain_checkpoints(db, now=now + 10, max_batches=1) > 0
    assert maintain_checkpoints(db, now=now + 10) > 0
    assert maintain_checkpoints(db, now=now + 10) == 0
    monkeypatch.setattr("local_shell_mcp.webui.checkpoints.time.time", lambda: now + 10)
    for storage, thread, namespace in scopes:
        config = storage.config(thread, namespace, event_actor=True)
        if namespace in {"live", "paused", "other"}:
            head = storage.get_tuple(config)
            assert head["checkpoint"]["id"] == _checkpoint(19)["id"]
            assert head["pendingWrites"] == [("19", "messages", 19)]
            assert len(list(storage.list(config))) == RUNTIME_HISTORY
        elif namespace != "recent":
            assert storage.get_tuple(config) is None
    with db.connect() as conn:
        counts = dict(conn.execute("SELECT checkpoint_ns,count(*) FROM agent_checkpoints GROUP BY checkpoint_ns"))
        assert counts == {"recent": 20, "live": RUNTIME_HISTORY, "paused": RUNTIME_HISTORY, "other": RUNTIME_HISTORY}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert saver.prune_expired() == 20  # recent terminal run expired; active heads are not deleted
    assert saver.get_tuple(saver.config("thread", "paused", event_actor=True)) is not None


def test_incremental_reclaim_and_offline_copy(tmp_path):
    db = SQLiteDatabase(tmp_path / "state")
    with db.connect() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        conn.execute("CREATE TABLE test_payload (id INTEGER PRIMARY KEY, value BLOB)")
        conn.execute("INSERT INTO test_payload VALUES(1,zeroblob(8000000))")
        conn.execute("INSERT INTO test_payload VALUES(2,?)", (b"keep",))
    original_size = db.path.stat().st_size
    with db.connect() as conn:
        conn.execute("DELETE FROM test_payload WHERE id=1")
    reclaim_free_pages(db, pages=1024)
    assert db.path.stat().st_size < original_size
    destination = tmp_path / "compacted.sqlite3"
    script = Path(__file__).resolve().parents[1] / "scripts" / "compact-state-db.py"
    command = [sys.executable, str(script), str(db.path), str(destination), "--offline"]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "Verified compact copy" in result.stdout
    with sqlite3.connect(destination) as conn:
        assert conn.execute("SELECT * FROM test_payload").fetchall() == [(2, b"keep")]
        assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (2,)
    assert db.path.exists()
    assert subprocess.run(command, capture_output=True).returncode != 0


def test_large_legacy_database_reclaimed_without_touching_chat_history(tmp_path):
    db = SQLiteDatabase(tmp_path)
    now = time.time()
    _run(db, "finished", "complete", terminal_at=int((now - 600) * 1_000_000))
    with db.connect() as conn:
        conn.execute("INSERT INTO messages(id,conversation_id,role,text,content) VALUES(?,?,?,?,?)",
                     ("m1", "thread", "assistant", "kept", json.dumps([{"type": "text", "text": "kept"}])))
    saver = SQLiteCheckpointSaver(db, "alice")
    config = saver.config("thread", "finished", event_actor=True)
    for i in range(30):
        config = saver.put(config, _checkpoint(i, "x" * 512_000), {})
    initial = db.path.stat().st_size
    assert initial > 10_000_000
    assert maintain_checkpoints(db) == 30
    reclaim_free_pages(db, pages=1024)
    with db.connect() as conn:
        assert conn.execute("SELECT text FROM messages WHERE id='m1'").fetchone()[0] == "kept"
        assert conn.execute("SELECT status FROM runs WHERE id='finished'").fetchone()[0] == "complete"
        assert conn.execute("SELECT count(*) FROM agent_checkpoints").fetchone()[0] == 0
    assert db.path.stat().st_size < initial


def test_graph_interrupt_resumes_after_history_rollover(tmp_path):
    from typing import TypedDict

    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt

    from local_shell_mcp.webui.graph_checkpoint import OwnedGraphCheckpointer

    class State(TypedDict):
        count: int

    def advance(state):
        return {"count": state["count"] + 1}

    def route(state):
        return "advance" if state["count"] < 12 else "approve"

    def approve(state):
        approved = interrupt("approval")
        return {"count": state["count"] + int(approved)}

    def build(checkpointer):
        graph = StateGraph(State)
        graph.add_node("advance", advance)
        graph.add_node("approve", approve)
        graph.add_edge(START, "advance")
        graph.add_conditional_edges("advance", route, {"advance": "advance", "approve": "approve"})
        graph.add_edge("approve", END)
        return graph.compile(checkpointer=checkpointer)

    db = SQLiteDatabase(tmp_path)
    _run(db, "run", "running")
    saver = OwnedGraphCheckpointer(db, "alice", history_limit=RUNTIME_HISTORY)
    config = saver.storage.config("thread", "run:graph:", event_actor=True)
    config["recursion_limit"] = 50
    result = build(saver).invoke({"count": 0}, config)
    assert result["count"] == 12 and result["__interrupt__"]
    assert len(list(saver.list(config))) == RUNTIME_HISTORY
    reopened = OwnedGraphCheckpointer(SQLiteDatabase(tmp_path), "alice", history_limit=RUNTIME_HISTORY)
    assert build(reopened).invoke(Command(resume=1), config)["count"] == 13
    assert len(list(reopened.list(config))) == RUNTIME_HISTORY


def test_online_maintenance_stops_on_pinned_wal(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path)
    now = time.time()
    _run(db, "done", "complete", terminal_at=int((now - 600) * 1_000_000))
    saver = SQLiteCheckpointSaver(db, "alice")
    config = saver.config("thread", "done", event_actor=True)
    for i in range(20):
        config = saver.put(config, _checkpoint(i, "x" * 20_000), {})
    # A reader pins the current WAL snapshot while another writer appends.
    with db.connect() as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM agent_checkpoints").fetchone()
        with db.connect() as writer:
            writer.execute("CREATE TABLE pin_test (value BLOB)")
            writer.execute("INSERT INTO pin_test VALUES(zeroblob(1000000))")
        monkeypatch.setattr("local_shell_mcp.webui.checkpoints.MAX_PENDING_WAL_BYTES", 4096)
        assert maintain_checkpoints(db, max_batches=2) == 0
    assert maintain_checkpoints(db, max_batches=2) > 0
