"""Original LibreChat conversation and message lifecycle endpoints."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette

from local_shell_mcp.webui import conversation_routes, routes


@pytest.mark.asyncio
async def test_archive_pin_update_duplicate_and_message_listing(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(auth_mode="none", state_dir=tmp_path))
    app = Starlette(routes=[*conversation_routes.conversation_routes(), *routes.webui_routes()])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        convo = (await client.post("/api/convos", json={"title": "Project chat"})).json()
        cid = convo["conversationId"]
        user = (await client.post(f"/api/messages/{cid}", json={"role": "user", "text": "Hello"})).json()
        (await client.post(f"/api/messages/{cid}", json={
            "role": "assistant", "text": "Hello there", "parentMessageId": user["messageId"],
        })).json()
        messages = await client.get(f"/api/messages/{cid}")
        assert isinstance(messages.json(), list)
        assert len(messages.json()) == 2
        assert messages.json()[1]["parentMessageId"] == user["messageId"]

        updated = await client.post("/api/convos/update", json={"arg": {"conversationId": cid, "title": "Renamed"}})
        assert updated.status_code == 200
        assert updated.json()["title"] == "Renamed"
        # Selection updates are persisted before the next message is sent.
        selection = {"conversationId": cid, "endpoint": "openAI", "model": "selected-model", "spec": None}
        switched = await client.post("/api/convos/update", json={"arg": selection})
        assert switched.status_code == 200
        assert switched.json()["model"] == "selected-model"
        loaded = (await client.get(f"/api/convos/{cid}")).json()
        assert loaded["endpoint"] == "openAI"
        assert loaded["model"] == "selected-model"
        assert next(item for item in (await client.get("/api/convos")).json()["conversations"]
                    if item["conversationId"] == cid)["model"] == "selected-model"
        pinned = await client.post("/api/convos/pin", json={"arg": {"conversationId": cid, "pinned": True}})
        assert pinned.json()["pinned"] is True
        archived = await client.post("/api/convos/archive", json={"arg": {"conversationId": cid, "isArchived": True}})
        assert archived.json()["isArchived"] is True
        assert (await client.get("/api/convos", params={"isArchived": True})).json()["conversations"]
        duplicated = await client.post("/api/convos/duplicate", json={"conversationId": cid})
        assert duplicated.status_code == 201, duplicated.text
        duplicate_id = duplicated.json()["conversationId"]
        assert duplicate_id != cid
        duplicate_messages = (await client.get(f"/api/messages/{duplicate_id}")).json()
        assert len(duplicate_messages) == 2
        assert duplicate_messages[0]["messageId"] != user["messageId"]
        assert duplicate_messages[1]["parentMessageId"] == duplicate_messages[0]["messageId"]
        fork = await client.post("/api/convos/fork", json={
            "conversationId": cid, "targetMessageId": user["messageId"],
        })
        assert fork.status_code == 201
        assert len((await client.get(f"/api/messages/{fork.json()['conversationId']}")).json()) == 1
        assert (await client.get(f"/api/convos/gen_title/{cid}")).json()["title"] == "Renamed"
        assert (await client.post("/api/convos/archive/all", json={})).json()["success"] is True
        cleared = await client.delete("/api/convos/all")
        assert cleared.json()["deletedCount"] == 3
        assert (await client.get("/api/convos")).json()["conversations"] == []


@pytest.mark.asyncio
async def test_compact_history_stubs_an_oversized_recent_body(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(auth_mode="none", state_dir=tmp_path))
    app = Starlette(routes=[*conversation_routes.conversation_routes(), *routes.webui_routes()])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        cid = (await client.post("/api/convos", json={"title": "Large"})).json()["conversationId"]
        message = (await client.post(
            f"/api/messages/{cid}",
            json={"role": "assistant", "text": "x" * (256 * 1024 + 1)},
        )).json()

        compact = (await client.get(f"/api/messages/{cid}?compact=1")).json()

        assert compact[0]["messageId"] == message["messageId"]
        assert compact[0]["historyStub"] is True
        assert "content" not in compact[0]
        assert len(compact[0]["text"]) == 512
        assert compact[0]["historyOversized"] is True
        body = await client.post(f"/api/messages/{cid}/history-bodies", json={"messageIds": [message["messageId"]]})
        assert body.json()[0]["text"] == "x" * (256 * 1024 + 1)
        tool = {"type": "tool_call", "tool_call": {"output": "中" * 100_000}}
        await client.post(f"/api/messages/{cid}", json={"role": "assistant", "text": "ok", "content": [tool]})
        response = await client.get(f"/api/messages/{cid}?compact=1")
        assert len(response.content) < 4096
        assert all(m["historyOversized"] for m in response.json())


@pytest.mark.asyncio
async def test_conversation_mutations_cannot_read_another_users_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(auth_mode="oauth", state_dir=tmp_path))
    app = Starlette(routes=[*conversation_routes.conversation_routes(), *routes.webui_routes()])

    async def as_owner(scope, receive, send):
        if scope.get("type") == "http":
            name = next((v.decode() for k, v in scope.get("headers", []) if k == b"x-test-owner"), None)
            if name:
                scope.setdefault("state", {})["principal"] = SimpleNamespace(subject=name)
        await app(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=as_owner), base_url="http://localhost") as client:
        alice = {"x-test-owner": "alice"}
        bob = {"x-test-owner": "bob"}
        cid = (await client.post("/api/convos", json={"title": "Private"}, headers=alice)).json()["conversationId"]
        user = (await client.post(f"/api/messages/{cid}", json={"role": "user", "text": "Private content"}, headers=alice)).json()
        assert (await client.post("/api/convos/duplicate", json={"conversationId": cid}, headers=bob)).status_code == 404
        assert (await client.post("/api/convos/fork", json={"conversationId": cid,
              "targetMessageId": user["messageId"]}, headers=bob)).status_code == 404
        assert (await client.post("/api/convos/pin", json={"arg": {"conversationId": cid}}, headers=bob)).status_code == 404
        assert (await client.get(f"/api/messages/{cid}", headers=bob)).status_code == 404
        assert (await client.delete("/api/convos/all", headers=bob)).json()["deletedCount"] == 0
        assert (await client.get(f"/api/convos/{cid}", headers=alice)).status_code == 200


@pytest.mark.asyncio
async def test_conversation_mutation_rejects_missing_fields_and_unknown_fork(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(auth_mode="none", state_dir=tmp_path))
    app = Starlette(routes=[*conversation_routes.conversation_routes(), *routes.webui_routes()])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/convos/update", json={"arg": []})).status_code == 400
        assert (await client.post("/api/convos/update", json={})).status_code == 400
        assert (await client.post("/api/convos/archive", json={})).status_code == 400
        assert (await client.post("/api/convos/pin", json={})).status_code == 400
        assert (await client.get("/api/convos/gen_title/unknown")).status_code == 404
        assert (await client.post("/api/convos/fork", json={"conversationId": "missing"})).status_code == 400
        assert (await client.post("/api/convos/duplicate", json={"conversationId": "missing"})).status_code == 404
        cid = (await client.post("/api/convos", json={"title": "Original"})).json()["conversationId"]
        assert (await client.post("/api/convos/fork", json={"conversationId": cid, "targetMessageId": "missing"})).status_code == 404
        created = (await client.post(f"/api/messages/{cid}", json={"role": "user", "text": "Hello"})).json()
        child = (await client.post(f"/api/messages/{cid}", json={
            "role": "assistant", "text": "Hi", "parentMessageId": created["messageId"]
        })).json()
        fork = await client.post("/api/convos/fork", json={"conversationId": cid, "messageId": child["messageId"]})
        assert fork.status_code == 201
        assert len(fork.json()["messages"]) == 2


@pytest.mark.asyncio
async def test_duplicate_and_fork_keep_the_root_parent_sentinel(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(auth_mode="none", state_dir=tmp_path))
    app = Starlette(routes=[*conversation_routes.conversation_routes(), *routes.webui_routes()])
    root = "00000000-0000-0000-0000-000000000000"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cid = (await client.post("/api/convos", json={"title": "Root parent"})).json()["conversationId"]
        user = (await client.post(f"/api/messages/{cid}", json={
            "role": "user", "text": "Hello", "parentMessageId": root,
        })).json()
        child = (await client.post(f"/api/messages/{cid}", json={
            "role": "assistant", "text": "Hi", "parentMessageId": user["messageId"],
        })).json()
        duplicated = await client.post("/api/convos/duplicate", json={"conversationId": cid})
        assert duplicated.status_code == 201
        duplicate_messages = (await client.get(
            f"/api/messages/{duplicated.json()['conversationId']}"
        )).json()
        assert duplicate_messages[0]["parentMessageId"] == root
        assert duplicate_messages[1]["parentMessageId"] == duplicate_messages[0]["messageId"]
        fork = await client.post("/api/convos/fork", json={
            "conversationId": cid, "targetMessageId": child["messageId"],
        })
        assert fork.status_code == 201
        fork_messages = (await client.get(f"/api/messages/{fork.json()['conversationId']}")).json()
        assert fork_messages[0]["parentMessageId"] == root
        assert fork_messages[1]["parentMessageId"] == fork_messages[0]["messageId"]


@pytest.mark.asyncio
async def test_compact_history_hydrates_original_bodies_and_checks_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(auth_mode="oauth", state_dir=tmp_path))
    app = Starlette(routes=[*conversation_routes.conversation_routes(), *routes.webui_routes()])

    async def as_owner(scope, receive, send):
        if scope.get("type") == "http":
            name = next((v.decode() for k, v in scope.get("headers", []) if k == b"x-test-owner"), None)
            if name:
                scope.setdefault("state", {})["principal"] = SimpleNamespace(subject=name)
        await app(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=as_owner), base_url="http://localhost") as client:
        alice = {"x-test-owner": "alice"}
        bob = {"x-test-owner": "bob"}
        cid = (await client.post("/api/convos", json={"title": "Long"}, headers=alice)).json()["conversationId"]
        repo = routes._repo()
        parent = None
        for i in range(42):
            role = "user" if i % 2 == 0 else "assistant"
            payload = {
                "role": role, "isCreatedByUser": role == "user",
                "text": "😀" * 700, "parentMessageId": parent,
                "content": [{"type": "text", "text": "😀abc"},
                            {"type": "tool_call", "tool_call": {"name": "tool", "args": {"a": 1}, "output": "large result"}},
                            {"type": "think", "think": "ignored"}],
                "metadata": {"usage": {"input": 100 + i, "output": 10}},
            }
            if i == 1:
                payload["attachments"] = [
                    {"type": "ui_resources", "ui_resources": [
                        {"resourceId": "older-ui", "uri": "ui://old", "text": "<b>old</b>"}]},
                    {"type": "file", "file_id": "unverified-file"},
                ]
            parent = repo.add_message("alice", cid, payload)["messageId"]
        # Keep an older branch and its identity, rather than falsely rooting the
        # latest page at the first loaded message.
        full = (await client.get(f"/api/messages/{cid}", headers=alice)).json()
        branch = repo.add_message("alice", cid, {
            "role": "assistant", "isCreatedByUser": False,
            "text": "other branch", "parentMessageId": full[0]["messageId"],
        })
        full = (await client.get(f"/api/messages/{cid}", headers=alice)).json()
        compact = (await client.get(f"/api/messages/{cid}?compact=1", headers=alice)).json()
        assert [row["messageId"] for row in compact] == [row["messageId"] for row in full]
        assert [row["parentMessageId"] for row in compact] == [row["parentMessageId"] for row in full]
        assert compact[-30:] == full[-30:]
        assert compact[-1]["messageId"] == branch["messageId"]
        assert all(row.get("historyStub") and "content" not in row for row in compact[:-30])
        assert compact[1]["attachments"] == full[1]["attachments"] == [
            {"type": "ui_resources", "ui_resources": [
                {"resourceId": "older-ui", "uri": "ui://old", "text": "<b>old</b>"}]}]
        assert compact[0]["metadata"] == full[0]["metadata"]
        assert compact[0]["historyMetrics"] == {"chars": 28, "toolChars": 23, "resultChars": 12}
        assert len(compact[0]["text"]) == 512
        ids = [compact[0]["messageId"], compact[1]["messageId"]]
        response = await client.post(f"/api/messages/{cid}/history-bodies", json={"messageIds": ids}, headers=alice)
        assert response.status_code == 200
        assert response.json() == full[:2]
        assert (await client.get(f"/api/messages/{cid}?compact=1", headers=bob)).status_code == 404
        assert (await client.post(f"/api/messages/{cid}/history-bodies", json={"messageIds": ids}, headers=bob)).status_code == 404
        assert (await client.post(f"/api/messages/{cid}/history-bodies", json={"messageIds": []}, headers=alice)).status_code == 400


@pytest.mark.asyncio
async def test_compact_history_limits_bytes_even_with_few_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "get_settings", lambda: SimpleNamespace(auth_mode="none", state_dir=tmp_path))
    app = Starlette(routes=[*conversation_routes.conversation_routes(), *routes.webui_routes()])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        cid = (await client.post("/api/convos", json={"title": "Tool-heavy"})).json()["conversationId"]
        parent = None
        for i in range(6):
            role = "user" if i % 2 == 0 else "assistant"
            payload = {"role": role, "text": role, "parentMessageId": parent}
            if role == "assistant":
                payload["content"] = [{"type": "tool_call", "tool_call": {
                    "name": "test", "args": "{}", "output": "x" * 200_000,
                }}]
            parent = (await client.post(f"/api/messages/{cid}", json=payload)).json()["messageId"]
        full = (await client.get(f"/api/messages/{cid}")).json()
        response = await client.get(f"/api/messages/{cid}?compact=1")
        compact = response.json()
        assert len(compact) == len(full) == 6
        assert [m["messageId"] for m in compact] == [m["messageId"] for m in full]
        assert [m["parentMessageId"] for m in compact] == [m["parentMessageId"] for m in full]
        assert compact[-2:] == full[-2:]
        assert all(m.get("historyStub") for m in compact[:4])
        assert compact[1]["historyMetrics"]["resultChars"] == 200_000
        assert len(response.content) < 250_000
        hydrated = await client.post(f"/api/messages/{cid}/history-bodies", json={
            "messageIds": [compact[1]["messageId"]],
        })
        assert hydrated.json() == [full[1]]
