"""Server-owned queued follow-up turns for the Agents chat endpoint.

The WebUI queues a follow-up turn behind a running generation instead of
steering into it. Once a row exists here, the backend owns admission: the
client deliberately refuses to submit it (`useQueueDrain` returns a reveal, and
`ask()` refuses while a reveal is pending), so a queued row that is never
admitted would stay stuck forever. An older backend without these routes makes
the client downgrade the row to a local one and drain it itself.

Status meanings, matching the client receipt contract:

``queued``     durably enqueued, no admission attempt yet
``claimed``    a dispatcher took the row to admit it; no run exists yet
``admitted``   a real generation now owns the turn
``cancelled``  terminal; the owner removed it before admission
``dead``       terminal; admission failed and the turn will never run

``claimed`` together with ``failure_code='ADMISSION_INDETERMINATE'`` means the
backend holds a durable claim but cannot prove whether admission happened. The
client stops polling such a row and never resends it, so the row is retained
until an authoritative terminal status replaces it.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any

QUEUE_LIMIT = 10
MAX_TEXT_LENGTH = 16000
MAX_FILES = 10
MAX_QUOTES = 10
MAX_QUOTE_LENGTH = 1500
MAX_CLIENT_REQUEST_ID = 128
MAX_IDS = 100
MAX_SKILLS = 20
MAX_SKILL_ID = 128
CODE_APPROVAL_MODES = frozenset({"ask", "acceptEdits", "fullAccess"})
CLIENT_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
ADMISSION_INDETERMINATE = "ADMISSION_INDETERMINATE"
# Settled rows stay readable for the client's known-id reconciliation. The
# client keeps asking for an id while it still holds the row locally, and
# dropping it early would make a settled turn look lost.
SETTLED_RETENTION_MS = 30 * 60 * 1000

_TERMINAL = frozenset({"admitted", "cancelled", "dead"})
_PENDING = frozenset({"queued", "claimed"})


class QueuedTurnRejection(Exception):
    """A bounded origin rejection. The row was never committed."""

    def __init__(self, status: int, code: str, message: str | None = None):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(code)

    def body(self) -> dict:
        payload = {"code": self.code}
        if self.message is not None:
            payload["message"] = self.message
        return payload


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _stamp(value: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(value: Any, fallback: Any) -> Any:
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def _sanitized_files(value: Any) -> list[dict]:
    """Mirror the steer file contract so a queued turn replays identically."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise QueuedTurnRejection(400, "INVALID_FILES")
    if len(value) > MAX_FILES:
        raise QueuedTurnRejection(400, "TOO_MANY_FILES")
    allowed = {"type", "filepath", "filename", "height", "width", "bytes"}
    result = []
    for item in value:
        if (not isinstance(item, dict) or not isinstance(item.get("file_id"), str)
                or not item["file_id"]):
            raise QueuedTurnRejection(400, "INVALID_FILES")
        sanitized = {"file_id": item["file_id"]}
        for key in allowed:
            if key in item and (
                (key in {"type", "filepath", "filename"} and isinstance(item[key], str))
                or (key in {"height", "width", "bytes"} and type(item[key]) in (int, float))
            ):
                sanitized[key] = item[key]
        if item.get("llmDeliveryPath") in {"text", "provider", "none"}:
            sanitized["llmDeliveryPath"] = item["llmDeliveryPath"]
        result.append(sanitized)
    if len(_json(result).encode("utf-8")) > 64 * 1024:
        raise QueuedTurnRejection(400, "INVALID_FILES")
    return result


