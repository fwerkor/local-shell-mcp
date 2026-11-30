"""Real SQLite migration tests, including restart and exclusive-lock failures."""

import contextlib
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui import checkpoints
from local_shell_mcp.webui.checkpoints import SQLiteCheckpointSaver


def _legacy_db(path: Path) -> SQLiteDatabase:
    path.mkdir(parents=True, exist_ok=True)
    # Emulate an existing pre-incremental-vacuum database, not a fresh
    # database created by the new SQLiteDatabase constructor.
    with contextlib.closing(sqlite3.connect(path / "lsm.sqlite3")) as conn:
        conn.execute("CREATE TABLE legacy_payload (id INTEGER PRIMARY KEY, data BLOB)")
        conn.commit()
    db = SQLiteDatabase(path)
    with db.connect() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','kept')")
        conn.execute("INSERT INTO messages(id,conversation_id,role,text,content) "
                     "VALUES('message','thread','user','kept','[]')")
        conn.execute("INSERT INTO runs(id,conversation_id,status,terminal_at) VALUES(?,?,?,?)",
                     ("finished", "thread", "complete", int((time.time() - 600) * 1_000_000)))
        conn.execute("INSERT INTO runs(id,conversation_id,status) VALUES('live','thread','running')")
        conn.execute("INSERT INTO runs(id,conversation_id,status) VALUES('paused','thread','requires_action')")
    return db


def _populate(db):
    saver = SQLiteCheckpointSaver(db, "alice")
    for run, count, length in (("finished", 24, 512_000), ("live", 8, 1000), ("paused", 5, 1000)):
        config = saver.config("thread", run, event_actor=True)
        for i in range(count):
            config = saver.put(config, {"id": f"{i:020d}", "channel_values": {"text": "x" * length}}, {})
        if run != "finished":
            saver.put_writes(config, [("messages", {"tool_call_id": run})], run)
    return saver


def _assert_intact(db, saver):
    with db.connect() as conn:
        assert conn.execute("SELECT text FROM messages WHERE id='message'").fetchone()[0] == "kept"
        assert conn.execute("SELECT title FROM conversations WHERE id='thread'").fetchone()[0] == "kept"
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    for run, last in (("live", 7), ("paused", 4)):
        config = saver.config("thread", run, event_actor=True)
        head = saver.get_tuple(config)
        assert head["checkpoint"]["id"] == f"{last:020d}"
        assert head["pendingWrites"] == [(run, "messages", {"tool_call_id": run})]


def test_migration_reclaims_file_and_preserves_recovery_state(tmp_path, monkeypatch):
    db = _legacy_db(tmp_path)
    saver = _populate(db)
    before = db.path.stat()
    assert before.st_size > 10_000_000

    assert checkpoints.migrate_legacy_checkpoint_database(db)

    assert db.path.stat().st_size < before.st_size // 4
    if os.name != "nt":
        assert db.path.stat().st_ino == before.st_ino
    with db.connect() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM agent_checkpoints").fetchone()[0] == 6
    _assert_intact(db, saver)

    # The durable SQLite header, not a process-local flag, makes it one-shot.
    def unexpected_cleanup(*args, **kwargs):
        pytest.fail("Already migrated databases must not run the legacy migration")

    monkeypatch.setattr(checkpoints, "maintain_checkpoints", unexpected_cleanup)
    assert not checkpoints.migrate_legacy_checkpoint_database(SQLiteDatabase(tmp_path))


def test_low_disk_defers_and_can_retry(tmp_path, monkeypatch):
    db = _legacy_db(tmp_path)
    saver = _populate(db)
    original_usage = checkpoints.shutil.disk_usage
    before = db.path.stat().st_size
    monkeypatch.setattr(checkpoints.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024))
    assert not checkpoints.migrate_legacy_checkpoint_database(db)
    assert db.path.stat().st_size == before
    with db.connect() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    _assert_intact(db, saver)
    monkeypatch.setattr(checkpoints.shutil, "disk_usage", original_usage)
    assert checkpoints.migrate_legacy_checkpoint_database(db)
    _assert_intact(db, saver)


