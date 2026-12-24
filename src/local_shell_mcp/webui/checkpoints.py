"""SQLite port of LibreChat's owned, generation-scoped LangGraph saver seam.

Source: LibreChat e8f3be08 packages/api/src/agents/checkpointer.ts and
checkpoints/saver.ts; LangGraph checkpoint 1.1.3 WRITES_IDX_MAP. This preserves
checkpoint tuples and pending-write slots, including completed sibling markers.
It does not implement the graph scheduler or promise exactly-once side effects.
The Python runtime supplies JSON message/state values at this storage boundary.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

OWNER_KEY = "__librechat_checkpoint_owner"
NAMESPACE_KEY = "__librechat_checkpoint_ns"
EVENT_ACTOR_KEY = "__librechat_event_actor_invocation_id"
WRITES_IDX_MAP = {"__error__": -1, "__scheduled__": -2, "__interrupt__": -3, "__resume__": -4}
DEFAULT_TTL_SECONDS = 24 * 60 * 60
CHECKPOINT_HARD_LIMIT_BYTES = 15 * 1024 * 1024
CHECKPOINT_WARN_BYTES = 8 * 1024 * 1024
# Runtime recovery needs the current head and recent predecessors, not a time-travel log.
RUNTIME_HISTORY = 3
PRUNE_BATCH = 8
MAINTENANCE_BATCHES = 64
MAX_PENDING_WAL_BYTES = 128 * 1024 * 1024
TERMINAL_GRACE_SECONDS = 300
log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_checkpoints (
    owner TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    parent_id TEXT,
    checkpoint TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    anchored INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL,
    PRIMARY KEY(owner,thread_id,checkpoint_ns,checkpoint_id)
);
CREATE TABLE IF NOT EXISTS agent_checkpoint_writes (
    owner TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    channel TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY(owner,thread_id,checkpoint_ns,checkpoint_id,task_id,idx),
    FOREIGN KEY(owner,thread_id,checkpoint_ns,checkpoint_id)
      REFERENCES agent_checkpoints(owner,thread_id,checkpoint_ns,checkpoint_id) ON DELETE CASCADE
);
"""


def _run_id(namespace: str) -> str:
    return namespace.split("|", 1)[0].split(":graph:", 1)[0]


def _run_status(db, owner: str, thread: str, namespace: str):
    # Older Controllers recorded terminal runs without terminal_at, which made
    # their checkpoints immortal. Fall back to the last write so a finished run
    # is always reclaimable after the grace period.
    return db.execute(
        "SELECT r.status,coalesce(r.terminal_at,r.updated_at) AS terminal_at "
        "FROM runs r JOIN conversations c ON c.id=r.conversation_id "
        "WHERE r.id=? AND r.conversation_id=? AND c.owner=?",
        (_run_id(namespace), thread, owner),
    ).fetchone()


def _history_cutoff(db, scope: tuple, keep: int):
    row = db.execute(
        "SELECT checkpoint_id FROM agent_checkpoints WHERE owner=? AND thread_id=? AND checkpoint_ns=? "
        "AND checkpoint IS NOT NULL ORDER BY checkpoint_id DESC LIMIT 1 OFFSET ?",
        (*scope, keep - 1),
    ).fetchone()
    return row[0] if row else None


def _delete_batch(db, scope: tuple, predicate: str, args: tuple = ()) -> int:
    # Small transactions bound WAL growth and avoid holding the writer lock for
    # the entire legacy multi-GiB checkpoint table. FK cascades pending writes.
    return db.execute(
        "DELETE FROM agent_checkpoints WHERE rowid IN (SELECT rowid FROM agent_checkpoints "
        "WHERE owner=? AND thread_id=? AND checkpoint_ns=? AND " + predicate +
        " ORDER BY checkpoint_id LIMIT ?)", (*scope, *args, PRUNE_BATCH),
    ).rowcount


def _trim_history(db, scope: tuple, keep: int) -> int:
    cutoff = _history_cutoff(db, scope, keep)
    return _delete_batch(db, scope, "checkpoint_id<?", (cutoff,)) if cutoff is not None else 0


def _wal_backlogged(database) -> bool:
    # PASSIVE never waits for readers. Bound the *uncheckpointed* WAL, not
    # the reusable file length (SQLite normally keeps the allocated WAL).
    with database.connect() as db:
        _, frames, checkpointed = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        return (frames - checkpointed) * page_size >= MAX_PENDING_WAL_BYTES


