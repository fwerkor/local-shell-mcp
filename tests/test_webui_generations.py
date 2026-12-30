"""SQLite generation lease, event replay and authenticated native React SSE."""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui import generation_routes, routes
from local_shell_mcp.webui.generations import GenerationConflict, GenerationStore
from local_shell_mcp.webui.providers import ProviderConfig


@pytest.fixture(autouse=True)
def native_settings_environment(tmp_path, monkeypatch):
    # Native modules retain their imported accessor; configure its environment
    # as well as the endpoint accessor mocks, on non-root CI runners too.
    from local_shell_mcp.settings import get_settings

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def database(tmp_path):
    return SQLiteDatabase(tmp_path / ".local-shell-mcp")


def test_history_canonical_run_lookups_use_response_message_index(database, monkeypatch):
    store = GenerationStore(database)
    first, _ = store.begin("alice", {"text": "Start"})
    assert store.finish("alice", first.run_id, status="complete", text="First answer")
    next_run, _ = store.begin("alice", {
        "text": "Compact", "conversationId": first.conversation_id,
        "parentMessageId": first.response_message_id,
    })
    store.stage_summary("alice", next_run.run_id, "Earlier context", 8, boundary=1)
    assert store.finish("alice", next_run.run_id, status="complete", text="After compaction")
    with database.connect() as connection:
        # A malformed legacy row outside the partial index must not make an
        # unrelated valid message's canonical run lookup fail.
        connection.execute(
            "INSERT INTO runs(id,conversation_id,status,state) VALUES('legacy-malformed',?,'complete','{broken')",
            (first.conversation_id,),
        )
    statements = []
    original_connect = database.connect

    @contextlib.contextmanager
    def traced_connect():
        with original_connect() as connection:
            connection.set_trace_callback(statements.append)
            yield connection

    monkeypatch.setattr(database, "connect", traced_connect)
    assert store.history("alice", first.conversation_id, message_id=first.response_message_id) == [
        {"role": "user", "content": "Start"},
        {"role": "assistant", "content": "First answer"},
    ]
    compacted = store.history("alice", first.conversation_id, message_id=next_run.response_message_id)
    assert compacted[0]["role"] == "system"
    assert "Earlier context" in compacted[0]["content"]
    lookups = [statement for statement in statements
               if statement.startswith("SELECT state FROM runs")
               and "responseMessageId" in statement]
    assert len(lookups) == 2
    for statement in lookups:
        assert "INDEXED BY idx_runs_response_message" in statement
        assert "json_valid(state)" in statement
        with database.connect() as connection:
            plan = [row["detail"] for row in connection.execute(
                "EXPLAIN QUERY PLAN " + statement,
            )]
        assert any(
            "SEARCH runs USING INDEX idx_runs_response_message (<expr>=?)" in detail
            for detail in plan
        ), plan


def test_generation_transaction_and_event_replay(database):
    store = GenerationStore(database)
    job, fresh = store.begin("alice", {
        "conversationId": "new", "clientRequestId": "turn-1", "text": "你好",
        "endpoint": "agents", "model": "test-model", "messageId": "user-1",
    })
    assert fresh is True
    assert job.status == "running"
    assert job.generation_created_at > 0
    same, fresh = store.begin("alice", {
        "conversationId": "new", "clientRequestId": "turn-1", "text": "你好"
    })
    assert not fresh
    assert same.run_id == job.run_id
    assert len(store.history("alice", job.conversation_id)) == 1
    with pytest.raises(GenerationConflict):
        store.begin("alice", {"conversationId": job.conversation_id, "text": "duplicate"})
    store.append("alice", job.run_id, {"event": "on_run_step", "data": {"id": "step-1"}})
    store.append("alice", job.run_id, {"event": "on_message_delta", "data": {"delta": {"text": "世界"}}})
    rows = store.events("alice", job.run_id)
    assert [data.get("event", "created") for _, data in rows] == ["created", "on_run_step", "on_message_delta"]
    assert len(store.events("alice", job.run_id, rows[1][0])) == 1
    assert store.finish("alice", job.run_id, status="complete", text="世界")
    assert not store.finish("alice", job.run_id, status="complete", text="duplicate")
    assert store.latest("alice", job.conversation_id).status == "complete"
    assert store.latest("bob", job.conversation_id) is None
    assert store.get("bob", job.run_id) is None
    assert store.history("alice", job.conversation_id)[-1]["content"] == "世界"
    assert store.events("alice", job.run_id)[-1][1]["final"] is True
    assert store.recover_orphans() == 0


