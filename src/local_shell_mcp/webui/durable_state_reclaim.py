"""Reclaim native image bytes duplicated inside persisted canonical model steps.

A tool message's `raw_result` kept the complete native MCP envelope, including
the original base64 image, while `content` and `artifact` already hold the
model-visible projection. No provider serializer or UI projection reads
`raw_result`, so those bytes were pure durable duplication: they doubled every
viewed image inside `runs.state` and inside every owned checkpoint, which both
bloated the state database and pushed a single large screenshot past the durable
checkpoint limit.

New turns no longer store them (see `mcp_projection._durable_raw_result`). This
module reclaims the copies already written, one run per transaction, and only
ever removes image payload bytes; text blocks, `structuredContent` and the
`content`/`artifact` projections are left exactly as they were.
"""
from __future__ import annotations

import asyncio
import json
import logging

from .mcp_projection import _durable_raw_result
from .storage import _json

log = logging.getLogger(__name__)
# The rewritten envelope must shrink by at least this much to be worth a write.
MIN_RECLAIMABLE_BYTES = 4096
BATCH_SIZE = 8
MAINTENANCE_SECONDS = 300


def _reclaimable(state: str) -> tuple[str, int] | None:
    """Return the slimmed state and bytes reclaimed, or None when unchanged."""
    try:
        parsed = json.loads(state)
    except (TypeError, ValueError):
        return None
    steps = parsed.get("modelSteps") if isinstance(parsed, dict) else None
    if not isinstance(steps, list):
        return None
    reclaimed = 0
    changed = False
    for message in steps:
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        raw = message.get("raw_result")
        if not isinstance(raw, str):
            continue
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            continue
        slimmed = _durable_raw_result(raw, value)
        if slimmed is raw or len(slimmed) >= len(raw):
            continue
        reclaimed += len(raw) - len(slimmed)
        message["raw_result"] = slimmed
        changed = True
    if not changed or reclaimed < MIN_RECLAIMABLE_BYTES:
        return None
    return _json(parsed), reclaimed


def reclaim_duplicated_tool_images(database, *, limit: int = BATCH_SIZE) -> int:
    """Slim persisted canonical steps in individually atomic transactions."""
    with database.connect() as db:
        ids = [row[0] for row in db.execute(
            "SELECT id FROM runs WHERE state IS NOT NULL "
            "AND instr(state,'\"raw_result\"')>0 ORDER BY id LIMIT ?", (limit,))]
    reclaimed = 0
    for run_id in ids:
        with database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                continue
            outcome = _reclaimable(row["state"])
            if outcome is None:
                continue
            slimmed, saved = outcome
            db.execute("UPDATE runs SET state=? WHERE id=?", (slimmed, run_id))
            reclaimed += saved
    return reclaimed


def reclaimable_bytes(database) -> int:
    """Bytes still duplicated by persisted tool envelopes, for diagnostics."""
    with database.connect() as db:
        rows = db.execute(
            "SELECT state FROM runs WHERE state IS NOT NULL "
            "AND instr(state,'\"raw_result\"')>0").fetchall()
    total = 0
    for row in rows:
        outcome = _reclaimable(row["state"])
        if outcome is not None:
            total += outcome[1]
    return total


async def serve_durable_state_reclaim(database) -> None:
    while True:
        try:
            while True:
                task = asyncio.create_task(
                    asyncio.to_thread(reclaim_duplicated_tool_images, database))
                try:
                    reclaimed = await asyncio.shield(task)
                except asyncio.CancelledError:
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                if reclaimed < MIN_RECLAIMABLE_BYTES:
                    break
                await asyncio.sleep(0.2)
        except Exception:
            log.exception("Durable state reclaim failed")
        await asyncio.sleep(MAINTENANCE_SECONDS)


__all__ = [
    "MIN_RECLAIMABLE_BYTES",
    "reclaim_duplicated_tool_images",
    "reclaimable_bytes",
    "serve_durable_state_reclaim",
]