def _sanitized_quotes(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise QueuedTurnRejection(400, "INVALID_QUOTES")
    result: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            result.append(item.strip()[:MAX_QUOTE_LENGTH])
            if len(result) == MAX_QUOTES:
                break
    return result


def _sanitized_skills(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_SKILLS:
        raise QueuedTurnRejection(400, "INVALID_MANUAL_SKILLS")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_SKILL_ID:
            raise QueuedTurnRejection(400, "INVALID_MANUAL_SKILLS")
        result.append(item.strip())
    return result


def merged_text(text: str, quotes: list[str]) -> str:
    """Apply queued quotes with the same shape a steer uses."""
    blocks = ["\n".join("> " + line for line in quote.split("\n")) for quote in quotes]
    return "\n\n".join([*blocks, text]) if blocks else text


@dataclass
class QueuedTurnStore:
    database: Any

    @staticmethod
    def capability(*, protocol_version: int | None = None) -> dict:
        payload = {"supported": True, "durability": "durable"}
        if protocol_version == 2:
            payload["protocolVersion"] = 2
        return payload

    @staticmethod
    def receipt(row: Any) -> dict:
        """Project the exact wire receipt the client validates against."""
        files = _loads(row["files"], [])
        quotes = _loads(row["quotes"], [])
        skills = _loads(row["manual_skills"], [])
        payload = {
            "queuedTurnId": row["id"],
            "conversationId": row["conversation_id"],
            "parentMessageId": row["parent_message_id"],
            "clientRequestId": row["client_request_id"],
            "text": row["text"],
            "status": row["status"],
            "revision": row["revision"],
            "createdAt": _stamp(row["created_at"]),
            "updatedAt": _stamp(row["updated_at"]),
        }
        if files:
            payload["files"] = files
        if quotes:
            payload["quotes"] = quotes
        if skills:
            payload["manualSkills"] = skills
        if row["code_approval_mode"] is not None:
            payload["codeApprovalMode"] = row["code_approval_mode"]
        if row["priority"]:
            payload["priority"] = True
        if row["expected_predecessor_created_at"] is not None:
            payload["expectedPredecessorCreatedAt"] = row["expected_predecessor_created_at"]
        if row["effective_predecessor_created_at"] is not None:
            payload["effectivePredecessorCreatedAt"] = row["effective_predecessor_created_at"]
        if row["root_predecessor"]:
            payload["rootPredecessor"] = True
        if row["failure_code"] is not None:
            failure = {"code": row["failure_code"]}
            if row["failure_message"] is not None:
                failure["message"] = row["failure_message"][:2048]
            payload["failure"] = failure
        return payload

    def enqueue(self, owner: str, body: dict, *, protocol_version: int | None = None,
                granted_scopes: frozenset[str] = frozenset()) -> dict:
        conversation_id = body.get("conversationId")
        if not isinstance(conversation_id, str) or not conversation_id.strip() or conversation_id == "new":
            raise QueuedTurnRejection(400, "INVALID_CONVERSATION")
        conversation_id = conversation_id.strip()
        parent_message_id = body.get("parentMessageId")
        if not isinstance(parent_message_id, str) or not parent_message_id.strip():
            raise QueuedTurnRejection(400, "INVALID_PARENT_MESSAGE")
        parent_message_id = parent_message_id.strip()
        client_request_id = body.get("clientRequestId")
        if (not isinstance(client_request_id, str)
                or not CLIENT_REQUEST_ID_PATTERN.fullmatch(client_request_id)):
            raise QueuedTurnRejection(400, "INVALID_CLIENT_REQUEST_ID")
        raw_text = body.get("text")
        if not isinstance(raw_text, str) or not raw_text.replace("\x00", "").strip():
            raise QueuedTurnRejection(400, "EMPTY_TEXT")
        text = raw_text.replace("\x00", "").strip()
        if len(text) > MAX_TEXT_LENGTH:
            raise QueuedTurnRejection(413, "QUEUED_TURN_TOO_LONG", f"maxLength={MAX_TEXT_LENGTH}")
        code_approval_mode = body.get("codeApprovalMode")
        if code_approval_mode is not None and code_approval_mode not in CODE_APPROVAL_MODES:
            raise QueuedTurnRejection(400, "INVALID_CODE_APPROVAL_MODE")
        if code_approval_mode is not None and protocol_version != 2:
            # v1 cannot preserve an approval snapshot through admission.
            raise QueuedTurnRejection(409, "QUEUED_TURN_PROTOCOL_REQUIRED")
        priority = body.get("priority") is True
        expected = body.get("expectedPredecessorCreatedAt")
        if expected is not None and (type(expected) is not int or expected < 0):
            raise QueuedTurnRejection(400, "INVALID_PREDECESSOR_EPOCH")
        files = _sanitized_files(body.get("files"))
        quotes = _sanitized_quotes(body.get("quotes"))
        skills = _sanitized_skills(body.get("manualSkills"))

        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM conversations WHERE id=? AND owner=?",
                          (conversation_id, owner)).fetchone() is None:
                raise QueuedTurnRejection(404, "CONVERSATION_NOT_FOUND")
            if db.execute("SELECT 1 FROM messages WHERE id=? AND conversation_id=?",
                          (parent_message_id, conversation_id)).fetchone() is None:
                raise QueuedTurnRejection(404, "PARENT_MESSAGE_NOT_FOUND")
            existing = db.execute(
                "SELECT * FROM agent_queued_turns WHERE owner=? AND conversation_id=? "
                "AND client_request_id=?",
                (owner, conversation_id, client_request_id),
            ).fetchone()
            if existing is not None:
                # A retried POST must return its original row, never a second one.
                if existing["text"] != text or _loads(existing["files"], []) != files:
                    raise QueuedTurnRejection(409, "QUEUED_TURN_IDEMPOTENCY_CONFLICT")
                return {"receipt": self.receipt(existing), "replayed": True,
                        "capability": self.capability(protocol_version=protocol_version)}
            if files:
                from .attachments import resolve_files

                try:
                    files = resolve_files(db, owner, files)
                except (KeyError, ValueError) as exc:
                    raise QueuedTurnRejection(400, "INVALID_FILES") from exc
            pending = db.execute(
                "SELECT COUNT(*) FROM agent_queued_turns WHERE owner=? AND conversation_id=? "
                "AND status IN ('queued','claimed')",
                (owner, conversation_id),
            ).fetchone()[0]
            if pending >= QUEUE_LIMIT:
                raise QueuedTurnRejection(429, "QUEUED_TURN_QUEUE_FULL")
            revision = db.execute(
                "SELECT COALESCE(MAX(revision),0)+1 FROM agent_queued_turns "
                "WHERE owner=? AND conversation_id=?",
                (owner, conversation_id),
            ).fetchone()[0]
            now = _now_ms()
            row_id = "qt_" + uuid.uuid4().hex
            db.execute(
                "INSERT INTO agent_queued_turns(id,owner,conversation_id,parent_message_id,"
                "client_request_id,revision,status,text,files,quotes,manual_skills,"
                "code_approval_mode,priority,expected_predecessor_created_at,granted_scopes,"
                "created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, owner, conversation_id, parent_message_id, client_request_id, revision,
                 "queued", text, _json(files), _json(quotes), _json(skills), code_approval_mode,
                 int(priority), expected, _json(sorted(granted_scopes)), now, now),
            )
            created = db.execute("SELECT * FROM agent_queued_turns WHERE id=?", (row_id,)).fetchone()
        return {"receipt": self.receipt(created), "replayed": False,
                "capability": self.capability(protocol_version=protocol_version)}

    def list(self, owner: str, conversation_id: str, client_request_ids: list[str]) -> dict:
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise QueuedTurnRejection(400, "INVALID_CONVERSATION")
        conversation_id = conversation_id.strip()
        if len(client_request_ids) > MAX_IDS:
            raise QueuedTurnRejection(400, "TOO_MANY_CLIENT_REQUEST_IDS")
        with self.database.connect() as db:
            if db.execute("SELECT 1 FROM conversations WHERE id=? AND owner=?",
                          (conversation_id, owner)).fetchone() is None:
                raise QueuedTurnRejection(404, "CONVERSATION_NOT_FOUND")
            # Every pending row is always returned. Dropping one would silently
            # delete its chip on the client, which treats this as authoritative.
            rows = list(db.execute(
                "SELECT * FROM agent_queued_turns WHERE owner=? AND conversation_id=? "
                "AND status IN ('queued','claimed') ORDER BY revision",
                (owner, conversation_id),
            ))
            # Known ids must still resolve after they settle, or the client
            # cannot distinguish "settled" from "lost".
            if client_request_ids:
                marks = ",".join("?" for _ in client_request_ids)
                rows.extend(db.execute(
                    "SELECT * FROM agent_queued_turns WHERE owner=? AND conversation_id=? "
                    f"AND client_request_id IN ({marks}) ORDER BY revision",
                    (owner, conversation_id, *client_request_ids),
                ))
            revision = db.execute(
                "SELECT COALESCE(MAX(revision),0) FROM agent_queued_turns "
                "WHERE owner=? AND conversation_id=?",
                (owner, conversation_id),
            ).fetchone()[0]
        seen: dict[str, dict] = {}
        for row in rows:
            seen.setdefault(row["id"], self.receipt(row))
        return {"queuedTurns": list(seen.values()), "revision": revision,
                "capability": self.capability()}

    def cancel(self, owner: str, queued_turn_id: str) -> dict:
        if not isinstance(queued_turn_id, str) or not queued_turn_id.strip():
            raise QueuedTurnRejection(400, "INVALID_QUEUED_TURN_ID")
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM agent_queued_turns WHERE id=? AND owner=?",
                             (queued_turn_id, owner)).fetchone()
            if row is None:
                raise QueuedTurnRejection(404, "QUEUED_TURN_NOT_FOUND")
            if row["status"] == "cancelled":
                return {"receipt": self.receipt(row)}
            if row["status"] in {"admitted", "dead"}:
                # The client requires status 'cancelled'; anything else is a
                # failed cancel, which is the honest answer once it ran.
                raise QueuedTurnRejection(409, "QUEUED_TURN_NOT_CANCELLABLE",
                                          f"status={row['status']}")
            if row["status"] == "claimed" and row["failure_code"] == ADMISSION_INDETERMINATE:
                # An indeterminate claim may already own a run. Releasing it
                # would risk a duplicate submission.
                raise QueuedTurnRejection(409, "QUEUED_TURN_ADMISSION_INDETERMINATE")
            db.execute(
                "UPDATE agent_queued_turns SET status='cancelled',failure_code=NULL,"
                "failure_message=NULL,updated_at=? WHERE id=? AND owner=?",
                (_now_ms(), queued_turn_id, owner),
            )
            updated = db.execute("SELECT * FROM agent_queued_turns WHERE id=? AND owner=?",
                                 (queued_turn_id, owner)).fetchone()
        return {"receipt": self.receipt(updated)}

    def claim(self, owner: str, conversation_id: str) -> Any | None:
        """Take the head pending row for admission, highest priority first."""
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM agent_queued_turns WHERE owner=? AND conversation_id=? "
                "AND status IN ('queued','claimed') "
                "AND (status='queued' OR failure_code IS NULL) "
                "ORDER BY priority DESC, revision ASC LIMIT 1",
                (owner, conversation_id),
            ).fetchone()
            if row is None:
                return None
            if row["status"] != "claimed":
                db.execute(
                    "UPDATE agent_queued_turns SET status='claimed',updated_at=? WHERE id=?",
                    (_now_ms(), row["id"]),
                )
                row = db.execute("SELECT * FROM agent_queued_turns WHERE id=?",
                                 (row["id"],)).fetchone()
            return row

    def mark_admitted(self, queued_turn_id: str, run_id: str, *,
                      effective_predecessor_created_at: int | None,
                      root_predecessor: bool) -> None:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE agent_queued_turns SET status='admitted',admitted_run_id=?,"
                "effective_predecessor_created_at=?,root_predecessor=?,failure_code=NULL,"
                "failure_message=NULL,updated_at=? WHERE id=? AND status IN ('queued','claimed')",
                (run_id, effective_predecessor_created_at, int(root_predecessor),
                 _now_ms(), queued_turn_id),
            )

    def mark_indeterminate(self, queued_turn_id: str, message: str) -> None:
        """Retain a durable claim that cannot prove admission either way."""
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE agent_queued_turns SET status='claimed',failure_code=?,failure_message=?,"
                "updated_at=? WHERE id=? AND status IN ('queued','claimed')",
                (ADMISSION_INDETERMINATE, message[:2048], _now_ms(), queued_turn_id),
            )

    def mark_dead(self, queued_turn_id: str, message: str) -> None:
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE agent_queued_turns SET status='dead',failure_code='ADMISSION_FAILED',"
                "failure_message=?,updated_at=? WHERE id=? AND status IN ('queued','claimed')",
                (message[:2048], _now_ms(), queued_turn_id),
            )

    def has_pending(self, owner: str, conversation_id: str) -> bool:
        with self.database.connect() as db:
            return db.execute(
                "SELECT 1 FROM agent_queued_turns WHERE owner=? AND conversation_id=? "
                "AND status IN ('queued','claimed') LIMIT 1",
                (owner, conversation_id),
            ).fetchone() is not None

    def prune_settled(self) -> int:
        """Drop settled rows past the client's reconciliation window."""
        cutoff = _now_ms() - SETTLED_RETENTION_MS
        with self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                "DELETE FROM agent_queued_turns WHERE status IN ('admitted','cancelled','dead') "
                "AND updated_at < ?",
                (cutoff,),
            )
            return cursor.rowcount
