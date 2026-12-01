"""Retire transient SSE logs after their authoritative history is committed."""
from __future__ import annotations

import asyncio
import json
import logging

from .storage import WorkspaceRepository, _json, _now

log = logging.getLogger(__name__)
# A reconnecting client has ample time to consume the original stream.
RETENTION_SECONDS = 3600
MAINTENANCE_SECONDS = 60
BATCH_SIZE = 16


def compact_generation_events(database, *, now: int | None = None,
                              limit: int = BATCH_SIZE) -> int:
    """Compact eligible terminal runs in individually atomic transactions.

    Keep the terminal cursor and small completion envelope, not duplicate
    message bodies. Memory artifacts remain authoritative in the event log.
    Event deliveries still awaiting host-tool evidence are fenced until settled.
    """
    cutoff = (_now() if now is None else now) - RETENTION_SECONDS * 1_000_000
    eligible = ("r.events_compacted=0 AND r.status IN ('complete','aborted','error','interrupted') "
                "AND r.terminal_at<=? AND NOT EXISTS (SELECT 1 FROM agent_event_deliveries d "
                "WHERE d.run_id=r.id AND d.status IN ('pending','leased')) "
                "AND EXISTS (SELECT 1 FROM generation_events e WHERE e.run_id=r.id "
                "AND json_extract(e.data,'$.final')=1)")
    with database.connect() as db:
        ids = [row[0] for row in db.execute(
            "SELECT r.id FROM runs r WHERE " + eligible +
            " ORDER BY r.terminal_at,r.id LIMIT ?", (cutoff, limit))]
    compacted = 0
    for run_id in ids:
        with database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM runs r WHERE r.id=? AND " + eligible,
                              (run_id, cutoff)).fetchone():
                continue
            final = db.execute(
                "SELECT seq,data FROM generation_events WHERE run_id=? "
                "AND json_extract(data,'$.final')=1 ORDER BY seq DESC LIMIT 1",
                (run_id,)).fetchone()
            if final is None:
                continue
            event = json.loads(final["data"])
            # IDs are sufficient to project the current durable messages.
            for key in ("requestMessage", "responseMessage"):
                message = event.get(key)
                if isinstance(message, dict) and isinstance(message.get("messageId"), str):
                    event[key] = {"messageId": message["messageId"]}
            db.execute("UPDATE generation_events SET data=? WHERE seq=?",
                       (_json(event), final["seq"]))
            # Memory events have no file backing and are the trusted artifact
            # source for history. Never delete them as transient SSE deltas.
            db.execute("DELETE FROM generation_events WHERE run_id=? AND seq!=? "
                       "AND NOT coalesce(json_extract(data,'$.event')='attachment' "
                       "AND json_extract(data,'$.data.type')='memory',0)",
                       (run_id, final["seq"]))
            db.execute("UPDATE runs SET events_compacted=1 WHERE id=?", (run_id,))
            compacted += 1
    return compacted


def hydrate_terminal_event(db, conversation_id: str, event: dict) -> dict:
    """Reconstruct compacted final SSE from owned message rows; never resurrect deletions."""
    for key in ("requestMessage", "responseMessage"):
        ref = event.get(key)
        if not isinstance(ref, dict) or set(ref) != {"messageId"}:
            continue
        row = db.execute("SELECT * FROM messages WHERE id=? AND conversation_id=?",
                         (ref["messageId"], conversation_id)).fetchone()
        if row is None:
            event.pop(key)
        else:
            event[key] = WorkspaceRepository._message(row)
            if key == "responseMessage":
                event[key].setdefault("content", [])
    return event


async def serve_generation_event_retention(database) -> None:
    while True:
        try:
            # Drain an upgrade backlog in small transactions; yield between
            # batches so active generation writers can continue.
            while True:
                task = asyncio.create_task(asyncio.to_thread(compact_generation_events, database))
                try:
                    count = await asyncio.shield(task)
                except asyncio.CancelledError:
                    # Do not leave a SQLite writer behind during shutdown.
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                if count < BATCH_SIZE:
                    break
                await asyncio.sleep(0.1)
        except Exception:
            log.exception("Generation event retention failed")
        await asyncio.sleep(MAINTENANCE_SECONDS)
