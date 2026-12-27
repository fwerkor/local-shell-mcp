"""Server-owned queued follow-up turns: contract, authorization and admission.

The WebUI refuses to submit a queued turn itself once the backend owns a row,
so these tests pin the three things that must hold for the feature to work at
all: the wire contract matches the client, a sign-out stops an already queued
turn, and a cleanly completed run actually admits the next one.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from conftest import poll_until_deadline
from starlette.applications import Starlette

from local_shell_mcp.settings import get_settings
from local_shell_mcp.webui import generation_routes, misc_routes, routes
from local_shell_mcp.webui.providers import ProviderConfig


def _app() -> Starlette:
    return Starlette(routes=[*generation_routes.generation_routes(),
                             *routes.webui_routes(), *misc_routes.misc_routes()])


@pytest.fixture
def queued_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path / "workspace"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    # Admission resolves the channel itself, outside any request monkeypatch.
    monkeypatch.setenv("LOCAL_SHELL_MCP_MODEL_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("LOCAL_SHELL_MCP_MODEL_API_KEY", "test-only-key")
    monkeypatch.delenv("LOCAL_SHELL_MCP_STATE_BACKEND", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _seed(client: httpx.AsyncClient, text: str = "first") -> str:
    """Create a conversation with one committed assistant message."""
    cid = (await client.post("/api/convos", json={"title": "Queued"})).json()["conversationId"]
    from local_shell_mcp.webui.routes import _repo

    repo = _repo()
    repo.add_message("local", cid, {
        "messageId": "seed-user", "parentMessageId": "00000000-0000-0000-0000-000000000000",
        "role": "user", "text": text, "sender": "User", "isCreatedByUser": True,
    })
    repo.add_message("local", cid, {
        "messageId": "seed-assistant", "parentMessageId": "seed-user",
        "role": "assistant", "text": "done", "sender": "model", "isCreatedByUser": False,
    })
    return cid


@pytest.mark.asyncio
async def test_queued_turn_round_trip_matches_client_contract(queued_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        enqueue = await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "req-1", "text": "keep going",
            "quotes": ["quoted"], "manualSkills": ["skill-a"],
            "priority": True, "expectedPredecessorCreatedAt": 1700000000000,
        })
        assert enqueue.status_code == 202, enqueue.text
        body = enqueue.json()
        receipt = body["receipt"]
        # Every field the client receipt schema requires.
        for field in ("queuedTurnId", "conversationId", "parentMessageId", "clientRequestId",
                      "text", "status", "revision", "createdAt", "updatedAt"):
            assert field in receipt, field
        assert receipt["status"] == "queued"
        assert receipt["priority"] is True
        assert receipt["quotes"] == ["quoted"]
        assert receipt["manualSkills"] == ["skill-a"]
        assert receipt["expectedPredecessorCreatedAt"] == 1700000000000
        assert body["capability"] == {"supported": True, "durability": "durable"}
        # createdAt must be Date.parse-able or the client sorts the row as 0.
        from datetime import datetime

        assert datetime.fromisoformat(receipt["createdAt"].replace("Z", "+00:00"))
        # Scopes are captured for admission and must never be echoed back.
        assert "granted_scopes" not in receipt

        listed = await client.get("/api/agents/chat/queued-turns",
                                  params={"conversationId": cid, "clientRequestIds": "req-1"})
        assert listed.status_code == 200, listed.text
        assert [item["queuedTurnId"] for item in listed.json()["queuedTurns"]] == [receipt["queuedTurnId"]]

        cancelled = await client.delete(f"/api/agents/chat/queued-turns/{receipt['queuedTurnId']}")
        assert cancelled.status_code == 200, cancelled.text
        # The client treats anything but 'cancelled' as a failed cancel.
        assert cancelled.json()["receipt"]["status"] == "cancelled"

        # A settled id must still resolve, or the client cannot tell settled
        # from lost.
        after = await client.get("/api/agents/chat/queued-turns",
                                 params={"conversationId": cid, "clientRequestIds": "req-1"})
        assert after.json()["queuedTurns"][0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_queued_turn_rejections_are_bounded(queued_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        base = {"conversationId": cid, "parentMessageId": "seed-assistant", "text": "x"}
        cases = [
            ({**base, "clientRequestId": "a", "text": "   "}, 400, "EMPTY_TEXT"),
            ({**base, "clientRequestId": "b", "parentMessageId": "missing"}, 404, "PARENT_MESSAGE_NOT_FOUND"),
            ({**base, "clientRequestId": "bad id!"}, 400, "INVALID_CLIENT_REQUEST_ID"),
            ({**base, "clientRequestId": "c", "conversationId": "new"}, 400, "INVALID_CONVERSATION"),
            ({**base, "clientRequestId": "d", "codeApprovalMode": "ask"}, 409, "QUEUED_TURN_PROTOCOL_REQUIRED"),
            ({**base, "clientRequestId": "e", "expectedPredecessorCreatedAt": -1}, 400, "INVALID_PREDECESSOR_EPOCH"),
        ]
        for payload, status, code in cases:
            response = await client.post("/api/agents/chat/queued-turns", json=payload)
            assert response.status_code == status, (code, response.text)
            # A structured code makes a 404 a definite rejection rather than
            # "backend does not support queued turns".
            assert response.json()["code"] == code
        assert (await client.delete("/api/agents/chat/queued-turns/qt_missing")).status_code == 404


@pytest.mark.asyncio
async def test_v2_preserves_approval_snapshot(queued_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        response = await client.post("/api/agents/chat/queued-turns/v2", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "v2-1", "text": "approve", "codeApprovalMode": "acceptEdits",
        })
        assert response.status_code == 202, response.text
        assert response.json()["receipt"]["codeApprovalMode"] == "acceptEdits"
        assert response.json()["capability"]["protocolVersion"] == 2


@pytest.mark.asyncio
async def test_enqueue_is_idempotent_per_client_request_id(queued_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        payload = {"conversationId": cid, "parentMessageId": "seed-assistant",
                   "clientRequestId": "same", "text": "once",
                   "quotes": ["quoted context"], "manualSkills": ["skill-a"]}
        first = (await client.post("/api/agents/chat/queued-turns", json=payload)).json()["receipt"]
        second = (await client.post("/api/agents/chat/queued-turns", json=payload)).json()["receipt"]
        # A retried POST must never create a second billed row.
        assert first["queuedTurnId"] == second["queuedTurnId"]
        listed = await client.get("/api/agents/chat/queued-turns", params={"conversationId": cid})
        assert len(listed.json()["queuedTurns"]) == 1
        for changed in ({"text": "different"}, {"quotes": ["different quote"]},
                        {"manualSkills": ["skill-b"]}):
            conflict = await client.post("/api/agents/chat/queued-turns",
                                         json={**payload, **changed})
            assert conflict.status_code == 409
            assert conflict.json()["code"] == "QUEUED_TURN_IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_revision_orders_by_enqueue_sequence(queued_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        revisions = []
        for index in range(3):
            receipt = (await client.post("/api/agents/chat/queued-turns", json={
                "conversationId": cid, "parentMessageId": "seed-assistant",
                "clientRequestId": f"r{index}", "text": f"turn {index}",
            })).json()["receipt"]
            revisions.append(receipt["revision"])
        # The client orders server rows by revision, so it must be immutable
        # and strictly increasing per conversation.
        assert revisions == sorted(revisions) and len(set(revisions)) == 3


@pytest.mark.asyncio
async def test_completed_run_admits_next_queued_turn(queued_env, monkeypatch):
    """The whole feature depends on this: the client will not submit the row."""
    started: list[dict] = []

    async def fake_model(*args, **kwargs):
        started.append(kwargs)
        yield "answered"

    monkeypatch.setattr(generation_routes, "provider_config", lambda *_: ProviderConfig(
        "openai", "mock", "http://127.0.0.1:11434/v1/chat/completions", ""))
    monkeypatch.setattr(generation_routes, "stream_model_with_tools", fake_model)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        # Queue behind the run that is about to start.
        queued = (await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "follow-1", "text": "and then this",
        })).json()["receipt"]
        assert queued["status"] == "queued"

        first = await client.post("/api/agents/chat", json={
            "conversationId": cid, "parentMessageId": "seed-assistant", "text": "go",
            "endpoint": "agents", "model": "mock", "provider": "openai"})
        assert first.status_code == 202, first.text
        # Wait for both the original run and the admitted successor.
        for _ in poll_until_deadline(30):
            listed = await client.get("/api/agents/chat/queued-turns",
                                      params={"conversationId": cid, "clientRequestIds": "follow-1"})
            rows = listed.json()["queuedTurns"]
            if rows and rows[0]["status"] == "admitted":
                break
            await asyncio.sleep(0.05)
        assert rows[0]["status"] == "admitted", rows
        # The admitted receipt must name the exact predecessor boundary it
        # consumed; the client compares it with ===.
        assert rows[0]["effectivePredecessorCreatedAt"] is not None
        # A real generation must actually run for the queued turn. The receipt
        # turns 'admitted' as soon as the run is created, so wait for the model
        # call rather than assuming it already happened.
        for _ in poll_until_deadline(30):
            if len(started) >= 2:
                break
            await asyncio.sleep(0.05)
        assert len(started) == 2, started
        messages = (await client.get(f"/api/messages/{cid}")).json()
        assert any("and then this" in (m.get("text") or "") for m in messages)


@pytest.mark.asyncio
async def test_sign_out_stops_already_queued_turn(queued_env, monkeypatch):
    """Admission must not run a turn on authority that was revoked."""
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        response = await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "revoked", "text": "should not run",
        })
        assert response.status_code == 202, response.text
        # No live session remains for the owner.
        monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", lambda owner: None)
        admitted = await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete")
        assert admitted is False
        store = QueuedTurnStore(generation_routes._database())
        rows = store.list("local", cid, ["revoked"])["queuedTurns"]
        assert rows[0]["status"] == "dead"
        assert "no longer valid" in rows[0]["failure"]["message"]


@pytest.mark.asyncio
async def test_non_clean_predecessor_never_admits(queued_env):
    from local_shell_mcp.webui.queued_turn_admission import admit_next

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "keep", "text": "stay queued",
        })
        for status in ("error", "aborted", "interrupted"):
            assert await admit_next("local", cid, predecessor_created_at=1,
                                    predecessor_status=status) is False
        listed = await client.get("/api/agents/chat/queued-turns", params={"conversationId": cid})
        # An error or a Stop leaves every chip in place.
        assert listed.json()["queuedTurns"][0]["status"] == "queued"


@pytest.mark.asyncio
async def test_indeterminate_claim_is_retained_and_never_resent(queued_env, monkeypatch):
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "boom", "text": "unknown outcome",
        })
        monkeypatch.setattr(queued_turn_admission, "_live_session_scopes",
                            _all_scopes)
        monkeypatch.setattr(generation_routes, "_start_task", _raise_unexpected)
        admitted = await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete")
        assert admitted is False
        rows = QueuedTurnStore(generation_routes._database()).list("local", cid, ["boom"])["queuedTurns"]
        # Retained as claimed+indeterminate: the client stops polling it and
        # never resends, which is the only safe answer to an unknown outcome.
        assert rows[0]["status"] == "claimed"
        assert rows[0]["failure"]["code"] == "ADMISSION_INDETERMINATE"
        # Cancelling an indeterminate claim must be refused, not risk a duplicate.
        cancel = await client.delete(f"/api/agents/chat/queued-turns/{rows[0]['queuedTurnId']}")
        assert cancel.status_code == 409
        assert cancel.json()["code"] == "QUEUED_TURN_ADMISSION_INDETERMINATE"


async def _raise_unexpected(*args, **kwargs):
    raise RuntimeError("provider exploded")


def _all_scopes(owner: str):
    from local_shell_mcp.oauth import ALL_OAUTH_SCOPES

    return frozenset(ALL_OAUTH_SCOPES)


@pytest.mark.asyncio
async def test_queued_turn_survives_cancel_of_admitted_turn(queued_env):
    """An admitted turn can no longer be cancelled."""
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        receipt = (await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "ran", "text": "already running",
        })).json()["receipt"]
        QueuedTurnStore(generation_routes._database()).mark_admitted(
            receipt["queuedTurnId"], "run_x", effective_predecessor_created_at=5,
            root_predecessor=False)
        response = await client.delete(f"/api/agents/chat/queued-turns/{receipt['queuedTurnId']}")
        assert response.status_code == 409
        assert response.json()["code"] == "QUEUED_TURN_NOT_CANCELLABLE"


@pytest.mark.asyncio
async def test_root_predecessor_receipt_proves_no_boundary_consumed(queued_env):
    """The client filters rootPredecessor receipts out of boundary accounting."""
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        receipt = (await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "root", "text": "idle conversation",
        })).json()["receipt"]
        QueuedTurnStore(generation_routes._database()).mark_admitted(
            receipt["queuedTurnId"], "run_y", effective_predecessor_created_at=None,
            root_predecessor=True)
        rows = QueuedTurnStore(generation_routes._database()).list(
            "local", cid, ["root"])["queuedTurns"]
        assert rows[0]["status"] == "admitted"
        assert rows[0]["rootPredecessor"] is True
        assert "effectivePredecessorCreatedAt" not in rows[0]


@pytest.mark.asyncio
async def test_file_and_skill_payloads_are_sanitized(queued_env):
    """Queued attachments must replay exactly as a steer would."""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        with generation_routes._database().connect() as db:
            db.execute(
                "INSERT INTO attachments(id,owner,name,path,content_type,metadata,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("file-1", "local", "note.txt", "/tmp/note.txt", "text/plain", "{}", 1),
            )
            db.commit()
        response = await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "with-file", "text": "read it",
            "files": [{"file_id": "file-1", "filename": "note.txt", "bytes": 3,
                       "llmDeliveryPath": "text", "unknown": "dropped"}],
            "manualSkills": ["  skill-a  "],
            "quotes": ["  quoted  ", "   "],
        })
        assert response.status_code == 202, response.text
        receipt = response.json()["receipt"]
        # resolve_files rewrites the reference from the owner-scoped row, so
        # the receipt carries the stored attachment's own fields, not the
        # client's submitted ones.
        assert receipt["files"][0]["file_id"] == "file-1"
        assert receipt["files"][0]["filename"] == "note.txt"
        assert receipt["files"][0]["filepath"] == "/api/files/download/file-1"
        assert "unknown" not in receipt["files"][0]
        assert receipt["manualSkills"] == ["skill-a"]
        # Blank quotes are dropped and the rest trimmed.
        assert receipt["quotes"] == ["quoted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload,code", [
    ({"files": "not-a-list"}, "INVALID_FILES"),
    ({"files": [{"filename": "no-id"}]}, "INVALID_FILES"),
    ({"files": [{"file_id": f"f{i}"} for i in range(11)]}, "TOO_MANY_FILES"),
    ({"quotes": "not-a-list"}, "INVALID_QUOTES"),
    ({"manualSkills": "not-a-list"}, "INVALID_MANUAL_SKILLS"),
    ({"manualSkills": [""]}, "INVALID_MANUAL_SKILLS"),
    ({"codeApprovalMode": "bogus"}, "INVALID_CODE_APPROVAL_MODE"),
])
async def test_malformed_payloads_are_rejected(queued_env, payload, code):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        response = await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": f"bad-{code}-{len(payload)}", "text": "x", **payload,
        })
        assert response.status_code == 400, response.text
        assert response.json()["code"] == code


@pytest.mark.asyncio
async def test_queue_limit_is_enforced(queued_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        from local_shell_mcp.webui.queued_turns import QUEUE_LIMIT

        for index in range(QUEUE_LIMIT):
            response = await client.post("/api/agents/chat/queued-turns", json={
                "conversationId": cid, "parentMessageId": "seed-assistant",
                "clientRequestId": f"fill-{index}", "text": f"turn {index}",
            })
            assert response.status_code == 202, response.text
        overflow = await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "overflow", "text": "one too many",
        })
        assert overflow.status_code == 429
        assert overflow.json()["code"] == "QUEUED_TURN_QUEUE_FULL"


@pytest.mark.asyncio
async def test_unknown_conversation_and_too_many_ids(queued_env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        missing = await client.get("/api/agents/chat/queued-turns",
                                   params={"conversationId": "does-not-exist"})
        assert missing.status_code == 404
        assert missing.json()["code"] == "CONVERSATION_NOT_FOUND"
        blank = await client.get("/api/agents/chat/queued-turns", params={"conversationId": " "})
        assert blank.status_code == 400
        assert blank.json()["code"] == "INVALID_CONVERSATION"
        too_many = await client.get(
            "/api/agents/chat/queued-turns",
            params={"conversationId": cid, "clientRequestIds": [f"id{i}" for i in range(101)]},
        )
        assert too_many.status_code == 400
        assert too_many.json()["code"] == "TOO_MANY_CLIENT_REQUEST_IDS"


@pytest.mark.asyncio
async def test_settled_rows_are_pruned_after_retention(queued_env):
    from local_shell_mcp.webui import queued_turns as qt

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        store = qt.QueuedTurnStore(generation_routes._database())
        for index in range(2):
            await client.post("/api/agents/chat/queued-turns", json={
                "conversationId": cid, "parentMessageId": "seed-assistant",
                "clientRequestId": f"old-{index}", "text": f"turn {index}",
            })
        with generation_routes._database().connect() as db:
            db.execute("UPDATE agent_queued_turns SET status='cancelled',updated_at=? "
                       "WHERE conversation_id=?",
                       (qt._now_ms() - qt.SETTLED_RETENTION_MS - 1000, cid))
            db.commit()
        assert store.prune_settled() == 2
        listed = await client.get("/api/agents/chat/queued-turns", params={"conversationId": cid})
        assert listed.json()["queuedTurns"] == []


@pytest.mark.asyncio
async def test_live_session_scopes_reflect_owner_sessions(queued_env, monkeypatch):
    """The real session lookup must distinguish signed-in from signed-out."""
    from local_shell_mcp.webui import queued_turn_admission

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        await _seed(client)
        monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "oauth")
        get_settings.cache_clear()
        try:
            assert queued_turn_admission._live_session_scopes("local") is None
            from local_shell_mcp.webui.auth import WebAuthStore

            store = WebAuthStore(get_settings().state_dir)
            now = int(__import__("time").time())
            with store.database.connect() as db:
                db.execute(
                    "INSERT INTO web_sessions(hash,owner,scopes,grant_until,expires_at,created_at,renewable) "
                    "VALUES(?,?,?,?,?,?,?)",
                    ("h1", "local", "shell:read shell:write", now + 600, now + 600, now, 1),
                )
                db.commit()
            assert queued_turn_admission._live_session_scopes("local") == frozenset(
                {"shell:read", "shell:write"})
        finally:
            monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
            get_settings.cache_clear()


@pytest.mark.asyncio
async def test_admission_rejects_narrowed_and_missing_conversation(queued_env, monkeypatch):
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "narrow", "text": "narrowed authority",
        })
        # A live session that no longer covers the captured scopes.
        monkeypatch.setattr(queued_turn_admission, "_live_session_scopes",
                            lambda owner: frozenset({"shell:read"}))
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete") is False
        rows = QueuedTurnStore(generation_routes._database()).list("local", cid, ["narrow"])["queuedTurns"]
        assert rows[0]["status"] == "dead"
        assert "no longer covers" in rows[0]["failure"]["message"]

        # A conversation that disappeared after enqueue.
        monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", _all_scopes)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "gone", "text": "conversation vanished",
        })
        with generation_routes._database().connect() as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DELETE FROM conversations WHERE id=?", (cid,))
            db.commit()
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete") is False


@pytest.mark.asyncio
async def test_admission_rejects_content_policy(queued_env, monkeypatch):
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "policy", "text": "blocked words",
        })
        monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", _all_scopes)
        # Admission imports the validator inside the function, so patch the
        # module the import resolves to rather than the admission namespace.
        import local_shell_mcp.webui.content_filters as filters
        from local_shell_mcp.webui.content_filters import ContentFilterBlocked

        def deny(*args, **kwargs):
            raise ContentFilterBlocked("message", "text")

        monkeypatch.setattr(filters, "validate_message_submission", deny)
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete") is False
        rows = QueuedTurnStore(generation_routes._database()).list("local", cid, ["policy"])["queuedTurns"]
        assert rows[0]["status"] == "dead"
        assert "content policy" in rows[0]["failure"]["message"]


@pytest.mark.asyncio
async def test_admission_rejects_missing_agent(queued_env, monkeypatch):
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "agent", "text": "bound to a deleted agent",
        })
        with generation_routes._database().connect() as db:
            db.execute("UPDATE conversations SET agent_id='agent-missing' WHERE id=?", (cid,))
            db.commit()
        monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", _all_scopes)
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete") is False
        rows = QueuedTurnStore(generation_routes._database()).list("local", cid, ["agent"])["queuedTurns"]
        assert rows[0]["status"] == "dead"
        assert "no longer exists" in rows[0]["failure"]["message"]


@pytest.mark.asyncio
async def test_admission_replays_quote_file_and_skill_payload(queued_env, monkeypatch):
    """A queued turn must reach the model with its quotes, files and skills."""
    from local_shell_mcp.webui import queued_turn_admission

    captured: list[dict] = []

    async def fake_model(*args, **kwargs):
        captured.append(args[1])
        yield "replayed"

    monkeypatch.setattr(generation_routes, "provider_config", lambda *_: ProviderConfig(
        "openai", "mock", "http://127.0.0.1:11434/v1/chat/completions", ""))
    monkeypatch.setattr(generation_routes, "stream_model_with_tools", fake_model)
    monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", _all_scopes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        with generation_routes._database().connect() as db:
            db.execute(
                "INSERT INTO attachments(id,owner,name,path,content_type,metadata,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("file-2", "local", "note.txt", "/tmp/note.txt", "text/plain", "{}", 1),
            )
            db.execute(
                "INSERT INTO webui_skills(id,owner,name,record,version,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                ("skill-a", "local", "queued-skill", json.dumps({
                    "description": "A queued skill", "body": "Follow this queued instruction.",
                    "frontmatter": {"user-invocable": True}}), 1, 1, 1),
            )
            db.commit()
        enqueue = await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "rich", "text": "use these",
            "files": [{"file_id": "file-2"}], "quotes": ["quoted line"],
            "manualSkills": ["skill-a"],
        })
        assert enqueue.status_code == 202, enqueue.text
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=7, predecessor_status="complete") is True
        for _ in poll_until_deadline(30):
            if captured:
                break
            await asyncio.sleep(0.05)
        assert captured, "the admitted run never reached the model"
        history = json.dumps(captured[0], ensure_ascii=False)
        assert "file-2" in history
        # The manually selected Skill body is rendered into this single turn.
        assert "Follow this queued instruction." in history
        assert "> quoted line\n\nuse these" in captured[0][-1]["content"]
        assert captured[0][-1]["content"].count("quoted line") == 1
        from local_shell_mcp.webui.generations import GenerationStore
        from local_shell_mcp.webui.queued_turns import QueuedTurnStore

        run = GenerationStore(generation_routes._database()).latest("local", cid)
        created = GenerationStore(generation_routes._database()).events(
            "local", run.run_id)[0][1]["message"]
        assert created["text"] == "use these"
        assert created["quotes"] == ["quoted line"]

        assert QueuedTurnStore(generation_routes._database()).list(
            "local", cid, ["rich"])["queuedTurns"][0]["status"] == "admitted"


@pytest.mark.asyncio
async def test_admission_reuses_an_existing_generation_for_the_same_id(queued_env, monkeypatch):
    """A retried admission must adopt the run its idempotency key already owns."""
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", _all_scopes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        receipt = (await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "reused", "text": "already admitted once",
        })).json()["receipt"]
        store = QueuedTurnStore(generation_routes._database())
        # A run already owns this clientRequestId, so begin() returns it as
        # not-fresh instead of creating a second billed generation.
        with generation_routes._database().connect() as db:
            db.execute(
                "INSERT INTO runs(id,conversation_id,status,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("run_existing", cid, "complete",
                 json.dumps({"userMessageId": "seed-user", "responseMessageId": "r1",
                             "generationCreatedAt": 42, "clientRequestId": "reused",
                             "generationProtocolVersion": 2, "model": "mock",
                             "provider": "openai", "sampling": {}}), 1, 1),
            )
            db.execute("INSERT INTO generation_requests(owner,client_request_id,run_id) "
                       "VALUES(?,?,?)", ("local", "reused", "run_existing"))
            db.commit()
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=42, predecessor_status="complete") is False
        rows = store.list("local", cid, ["reused"])["queuedTurns"]
        # It adopts the existing run rather than starting a duplicate.
        assert rows[0]["status"] == "admitted"
        with generation_routes._database().connect() as db:
            run_id = db.execute("SELECT admitted_run_id FROM agent_queued_turns WHERE id=?",
                                (receipt["queuedTurnId"],)).fetchone()[0]
        assert run_id == "run_existing"


@pytest.mark.asyncio
async def test_started_false_marks_the_row_indeterminate(queued_env, monkeypatch):
    """A created-but-unstarted run must not be released or re-admitted."""
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", _all_scopes)

    async def not_started(*args, **kwargs):
        return False

    monkeypatch.setattr(generation_routes, "_start_task", not_started)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": "unstarted", "text": "created but never ran",
        })
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete") is False
        rows = QueuedTurnStore(generation_routes._database()).list(
            "local", cid, ["unstarted"])["queuedTurns"]
        assert rows[0]["status"] == "claimed"
        assert rows[0]["failure"]["code"] == "ADMISSION_INDETERMINATE"
        assert "could not be started" in rows[0]["failure"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,expect_echo", [
    ("A model channel is not configured", True),
    ("Rejected: https://gateway.example.invalid/v1 and sk-secretvalue123", False),
    ("Cannot read /root/private/config", False),
    ("api_key was rejected", False),
])
async def test_rejection_reason_never_leaks_urls_paths_or_credentials(
        queued_env, monkeypatch, reason, expect_echo):
    from local_shell_mcp.webui import queued_turn_admission
    from local_shell_mcp.webui.queued_turns import QueuedTurnStore

    monkeypatch.setattr(queued_turn_admission, "_live_session_scopes", _all_scopes)

    async def reject(*args, **kwargs):
        raise ValueError(reason)

    monkeypatch.setattr(generation_routes, "_start_task", reject)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        await client.post("/api/agents/chat/queued-turns", json={
            "conversationId": cid, "parentMessageId": "seed-assistant",
            "clientRequestId": f"reason-{expect_echo}-{len(reason)}", "text": "x",
        })
        assert await queued_turn_admission.admit_next(
            "local", cid, predecessor_created_at=1, predecessor_status="complete") is False
        rows = QueuedTurnStore(generation_routes._database()).list(
            "local", cid, [f"reason-{expect_echo}-{len(reason)}"])["queuedTurns"]
        message = rows[0]["failure"]["message"]
        assert rows[0]["status"] == "dead"
        if expect_echo:
            assert reason in message
        else:
            # A URL, path or credential marker must never reach the owner.
            assert reason not in message
            assert "ValueError" in message


@pytest.mark.asyncio
async def test_malformed_stored_scopes_are_treated_as_no_authority(queued_env):
    """A corrupted scope column must never widen a queued turn's authority."""
    from local_shell_mcp.webui import queued_turn_admission

    class Row(dict):
        def __getitem__(self, key):
            return self.get(key)

    for stored in ("not-json", '{"a": 1}', "null", "[1, 2]"):
        assert queued_turn_admission._stored_scopes(Row(granted_scopes=stored)) == frozenset()
    assert queued_turn_admission._stored_scopes(
        Row(granted_scopes='["shell:read", 5, "shell:write"]')) == frozenset(
        {"shell:read", "shell:write"})


@pytest.mark.asyncio
async def test_admission_without_any_pending_row_is_a_no_op(queued_env):
    from local_shell_mcp.webui.queued_turn_admission import admit_next

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app()), base_url="http://test") as client:
        cid = await _seed(client)
        assert await admit_next("local", cid, predecessor_created_at=1,
                                predecessor_status="complete") is False