@pytest.mark.asyncio
async def test_normal_send_delivers_quotes_to_model_and_preserves_display_metadata(
        database, monkeypatch):
    from local_shell_mcp.webui.storage import WorkspaceRepository

    captured = []

    async def fake_stream(profile, messages, **kwargs):
        captured.append(messages)
        yield "Done"

    async def fake_title(profile, messages, **kwargs):
        yield "Quoted context"

    monkeypatch.setattr(generation_routes, "_database", lambda: database)
    monkeypatch.setattr(generation_routes, "_owner", lambda request: "alice")
    monkeypatch.setattr(generation_routes, "stream_model_with_tools", fake_stream)
    monkeypatch.setattr(generation_routes, "stream_model", fake_title)
    monkeypatch.setattr(generation_routes, "provider_config",
                        lambda kind, model: ProviderConfig(
                            "openai", model or "test", "https://test.invalid", "test-secret"))
    app = Starlette(routes=generation_routes.generation_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        quotes = ["first line\nsecond line", "another excerpt"]
        response = await client.post("/api/agents/chat", json={
            "text": "Answer using these excerpts", "quotes": quotes,
            "clientRequestId": "quoted-turn",
        })
        assert response.status_code == 202, response.text
        cid = response.json()["conversationId"]
        store = GenerationStore(database)
        for _ in range(100):
            run = store.latest("alice", cid)
            if captured and run.status != "running":
                break
            await asyncio.sleep(0.02)
        expected = "> first line\n> second line\n\n> another excerpt\n\nAnswer using these excerpts"
        assert captured[0][-1] == {"role": "user", "content": expected}
        created = store.events("alice", run.run_id)[0][1]["message"]
        # Display text stays typed text; the provider-facing history carries
        # the references without persisting a second copy in the bubble.
        assert created["text"] == "Answer using these excerpts"
        assert created["quotes"] == quotes
        assert store.history("alice", cid, message_id=run.user_message_id)[-1]["content"] == expected
        stored = WorkspaceRepository(database).messages("alice", cid)["messages"][0]
        assert stored["quotes"] == quotes

        replay = await client.post("/api/agents/chat", json={
            "conversationId": cid, "text": "Answer using these excerpts",
            "messageId": "optimistic-replay", "overrideParentMessageId": run.user_message_id,
            "isRegenerate": True, "clientRequestId": "quoted-replay",
        })
        assert replay.status_code == 202, replay.text
        for _ in range(100):
            replayed = store.latest("alice", cid)
            if len(captured) > 1 and replayed.run_id != run.run_id and replayed.status != "running":
                break
            await asyncio.sleep(0.02)
        assert captured[1][-1] == {"role": "user", "content": expected}
        assert captured[1][-1]["content"].count("first line") == 1
    await generation_routes.shutdown_generations()


def test_quotes_prefix_structured_user_content_without_mutating_display_parts(database):
    store = GenerationStore(database)
    content = [{"type": "text", "text": "Structured prompt"}]
    run, _ = store.begin("alice", {
        "text": "Display prompt", "content": content, "quotes": ["Selected excerpt"],
    })
    # Existing history projection folds text-only parts to a scalar. Keep that
    # wire contract and ensure neither it nor the caller's content is mutated.
    assert store.history("alice", run.conversation_id, message_id=run.user_message_id)[-1] == {
        "role": "user", "content": "> Selected excerpt\n\nStructured prompt",
    }
    assert content == [{"type": "text", "text": "Structured prompt"}]

    # Mixed text/media stays a content-part list, with the excerpts in one
    # additional text part rather than a second copy in the typed text part.
    rich = [{"type": "text", "text": "Inspect this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,c3R1Yg=="}}]
    rich_run, _ = store.begin("alice", {
        "text": "Inspect this", "content": rich, "quotes": ["Image context"],
    })
    assert store.history("alice", rich_run.conversation_id,
                         message_id=rich_run.user_message_id)[-1]["content"] == [
        {"type": "text", "text": "> Image context\n\n"}, *rich,
    ]