def test_pinned_wal_defers_without_replacing_database(tmp_path, monkeypatch):
    db = _legacy_db(tmp_path)
    saver = _populate(db)
    monkeypatch.setattr(checkpoints, "_PRUNE_RESERVE_BYTES", 2**63)
    with db.connect() as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM messages").fetchone()
        with db.connect() as writer:
            writer.execute("INSERT INTO legacy_payload VALUES(1, X'ABCD')")
        assert not checkpoints.migrate_legacy_checkpoint_database(db)
        assert reader.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
    with db.connect() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        assert conn.execute("SELECT hex(data) FROM legacy_payload").fetchone()[0] == "ABCD"
    _assert_intact(db, saver)
    monkeypatch.setattr(checkpoints, "_PRUNE_RESERVE_BYTES", 0)
    assert checkpoints.migrate_legacy_checkpoint_database(db)
    _assert_intact(db, saver)


def test_validation_failure_restores_wal_and_can_retry(tmp_path, monkeypatch):
    db = _legacy_db(tmp_path)
    saver = _populate(db)
    validate = checkpoints._check_database

    def failed_check(_db):
        raise sqlite3.DatabaseError("simulated preflight validation failure")

    monkeypatch.setattr(checkpoints, "_check_database", failed_check)
    assert not checkpoints.migrate_legacy_checkpoint_database(db)
    with db.connect() as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    _assert_intact(db, saver)
    monkeypatch.setattr(checkpoints, "_check_database", validate)
    assert checkpoints.migrate_legacy_checkpoint_database(db)
    _assert_intact(db, saver)


def test_interrupted_exclusive_migration_can_retry(tmp_path):
    db = _legacy_db(tmp_path)
    saver = _populate(db)
    # Interrupt before VACUUM commits. The original database remains usable,
    # and startup's ordinary schema initialization returns it to WAL mode.
    command = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
db.execute('PRAGMA journal_mode=DELETE')
db.execute('PRAGMA locking_mode=EXCLUSIVE')
db.execute('BEGIN EXCLUSIVE')
db.execute('COMMIT')
db.execute('PRAGMA auto_vacuum=INCREMENTAL')
os._exit(17)
"""
    result = subprocess.run([sys.executable, "-c", command, str(db.path)], check=False)
    assert result.returncode == 17
    reopened = SQLiteDatabase(tmp_path)
    _assert_intact(reopened, saver)
    assert checkpoints.migrate_legacy_checkpoint_database(reopened)
    _assert_intact(reopened, saver)


@pytest.mark.asyncio
async def test_controller_startup_migrates_legacy_database_before_serving(tmp_path, monkeypatch):
    from starlette.applications import Starlette

    from local_shell_mcp.main import _with_oauth_routes
    from local_shell_mcp.settings import get_settings

    state_dir = tmp_path / ".local-shell-mcp"
    state_dir.mkdir()
    path = state_dir / "lsm.sqlite3"
    with contextlib.closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE legacy_payload (id INTEGER PRIMARY KEY, data BLOB)")
        db.execute("INSERT INTO legacy_payload VALUES(1, zeroblob(16000000))")
        db.execute("INSERT INTO legacy_payload VALUES(2, X'ABCD')")
        db.commit()
        db.execute("DELETE FROM legacy_payload WHERE id=1")
        db.commit()
        assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    before = path.stat().st_size
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_UI_ENABLED", "true")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "false")
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_BACKEND", "sqlite")
    get_settings.cache_clear()
    try:
        app = _with_oauth_routes(Starlette())
        async with app.router.lifespan_context(app):
            with contextlib.closing(sqlite3.connect(path)) as db:
                assert db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
                assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                assert db.execute("SELECT hex(data) FROM legacy_payload").fetchall() == [("ABCD",)]
            assert path.stat().st_size < before // 4
    finally:
        get_settings.cache_clear()