def maintain_checkpoints(database, *, now: float | None = None, stop: threading.Event | None = None,
                         max_batches: int | None = None) -> int:
    """Reclaim retired snapshots; never expire the head of a resumable run.

    Scope discovery uses the existing primary-key index, not a scan of every
    multi-MiB payload. Recheck the run state under the writer lock per batch.
    Unknown scopes retain the original expiry contract.
    """
    now = time.time() if now is None else now
    if max_batches is not None and _wal_backlogged(database):
        return 0
    with database.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_checkpoints'").fetchone():
            return 0
        scopes = [tuple(row) for row in db.execute(
            "SELECT DISTINCT owner,thread_id,checkpoint_ns FROM agent_checkpoints"
        )]
    removed = 0
    batches = 0
    for scope in scopes:
        while True:
            if stop is not None and stop.is_set():
                return removed
            with database.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                run = _run_status(db, *scope)
                if run is not None and run["status"] in {"running", "requires_action"}:
                    count = _trim_history(db, scope, RUNTIME_HISTORY)
                elif run is not None and run["terminal_at"] is not None and (
                    run["terminal_at"] <= (now - TERMINAL_GRACE_SECONDS) * 1_000_000
                ):
                    count = _delete_batch(db, scope, "1=1")
                elif run is None:
                    count = _delete_batch(db, scope, "expires_at<=?", (now,))
                else:
                    count = 0
            removed += count
            if count:
                batches += 1
                if max_batches is not None and (batches >= max_batches or _wal_backlogged(database)):
                    return removed
            if count < PRUNE_BATCH:
                break
    return removed


# VACUUM needs a temporary copy of live pages and a rollback journal. Leave
# additional space for page-map overhead, metadata, and unrelated writers.
_VACUUM_RESERVE_BYTES = 64 * 1024 * 1024
_PRUNE_RESERVE_BYTES = 2 * MAX_PENDING_WAL_BYTES


def _vacuum_space_required(db: sqlite3.Connection) -> int:
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    page_count = db.execute("PRAGMA page_count").fetchone()[0]
    free_pages = db.execute("PRAGMA freelist_count").fetchone()[0]
    return 3 * (page_count - free_pages) * page_size + _VACUUM_RESERVE_BYTES