def test_followup_updates_conversation_model_without_recreating_chat(database):
    from local_shell_mcp.webui.storage import WorkspaceRepository

    repo = WorkspaceRepository(database)
    original = repo.create_conversation("alice", {
        "endpoint": "openAI", "model": "previous-model", "title": "Existing chat",
    })
    cid = original["conversationId"]
    job, fresh = GenerationStore(database).begin("alice", {
        "conversationId": cid, "endpoint": "custom", "model": "new-model", "text": "Next turn",
    })
    assert fresh and job.conversation_id == cid
    restored = repo.conversation("alice", cid)
    assert restored["model"] == "new-model"
    assert restored["endpoint"] == "custom"
    assert restored["title"] == "Existing chat"


def test_generation_rejects_bad_prompt_and_keeps_clean_database(database):
    store = GenerationStore(database)
    with pytest.raises(ValueError):
        store.begin("alice", {"text": ""})
    with pytest.raises(ValueError):
        store.begin("alice", {"text": "abc", "clientRequestId": "z" * 300})
    with database.connect() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def test_client_cannot_preoccupy_trusted_child_or_wakeup_idempotency_namespace(database):
    store = GenerationStore(database)
    for key in ("subagent:subtask_opaque", "subagent-wakeup:subtask_opaque"):
        with pytest.raises(ValueError, match="Internal"):
            store.begin("alice", {"text": "Spoof an internal turn", "clientRequestId": key})
    with database.connect() as db:
        assert db.execute("SELECT count(*) FROM generation_requests").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def test_crashed_generation_is_marked_interrupted_and_replayable(database):
    store = GenerationStore(database)
    job, _ = store.begin("alice", {"text": "a pending question"})
    store.append("alice", job.run_id, {"event": "on_message_delta", "data": {"text": "partial"}})
    assert store.recover_orphans() == 1
    assert store.recover_orphans() == 0
    assert store.latest("alice", job.conversation_id).status == "interrupted"
    assert store.events("alice", job.run_id)[-1][1]["final"] is True
    final = store.events("alice", job.run_id)[-1][1]
    assert final["error"]
    assert final["responseMessage"]["content"][-1] == {"type": "error", "error": "Generation failed"}
    # The original React content renderer sees the same part on history reload.
    with database.connect() as conn:
        import json
        row = conn.execute("SELECT content FROM messages WHERE id=?", (job.response_message_id,)).fetchone()
    assert json.loads(row[0])[-1] == final["responseMessage"]["content"][-1]


@pytest.mark.asyncio
async def test_streaming_generation_http_reconnect_and_token_isolation(database, monkeypatch):
    # Load native modules before replacing the settings accessor: imports in
    # those modules otherwise retain the test lambda after monkeypatch undo.
    from local_shell_mcp import settings as settings_module
    from local_shell_mcp import tools  # noqa: F401
    settings = settings_module.Settings(state_dir=database.root, workspace_root=database.root,
                                        auth_mode="oauth")

    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)

    reply_done = False

    async def fake_stream(profile, messages, **kwargs):
        nonlocal reply_done
        assert profile.token == "model-secret"
        assert messages[-1]["content"] == "Hello"
        for fragment in ("Hi", " there"):
            await asyncio.sleep(0.01)
            yield fragment
        reply_done = True

    async def title_stream(profile, messages, **kwargs):
        assert reply_done
        assert json.loads(messages[-1]["content"])["reply"] == "Hi there"
        yield "Greeting"

    monkeypatch.setattr(generation_routes, "stream_model", title_stream)
    monkeypatch.setattr(generation_routes, "stream_model_with_tools", fake_stream)
    monkeypatch.setattr(generation_routes, "provider_config",
                        lambda kind, model: ProviderConfig("openai", model or "test", "https://test.invalid", "model-secret"))
    app = Starlette(routes=generation_routes.generation_routes())

    async def authenticated(scope, receive, send):
        if scope.get("type") == "http":
            principal = next((v.decode() for k, v in scope.get("headers", []) if k == b"x-test-owner"), None)
            if principal:
                scope.setdefault("state", {})["principal"] = SimpleNamespace(subject=principal)
        await app(scope, receive, send)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=authenticated), base_url="http://lsm") as client:
        alice, bob = {"x-test-owner": "alice", "x-librechat-generation-protocol": "2"}, {"x-test-owner": "bob"}
        assert (await client.post("/api/agents/chat", json={"text": "Hello"})).status_code == 401
        start = await client.post("/api/agents/chat", headers=alice, json={
            "conversationId": "new", "text": "Hello", "model": "test", "clientRequestId": "first"
        })
        assert start.status_code == 202, start.text
        identity = start.json()
        assert identity["generationProtocolVersion"] == 2
        cid = identity["conversationId"]
        assert (await client.get(f"/api/agents/chat/status/{cid}", headers=bob)).json()["active"] is False
        other = await client.get(f"/api/agents/chat/stream/{cid}", headers=bob)
        assert other.status_code == 404
        stream = await client.get(f"/api/agents/chat/stream/{cid}", headers=alice)
        assert stream.status_code == 200, stream.text
        assert stream.headers["x-librechat-generation-protocol"] == "2"
        events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        assert events[0]["created"] is True
        assert events[1]["event"] == "on_run_step"
        assert [event["data"]["delta"]["content"]["text"] for event in events if event.get("event") == "on_message_delta"] == ["Hi", " there"]
        assert events[0]["conversation"]["title"] == "New chat"
        assert events[-1]["conversation"]["title"] == "Greeting"
        assert events[-1]["responseMessage"]["text"] == "Hi there"
        assert events[-1]["final"] is True
        assert (await client.get(f"/api/agents/chat/status/{cid}", headers=alice)).json()["status"] == "complete"
        replay = await client.get(f"/api/agents/chat/stream/{cid}", headers=alice, params={"after": 2})
        assert replay.status_code == 200
        assert "on_message_delta" in replay.text
        assert (await client.get(f"/api/agents/chat/stream/{cid}", headers=alice,
                                 params={"generationCreatedAt": "1"})).status_code == 409
    await generation_routes.shutdown_generations()


@pytest.mark.asyncio
async def test_http_negotiation_persists_first_protocol_and_never_upgrades(database, monkeypatch):
    monkeypatch.setattr(generation_routes, "_database", lambda: database)
    monkeypatch.setattr(generation_routes, "_owner", lambda request: "alice")
    monkeypatch.setattr(generation_routes, "provider_config",
                        lambda kind, model: ProviderConfig("openai", "test", "https://test.invalid", "secret"))

    async def parked(*args, **kwargs):
        pass

    monkeypatch.setattr(generation_routes, "_start_task", parked)
    app = Starlette(routes=generation_routes.generation_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for index, (body_version, query, header, expected) in enumerate([
            (None, {}, {}, 1),
            (2, {}, {}, 2),
            (2, {"generationProtocolVersion": "1"}, {}, 1),
            (None, {}, {"x-librechat-generation-protocol": "2"}, 2),
            (2, {}, {"x-librechat-generation-protocol": "invalid"}, 1),
        ]):
            payload = {"text": "hello", "clientRequestId": "negotiation-" + str(index)}
            if body_version is not None:
                payload["generationProtocolVersion"] = body_version
            started = await client.post("/api/agents/chat", json=payload, params=query, headers=header)
            assert started.status_code == 202, started.text
            assert started.json()["generationProtocolVersion"] == expected
            assert started.headers["x-librechat-generation-protocol"] == str(expected)
            cid = started.json()["conversationId"]
            stored = GenerationStore(database).latest("alice", cid)
            assert stored.protocol_version == expected
            retried = await client.post("/api/agents/chat", json={**payload, "generationProtocolVersion": 2})
            assert retried.json()["generationProtocolVersion"] == expected
            abort = await client.post("/api/agents/chat/abort", json={
                "conversationId": cid, "generationProtocolVersion": 2,
            })
            assert abort.json()["generationProtocolVersion"] == expected
            stream = await client.get("/api/agents/chat/stream/" + cid,
                                      params={"generationProtocolVersion": "2"})
            assert stream.headers["x-librechat-generation-protocol"] == str(expected)
            status = await client.get("/api/agents/chat/status/" + cid,
                                      params={"generationProtocolVersion": "2"})
            assert status.json()["generationProtocolVersion"] == expected


@pytest.mark.asyncio
async def test_live_compaction_http_is_owner_scoped_and_obeys_settings(database, monkeypatch):
    from local_shell_mcp.webui.storage import WorkspaceRepository

    store = GenerationStore(database)
    run, _ = store.begin('alice', {'text': 'Monitor'})
    monkeypatch.setattr(generation_routes, '_database', lambda: database)
    monkeypatch.setattr(generation_routes, '_owner', lambda request: request.headers['x-test-owner'])
    app = Starlette(routes=generation_routes.generation_routes())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
        body = {'conversationId': run.conversation_id}
        alice = {'x-test-owner': 'alice'}
        bob = {'x-test-owner': 'bob'}
        url = '/api/agents/chat/compact'
        assert (await client.post(url, json=body, headers=bob)).status_code == 409
        assert (await client.post(url, json={}, headers=alice)).status_code == 400
        repo = WorkspaceRepository(database)
        repo.save_setting('alice', 'endpoints', {'summarization': {'enabled': False}})
        assert (await client.post(url, json=body, headers=alice)).status_code == 403
        repo.save_setting('alice', 'endpoints', {})
        response = await client.post(url, json=body, headers=alice)
        assert response.status_code == 202
        receipt = response.json()
        status_url = f"{url}/{receipt['runId']}/{receipt['requestId']}"
        assert (await client.get(status_url, headers=alice)).json() == {'status': 'pending'}
        query = {'conversationId': run.conversation_id}
        assert (await client.get(url, params=query, headers=alice)).json() == {
            'active': True, 'receipt': receipt}
        assert (await client.get(url, params=query, headers=bob)).json() == {'active': False}
        assert (await client.get(status_url, headers=bob)).status_code == 404
        store.settle_live_compaction('alice', run.run_id, receipt['requestId'], success=True)
        assert (await client.get(status_url, headers=alice)).json() == {'status': 'complete'}
        assert (await client.get(url, params=query, headers=alice)).json() == {'active': False}
        assert store.finish('alice', run.run_id, status='complete', text='Done')
        assert (await client.post(url, json=body, headers=alice)).status_code == 409
        manual, _ = store.begin('alice', {
            'conversationId': run.conversation_id,
            'parentMessageId': run.response_message_id,
            'text': '',
            'compact': True,
        })
        manual_receipt = {'runId': manual.run_id, 'requestId': 'manual'}
        assert (await client.get(url, params=query, headers=alice)).json() == {
            'active': True, 'receipt': manual_receipt}
        assert (await client.get(f"{url}/{manual.run_id}/manual", headers=alice)).json() == {'status': 'pending'}
        assert (await client.get(url, params=query, headers=bob)).json() == {'active': False}
        assert (await client.post(url, json=body, headers=alice)).status_code == 409
        assert (await client.post(url, json={**body, 'parentMessageId': run.response_message_id},
                                  headers=alice)).json() == manual_receipt
        assert (await client.post(url, json={**body, 'parentMessageId': run.response_message_id},
                                  headers=bob)).status_code == 404
        assert store.finish('alice', manual.run_id, status='error', text='')
        terminal = (await client.get(f"{url}/{manual.run_id}/manual", headers=alice)).json()
        assert terminal['status'] == 'failed'
        assert terminal['responseMessageId'] == manual.response_message_id
        assert terminal['responseMessage']['messageId'] == manual.response_message_id
        assert terminal['responseMessage']['parentMessageId'] == manual.user_message_id
        assert terminal['responseMessage']['content'][-1]['type'] == 'error'
        snapshot, _ = store.resume_snapshot('alice', manual.run_id)
        assert snapshot['userMessage'] == {'messageId': manual.user_message_id,
                                            'conversationId': manual.conversation_id, 'text': ''}
        assert (await client.get(url, params=query, headers=alice)).json() == {'active': False}


@pytest.mark.asyncio
async def test_failed_turn_can_retry_with_current_channel_and_continue(database, monkeypatch):
    from local_shell_mcp.webui import provider_profiles
    from local_shell_mcp.webui.storage import WorkspaceRepository

    store = GenerationStore(database)
    repo = WorkspaceRepository(database)
    monkeypatch.setattr(generation_routes, "_database", lambda: database)
    monkeypatch.setattr(generation_routes, "_owner", lambda request: "alice")
    channel = {"provider": "openai", "base_url": "https://old.invalid/v1",
               "api_key": "old-key", "models": ["free-model"]}
    monkeypatch.setattr(provider_profiles, "profile", lambda name: dict(channel))
    profiles = []

    async def finish_run(owner, generation, profile, agent, **kwargs):
        profiles.append(profile)
        if len(profiles) == 1:
            store.finish(owner, generation.run_id, status="error", error="HTTP 429")
        else:
            store.finish(owner, generation.run_id, status="complete", text="Recovered")

    monkeypatch.setattr(generation_routes, "_start_task", finish_run)
    app = Starlette(routes=generation_routes.generation_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/agents/chat/Custom"
        first = await client.post(url, json={"text": "Original prompt", "model": "free-model",
                                            "clientRequestId": "original"})
        assert first.status_code == 202, first.text
        cid = first.json()["conversationId"]
        failed = store.latest("alice", cid)
        terminal = store.events("alice", failed.run_id)[-1][1]
        assert terminal["error"] == "HTTP 429"
        assert terminal["requestMessage"]["messageId"] == failed.user_message_id
        assert terminal["responseMessage"]["messageId"] == failed.response_message_id
        assert terminal["responseMessage"]["model"] == "free-model"
        assert terminal["responseMessage"]["createdAt"]
        assert terminal["requestMessage"]["createdAt"]

        channel.update(base_url="https://new.invalid/v1", api_key="new-key", models=["go-model"])
        retry = await client.post(url, json={
            "conversationId": cid, "text": "Original prompt", "model": "go-model",
            "clientRequestId": "retry", "messageId": "optimistic-retry",
            "overrideParentMessageId": failed.user_message_id, "isRegenerate": True,
        })
        assert retry.status_code == 202, retry.text
        recovered = store.latest("alice", cid)
        assert recovered.run_id != failed.run_id
        assert recovered.user_message_id == failed.user_message_id
        assert recovered.status == "complete"
        retry_terminal = store.events("alice", recovered.run_id)[-1][1]
        assert retry_terminal["responseMessage"]["parentMessageId"] == failed.user_message_id
        assert retry_terminal["requestMessage"]["messageId"] == failed.user_message_id
        assert retry_terminal["responseMessage"]["model"] == "go-model"
        history = repo.messages("alice", cid)["messages"]
        assert sum(m["role"] == "user" for m in history) == 1
        assert len(history) == 3

        followup = await client.post(url, json={
            "conversationId": cid, "text": "Next turn", "model": "go-model",
            "clientRequestId": "next", "parentMessageId": recovered.response_message_id,
        })
        assert followup.status_code == 202, followup.text
        assert store.latest("alice", cid).status == "complete"

    assert [(p.model, p.url, p.token) for p in profiles] == [
        ("free-model", "https://old.invalid/v1/chat/completions", "old-key"),
        ("go-model", "https://new.invalid/v1/chat/completions", "new-key"),
        ("go-model", "https://new.invalid/v1/chat/completions", "new-key"),
    ]


def test_empty_aborted_terminal_has_no_uncommitted_assistant(database):
    store = GenerationStore(database)
    job, _ = store.begin("alice", {"text": "Stop immediately"})
    assert store.finish("alice", job.run_id, status="aborted")
    final = store.events("alice", job.run_id)[-1][1]
    assert final["requestMessage"]["messageId"] == job.user_message_id
    assert final.get("responseMessage") is None
    assert final["aborted"] is True
    followup, fresh = store.begin("alice", {
        "conversationId": job.conversation_id, "text": "Continue chatting",
        "parentMessageId": final["requestMessage"]["messageId"],
    })
    assert fresh and followup.run_id != job.run_id


def test_new_conversation_records_the_generating_agent(database):
    """A new chat must remember which agent started it.

    The WebUI resolves a chat's agent badge from conversations.agent_id and
    otherwise picks an arbitrary agent from its own map, so a generation
    created for a specific agent was displayed under an unrelated one.
    """
    from local_shell_mcp.webui.agents import AgentRepository

    agents = AgentRepository(database)
    agent = agents.create("alice", {"name": "Scheduler", "provider": "openAI", "model": "test"})
    store = GenerationStore(database)

    run, _ = store.begin("alice", {"text": "Check the queue"}, agent)
    with database.connect() as db:
        assert db.execute("SELECT agent_id FROM conversations WHERE id=?",
                          (run.conversation_id,)).fetchone()[0] == agent["id"]
        assert db.execute("SELECT agent_id FROM runs WHERE id=?",
                          (run.run_id,)).fetchone()[0] == agent["id"]


def test_new_conversation_without_an_agent_stays_unassigned(database):
    """An ordinary chat has no agent, and must not acquire one."""
    store = GenerationStore(database)

    run, _ = store.begin("alice", {"text": "Plain chat", "endpoint": "agents", "model": "test"})
    with database.connect() as db:
        assert db.execute("SELECT agent_id FROM conversations WHERE id=?",
                          (run.conversation_id,)).fetchone()[0] is None


def test_latest_source_reports_the_newest_run_identity(database):
    """A named channel and its agent live on the run, not the conversation row."""
    from local_shell_mcp.webui.agents import AgentRepository

    agents = AgentRepository(database)
    agent = agents.create("alice", {"name": "Scheduler", "provider": "openAI", "model": "test"})
    store = GenerationStore(database)
    first, _ = store.begin("alice", {"text": "Check the queue", "endpoint": "Channel-A",
                                     "model": "model-a"}, agent)
    assert store.finish("alice", first.run_id, status="complete", text="done")
    # A bound Agent outranks the request, exactly as admission resolves it.
    assert store.latest_source("alice", first.conversation_id) == {
        "agent_id": agent["id"], "provider": "openAI", "model": "test",
    }
    # A newer plain turn on a different channel supersedes the older one.
    second, _ = store.begin("alice", {"text": "Next", "conversationId": first.conversation_id,
                                      "parentMessageId": first.response_message_id,
                                      "endpoint": "Channel-B", "model": "model-b"})
    assert store.latest_source("alice", second.conversation_id) == {
        "agent_id": None, "provider": "Channel-B", "model": "model-b",
    }
    # Ownership stays scoped, and a conversation with no run has no source.
    assert store.latest_source("bob", first.conversation_id) is None
    assert store.latest_source("alice", "missing") is None


@pytest.mark.asyncio
async def test_manual_compaction_resolves_channel_from_the_run_not_built_in_openai(database, monkeypatch):
    """A keyless channel recorded only on the run must still admit compaction.

    An Agent conversation created before conversations.agent_id existed keeps it
    NULL, so admission fell back to the built-in `openai` channel and rejected
    the request with "An OpenAI-compatible model API key is required".
    """
    from local_shell_mcp.webui.agents import AgentRepository

    agents = AgentRepository(database)
    agent = agents.create("alice", {"name": "Bot", "provider": "Plugin-Channel", "model": "plugin-model"})
    store = GenerationStore(database)
    run, _ = store.begin("alice", {"text": "Poll", "endpoint": "agents", "model": "plugin-model"}, agent)
    assert store.finish("alice", run.run_id, status="complete", text="ok")
    # Reproduce the legacy shape: the conversation row lost its agent and endpoint.
    with database.connect() as db:
        db.execute("UPDATE conversations SET agent_id=NULL,endpoint='agents' WHERE id=?",
                   (run.conversation_id,))

    seen = {}

    def fake_provider_config(kind, model):
        seen["kind"], seen["model"] = kind, model
        if kind == "openai":
            raise ValueError("An OpenAI-compatible model API key is required")
        return ProviderConfig("openai", model or "test", "https://test.invalid", "")

    async def parked(*args, **kwargs):
        pass

    monkeypatch.setattr(generation_routes, "_database", lambda: database)
    monkeypatch.setattr(generation_routes, "_owner", lambda request: "alice")
    monkeypatch.setattr(generation_routes, "provider_config", fake_provider_config)
    monkeypatch.setattr(generation_routes, "_start_task", parked)
    app = Starlette(routes=generation_routes.generation_routes())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/agents/chat/compact", json={
            "conversationId": run.conversation_id,
            "parentMessageId": run.response_message_id,
        })
    assert response.status_code == 202, response.text
    assert seen == {"kind": "Plugin-Channel", "model": "plugin-model"}
    compaction = GenerationStore(database).latest("alice", run.conversation_id)
    assert compaction.agent_id == agent["id"]