def _check_database(db: sqlite3.Connection) -> None:
    if [tuple(row) for row in db.execute("PRAGMA quick_check")] != [("ok",)]:
        raise sqlite3.DatabaseError("SQLite quick_check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise sqlite3.DatabaseError("SQLite foreign_key_check failed")


def migrate_legacy_checkpoint_database(database) -> bool:
    """Reclaim physical space once, before the Controller accepts requests.

    Do not replace the database inode: even an atomic rename can split writers
    across old and new files. SQLite's rollback journal and exclusive lock
    make in-place VACUUM recoverable after process interruption. The mode in
    the database header is the migration marker, so failures can retry on the
    next start without an external sentinel.
    """
    try:
        with database.connect() as db:
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 0:
                return False

        # Prune first so VACUUM's temporary storage depends on live data,
        # rather than the historical high-water mark. Avoid growing a pinned
        # WAL and leave the existing file intact on low-space systems.
        removed = 0
        while shutil.disk_usage(database.path.parent).free >= _PRUNE_RESERVE_BYTES:
            count = maintain_checkpoints(database, max_batches=MAINTENANCE_BATCHES)
            removed += count
            if count == 0:
                break
        if removed:
            log.info("Pruned %s legacy checkpoints before SQLite migration", removed)

        # A dedicated connection uses a short busy timeout. Another process
        # may own this database; defer instead of waiting indefinitely for it.
        db = sqlite3.connect(database.path, timeout=0.25, isolation_level=None)
        restore_wal = False
        try:
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 0:
                return False
            required = _vacuum_space_required(db)
            if min(shutil.disk_usage(database.path.parent).free,
                   shutil.disk_usage(tempfile.gettempdir()).free) < required:
                log.warning("Deferring legacy SQLite compaction: insufficient disk space "
                            "(need approximately %s bytes); will retry on next startup", required)
                return False
            # Changing NONE to INCREMENTAL requires rollback-journal mode.
            # TRUNCATE must succeed before the mode change. A pinned reader
            # or another open WAL connection makes this attempt fail safely.
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                log.warning("Deferring legacy SQLite compaction: WAL is busy")
                return False
            original_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                log.warning("Deferring legacy SQLite compaction: cannot acquire rollback journal")
                return False
            restore_wal = original_mode == "wal"
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN EXCLUSIVE")
            db.execute("COMMIT")
            # Recheck after acquiring SQLite's exclusive lock. A peer may
            # have completed the migration or written more data meanwhile.
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 0:
                return False
            required = _vacuum_space_required(db)
            if min(shutil.disk_usage(database.path.parent).free,
                   shutil.disk_usage(tempfile.gettempdir()).free) < required:
                log.warning("Deferring legacy SQLite compaction: insufficient disk space")
                return False
            _check_database(db)
            before = database.path.stat().st_size
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("VACUUM")
            _check_database(db)
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                raise sqlite3.DatabaseError("SQLite incremental vacuum migration failed")
            log.info("Legacy SQLite compaction complete: %s -> %s bytes",
                     before, database.path.stat().st_size)
            return True
        finally:
            db.close()
            if restore_wal:
                # Release the exclusive rollback-journal lock before restoring
                # WAL. SQLiteDatabase also restores WAL on every cold start.
                with database.connect() as connection:
                    connection.execute("PRAGMA journal_mode=WAL").fetchone()
    except (OSError, sqlite3.Error):
        log.warning("Legacy SQLite compaction deferred; will retry on next startup",
                    exc_info=True)
        return False


def reclaim_free_pages(database, *, pages: int = 1024) -> None:
    """Incremental vacuum is safe for new or explicitly rebuilt databases.

    Legacy databases are migrated before serving requests. Never run a full
    VACUUM against a live Controller.
    """
    with database.connect() as db:
        if (db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
                and db.execute("PRAGMA freelist_count").fetchone()[0] >= pages):
            db.execute(f"PRAGMA incremental_vacuum({int(pages)})").fetchall()


async def serve_checkpoint_maintenance(database) -> None:
    """Run cleanup outside the event loop, including once after startup."""
    while True:
        stop = threading.Event()

        def maintain(cancel: threading.Event):
            removed = maintain_checkpoints(database, stop=cancel, max_batches=MAINTENANCE_BATCHES)
            if not cancel.is_set() and not _wal_backlogged(database):
                reclaim_free_pages(database)
            return removed

        task = asyncio.create_task(asyncio.to_thread(maintain, stop))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            # Do not leave a writer running after the Controller has shut down.
            await asyncio.gather(task, return_exceptions=True)
            raise
        except Exception:
            log.exception("Checkpoint maintenance failed")
        await asyncio.sleep(10 if task.done() and not task.cancelled()
                            and task.exception() is None and task.result() >= PRUNE_BATCH else 60)


class CheckpointTooLargeError(ValueError):
    code = "CHECKPOINT_TOO_LARGE"

    def __init__(self, size: int, limit: int):
        self.bytes = size
        self.limit = limit
        super().__init__(f"Checkpoint state is {size} bytes, over the {limit} byte durable limit")


def _durable_trims(checkpoint: Mapping):
    """Yield progressively smaller durable copies of an oversized snapshot.

    A tool message's `content` already holds the model-visible result, so
    `raw_result` and `artifact` are replay conveniences rather than
    authoritative history. Shedding them keeps a completed turn durable;
    refusing to persist it throws the whole generation away. The newest artifact
    is kept for as long as possible so the most recent image still replays.
    """
    values = checkpoint.get("channel_values")
    messages = values.get("messages") if isinstance(values, Mapping) else None
    if not isinstance(messages, list):
        return
    trimmed = copy.deepcopy(dict(checkpoint))
    tools = [message for message in trimmed["channel_values"]["messages"]
             if isinstance(message, dict) and message.get("role") == "tool"]
    for message in tools:
        message.pop("raw_result", None)
    yield trimmed
    artifacts = [message for message in tools
                 if isinstance(message.get("artifact"), dict) and message["artifact"].get("content")]
    if not artifacts:
        return
    for keep in (1, 0):
        for message in artifacts[:max(0, len(artifacts) - keep)]:
            message["artifact"] = {**message["artifact"], "content": []}
        yield trimmed


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def has_resumable_write(writes: Sequence[tuple[str, Any]]) -> bool:
    return any(channel == "__interrupt__" or not channel.startswith("__") for channel, _ in writes)


class SQLiteCheckpointSaver:
    """Owned checkpoint tuples in the Controller's existing SQLite database.

    Ordinary writes use LibreChat's durability=exit anchoring rule. Event-actor
    candidate heads are retained even without an interrupt, as in the original.
    Pending bookkeeping is staged transactionally instead of in process memory;
    readers cannot observe a tuple until its checkpoint is committed. A clean
    exit removes staged rows, and TTL cleanup reclaims abandoned placeholders.
    """

    def __init__(self, database: Any, owner: str, *, ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 hard_limit_bytes: int = CHECKPOINT_HARD_LIMIT_BYTES,
                 warn_bytes: int = CHECKPOINT_WARN_BYTES, actor_lease=None,
                 history_limit: int | None = None):
        if not isinstance(owner, str) or not owner:
            raise ValueError("Checkpoint owner is required")
        if ttl_seconds <= 0 or hard_limit_bytes <= 0 or warn_bytes <= 0:
            raise ValueError("Checkpoint limits must be positive")
        if actor_lease is not None and actor_lease.owner != owner:
            raise PermissionError("Checkpoint actor lease owner mismatch")
        if history_limit is not None and history_limit < 2:
            raise ValueError("Runtime checkpoint history must retain a predecessor")
        self.history_limit = history_limit
        self.database = database
        self.owner = owner
        self.actor_lease = actor_lease
        self.ttl_seconds = ttl_seconds
        self.hard_limit_bytes = hard_limit_bytes
        self.warn_bytes = warn_bytes
        with database.connect() as db:
            db.executescript(_SCHEMA)

    def config(self, thread_id: str, generation_namespace: str, *, checkpoint_ns: str = "",
               checkpoint_id: str | None = None, event_actor: bool = False) -> dict:
        result = {"thread_id": thread_id, "checkpoint_ns": checkpoint_ns,
                  NAMESPACE_KEY: generation_namespace, OWNER_KEY: self.owner}
        if checkpoint_id is not None:
            result["checkpoint_id"] = checkpoint_id
        if event_actor:
            result[EVENT_ACTOR_KEY] = generation_namespace
        config = {"configurable": result}
        self._identity(config)
        return config

    def _identity(self, config: Mapping) -> tuple[str, str, str | None]:
        values = config.get("configurable", {})
        if values.get(OWNER_KEY, self.owner) != self.owner:
            raise PermissionError("Checkpoint owner mismatch")
        thread = values.get("thread_id")
        graph_ns = values.get("checkpoint_ns", "")
        generation = values.get(NAMESPACE_KEY)
        checkpoint_id = values.get("checkpoint_id")
        if (not isinstance(thread, str) or not thread or not isinstance(graph_ns, str)
                or not isinstance(generation, str) or not generation
                or (checkpoint_id is not None and not isinstance(checkpoint_id, str))):
            raise ValueError("Invalid owned checkpoint identity")
        return thread, generation + ("|" + graph_ns if graph_ns else ""), checkpoint_id

    def _result_config(self, requested: Mapping, checkpoint_id: str) -> dict:
        result = copy.deepcopy(dict(requested))
        result["configurable"] = {**result.get("configurable", {}), OWNER_KEY: self.owner,
                                  "checkpoint_id": checkpoint_id}
        return result

    def put_writes(self, config: Mapping, writes: Sequence[tuple[str, Any]], task_id: str) -> None:
        thread, namespace, checkpoint_id = self._identity(config)
        if checkpoint_id is None:
            raise ValueError("Owned writes require a checkpoint id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("Checkpoint task id is required")
        if any(not isinstance(channel, str) for channel, _ in writes):
            raise ValueError("Checkpoint channels must be strings")
        # Serialize every value before taking the transaction: one invalid value
        # must never leave a partial sibling batch marked as complete.
        rows = [(self.owner, thread, namespace, checkpoint_id, task_id,
                 WRITES_IDX_MAP.get(channel, index), channel, _json(value))
                for index, (channel, value) in enumerate(writes)]
        anchored = int(has_resumable_write(writes))
        all_special = all(channel in WRITES_IDX_MAP for channel, _ in writes)
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.actor_lease is not None:
                self.actor_lease.assert_current(db)
            if self.history_limit is not None:
                cutoff = _history_cutoff(db, (self.owner, thread, namespace), self.history_limit)
                if cutoff is not None and checkpoint_id < cutoff:
                    # A late graph write for a retired superstep is already
                    # represented by a committed successor. Do not resurrect it.
                    return
            db.execute("INSERT INTO agent_checkpoints(owner,thread_id,checkpoint_ns,checkpoint_id,anchored,expires_at) "
                       "VALUES(?,?,?,?,?,?) ON CONFLICT(owner,thread_id,checkpoint_ns,checkpoint_id) DO UPDATE SET "
                       "anchored=max(anchored,excluded.anchored),expires_at=max(expires_at,excluded.expires_at)",
                       (self.owner, thread, namespace, checkpoint_id, anchored, time.time() + self.ttl_seconds))
            conflict = ("DO UPDATE SET channel=excluded.channel,value=excluded.value" if all_special else "DO NOTHING")
            db.executemany("INSERT INTO agent_checkpoint_writes VALUES(?,?,?,?,?,?,?,?) "
                           "ON CONFLICT(owner,thread_id,checkpoint_ns,checkpoint_id,task_id,idx) " + conflict, rows)

    def put(self, config: Mapping, checkpoint: Mapping, metadata: Mapping) -> dict:
        thread, namespace, parent_id = self._identity(config)
        checkpoint_id = checkpoint.get("id")
        if not isinstance(checkpoint_id, str) or not checkpoint_id:
            raise ValueError("Checkpoint id is required")
        state, meta = _json(checkpoint), _json(metadata)
        size = len(state.encode("utf-8")) + len(meta.encode("utf-8"))
        if size > self.hard_limit_bytes:
            for candidate in _durable_trims(checkpoint):
                state = _json(candidate)
                size = len(state.encode("utf-8")) + len(meta.encode("utf-8"))
                if size <= self.hard_limit_bytes:
                    log.warning("Durable checkpoint trimmed to fit the %s byte limit: %s bytes",
                                self.hard_limit_bytes, size)
                    checkpoint = candidate
                    break
            else:
                state = _json(checkpoint)
                size = len(state.encode("utf-8")) + len(meta.encode("utf-8"))
        if size > self.hard_limit_bytes:
            raise CheckpointTooLargeError(size, self.hard_limit_bytes)
        if size >= self.warn_bytes:
            log.warning("Durable checkpoint exceeds soft size threshold: %s bytes", size)
        key = self.owner, thread, namespace, checkpoint_id
        event_actor = config.get("configurable", {}).get(EVENT_ACTOR_KEY)
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self.actor_lease is not None:
                self.actor_lease.assert_current(db)
            existing = db.execute("SELECT anchored FROM agent_checkpoints WHERE "
                                  "owner=? AND thread_id=? AND checkpoint_ns=? AND checkpoint_id=?", key).fetchone()
            if not event_actor and (existing is None or not existing["anchored"]):
                db.execute("DELETE FROM agent_checkpoints WHERE owner=? AND thread_id=? "
                           "AND checkpoint_ns=? AND checkpoint_id=?", key)
            else:
                db.execute("INSERT INTO agent_checkpoints VALUES(?,?,?,?,?,?,?,?,?) "
                           "ON CONFLICT(owner,thread_id,checkpoint_ns,checkpoint_id) DO UPDATE SET "
                           "parent_id=excluded.parent_id,checkpoint=excluded.checkpoint,metadata=excluded.metadata,"
                           "expires_at=excluded.expires_at",
                           (*key, parent_id, state, meta, 1, time.time() + self.ttl_seconds))
                if self.history_limit is not None:
                    _trim_history(db, key[:3], self.history_limit)
        return self._result_config(config, checkpoint_id)

    def _tuple(self, db: Any, row: Any, requested: Mapping) -> dict:
        writes = db.execute("SELECT task_id,channel,value FROM agent_checkpoint_writes WHERE "
                            "owner=? AND thread_id=? AND checkpoint_ns=? AND checkpoint_id=? ORDER BY task_id,idx",
                            (self.owner, row["thread_id"], row["checkpoint_ns"], row["checkpoint_id"])).fetchall()
        result = {"config": self._result_config(requested, row["checkpoint_id"]),
                  "checkpoint": json.loads(row["checkpoint"]), "metadata": json.loads(row["metadata"]),
                  "pendingWrites": [(write["task_id"], write["channel"], json.loads(write["value"]))
                                    for write in writes]}
        if row["parent_id"] is not None:
            result["parentConfig"] = self._result_config(requested, row["parent_id"])
        return result

    def get_tuple(self, config: Mapping) -> dict | None:
        thread, namespace, checkpoint_id = self._identity(config)
        parameters: list[Any] = [self.owner, thread, namespace]
        query = "SELECT * FROM agent_checkpoints WHERE owner=? AND thread_id=? AND checkpoint_ns=? "
        query += "AND checkpoint IS NOT NULL"
        if checkpoint_id is not None:
            query += " AND checkpoint_id=?"
            parameters.append(checkpoint_id)
        with self.database.connect() as db:
            # Snapshot and pending writes must be read from the same SQLite
            # snapshot even when another actor commits and retires the head.
            db.execute("BEGIN")
            run = _run_status(db, self.owner, thread, namespace)
            if run is None or run["status"] not in {"running", "requires_action"}:
                query += " AND expires_at>?"
                parameters.append(time.time())
            row = db.execute(query + " ORDER BY checkpoint_id DESC LIMIT 1", parameters).fetchone()
            return self._tuple(db, row, config) if row else None

    def list(self, config: Mapping, *, before: Mapping | None = None,
             limit: int | None = None, filter: Mapping | None = None) -> Iterator[dict]:
        thread, namespace, _ = self._identity(config)
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("Invalid checkpoint list limit")
        filters = dict(filter or {})
        if any(isinstance(value, (Mapping, list)) for value in filters.values()):
            raise ValueError("Checkpoint metadata filters must be primitive")
        boundary = None if before is None else self._identity(before)[2]
        if before is not None and boundary is None:
            raise ValueError("Invalid checkpoint list boundary")
        with self.database.connect() as db:
            # Snapshot and pending writes must be read from the same SQLite
            # snapshot even when another actor commits and retires the head.
            db.execute("BEGIN")
            run = _run_status(db, self.owner, thread, namespace)
            query = ("SELECT * FROM agent_checkpoints WHERE owner=? AND thread_id=? AND checkpoint_ns=? "
                     "AND checkpoint IS NOT NULL")
            args: list[Any] = [self.owner, thread, namespace]
            if run is None or run["status"] not in {"running", "requires_action"}:
                query += " AND expires_at>?"
                args.append(time.time())
            if boundary is not None:
                query += " AND checkpoint_id<?"
                args.append(boundary)
            if limit == 0:
                return
            query += " ORDER BY checkpoint_id DESC"
            if limit is not None and not filters:
                query += " LIMIT ?"
                args.append(limit)
            results = []
            for row in db.execute(query, args):
                if all(json.loads(row["metadata"]).get(key) == value for key, value in filters.items()):
                    results.append(self._tuple(db, row, config))
                    if limit is not None and len(results) >= limit:
                        break
        yield from results

    def has_durable_interrupt(self, config: Mapping, interrupt_id: str) -> bool:
        if not interrupt_id or self._identity(config)[2] is None:
            return False
        result = self.get_tuple(config)
        if result is None:
            return False
        for _, channel, value in result["pendingWrites"]:
            if channel == "__interrupt__":
                values = value if isinstance(value, list) else [value]
                if any(isinstance(item, dict) and item.get("id") == interrupt_id for item in values):
                    return True
        return False

    def delete_generation(self, config: Mapping) -> int:
        thread, _, _ = self._identity(config)
        namespace = config["configurable"][NAMESPACE_KEY]
        with self.database.connect() as db:
            cursor = db.execute("DELETE FROM agent_checkpoints WHERE owner=? AND thread_id=? "
                                "AND (checkpoint_ns=? OR substr(checkpoint_ns,1,?)=?)",
                                (self.owner, thread, namespace, len(namespace) + 1, namespace + "|"))
            return cursor.rowcount

    def prune_expired(self) -> int:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            scopes = [tuple(row) for row in db.execute(
                "SELECT DISTINCT owner,thread_id,checkpoint_ns FROM agent_checkpoints WHERE owner=?",
                (self.owner,),
            )]
            removed = 0
            for scope in scopes:
                run = _run_status(db, *scope)
                if run is None or run["status"] not in {"running", "requires_action"}:
                    removed += db.execute(
                        "DELETE FROM agent_checkpoints WHERE owner=? AND thread_id=? AND checkpoint_ns=? "
                        "AND expires_at<=?", (*scope, time.time()),
                    ).rowcount
            return removed