@pytest.mark.asyncio
async def test_manual_compaction_keeps_an_explicitly_selected_channel(database, monkeypatch):
    """Switching the chat's model must not be overridden by the older run."""
    from local_shell_mcp.webui.storage import WorkspaceRepository

    store = GenerationStore(database)
    run, _ = store.begin("alice", {"text": "Poll", "endpoint": "agents", "model": "old-model"})
    assert store.finish("alice", run.run_id, status="complete", text="ok")
    WorkspaceRepository(database).update_conversation("alice", run.conversation_id, {
        "endpoint": "New-Channel", "model": "new-model",
    })

    seen = {}

    def fake_provider_config(kind, model):
        seen["kind"], seen["model"] = kind, model
        return ProviderConfig("openai", model or "test", "https://test.invalid", "")

    async def parked(*args, **kwargs):
        pass

    monkeypatch.setattr(generation_routes, "_database", lambda: database)
    monkeypatch.setattr(generation_routes, "_owner", lambda request: "alice")
    monkeypatch.setattr(generation_routes, "provider_config", fake_provider_config)
    monkeypatch.setattr(generation_routes, "_start_task", parked)
    app = Starlette(routes=generation_routes.generation_routes())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/agents/chat/compact", json={
            "conversationId": run.conversation_id,
            "parentMessageId": run.response_message_id,
        })
    assert response.status_code == 202, response.text
    assert seen == {"kind": "New-Channel", "model": "new-model"}


@pytest.mark.asyncio
async def test_manual_compaction_ignores_a_deleted_agent(database, monkeypatch):
    """A removed Agent must not turn compaction into a 404."""
    from local_shell_mcp.webui.agents import AgentRepository

    agents = AgentRepository(database)
    agent = agents.create("alice", {"name": "Bot", "provider": "Plugin-Channel", "model": "plugin-model"})
    store = GenerationStore(database)
    run, _ = store.begin("alice", {"text": "Poll", "endpoint": "agents", "model": "plugin-model"}, agent)
    assert store.finish("alice", run.run_id, status="complete", text="ok")
    with database.connect() as db:
        db.execute("UPDATE conversations SET agent_id=NULL,endpoint='agents' WHERE id=?",
                   (run.conversation_id,))
        db.execute("DELETE FROM agents WHERE id=? AND owner=?", (agent["id"], "alice"))

    seen = {}

    def fake_provider_config(kind, model):
        seen["kind"], seen["model"] = kind, model
        return ProviderConfig("openai", model or "test", "https://test.invalid", "")

    async def parked(*args, **kwargs):
        pass

    monkeypatch.setattr(generation_routes, "_database", lambda: database)
    monkeypatch.setattr(generation_routes, "_owner", lambda request: "alice")
    monkeypatch.setattr(generation_routes, "provider_config", fake_provider_config)
    monkeypatch.setattr(generation_routes, "_start_task", parked)
    app = Starlette(routes=generation_routes.generation_routes())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/agents/chat/compact", json={
            "conversationId": run.conversation_id,
            "parentMessageId": run.response_message_id,
        })
    assert response.status_code == 202, response.text
    assert seen["kind"] == "Plugin-Channel"
    assert GenerationStore(database).latest("alice", run.conversation_id).agent_id is None


@pytest.mark.asyncio
async def test_manual_compaction_recovers_a_channel_stored_only_on_the_run(database, monkeypatch):
    """A named channel in `provider` never reaches the conversation's endpoint.

    `begin()` records `endpoint` on the conversation row, so an `agents` chat
    whose turn ran on a keyless plugin channel left no channel to resolve.
    """
    store = GenerationStore(database)
    run, _ = store.begin("alice", {"text": "Poll", "endpoint": "agents",
                                   "provider": "Plugin-Channel", "model": "plugin-model"})
    assert store.finish("alice", run.run_id, status="complete", text="ok")
    with database.connect() as db:
        assert db.execute("SELECT endpoint FROM conversations WHERE id=?",
                          (run.conversation_id,)).fetchone()[0] == "agents"

    seen = {}

    def fake_provider_config(kind, model):
        seen["kind"], seen["model"] = kind, model
        if kind == "openai":
            raise ValueError("An OpenAI-compatible model API key is required")
        return ProviderConfig("openai", model or "test", "https://test.invalid", "")

    async def parked(*args, **kwargs):
        pass

    monkeypatch.setattr(generation_routes, "_database", lambda: database)
    monkeypatch.setattr(generation_routes, "_owner", lambda request: "alice")
    monkeypatch.setattr(generation_routes, "provider_config", fake_provider_config)
    monkeypatch.setattr(generation_routes, "_start_task", parked)
    app = Starlette(routes=generation_routes.generation_routes())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/agents/chat/compact", json={
            "conversationId": run.conversation_id,
            "parentMessageId": run.response_message_id,
        })
    assert response.status_code == 202, response.text
    assert seen == {"kind": "Plugin-Channel", "model": "plugin-model"}
