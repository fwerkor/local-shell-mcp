"""Real Python run-loop paths for delegation, handoff, malformed calls and errors."""

from __future__ import annotations

import json

import pytest

from local_shell_mcp.settings import get_settings
from local_shell_mcp.sqlite_store import shared_database
from local_shell_mcp.webui import agent_runner, generation_routes
from local_shell_mcp.webui.agents import AgentRepository
from local_shell_mcp.webui.generations import GenerationStore
from local_shell_mcp.webui.providers import ModelToolCall, ProviderConfig


@pytest.fixture
def active_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    get_settings.cache_clear()
    database = shared_database(get_settings().state_dir)
    store = GenerationStore(database)
    profile = ProviderConfig("openai", "fake", "http://127.0.0.1:11434/v1/chat/completions", "")
    yield database, store, profile
    get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["subagent", "handoff"])
async def test_real_generation_run_loop_uses_original_subagent_and_handoff(active_generation, monkeypatch, mode):
    database, store, profile = active_generation
    agents = AgentRepository(database)
    child = agents.create("local", {"name": "Child", "provider": "openAI", "model": "child",
                                      "instructions": "Help with reports"})
    fields = {"name": "Parent", "provider": "openAI", "model": "fake", "instructions": "Use a specialist"}
    if mode == "subagent":
        fields["subagents"] = {"enabled": True, "allowSelf": False, "agent_ids": [child["id"]]}
    else:
        fields["edges"] = [{"from": "", "to": child["id"], "edgeType": "handoff"}]
    parent = agents.create("local", fields)
    generation, _ = store.begin("local", {"text": "Summarize private parent context"}, parent)
    observed = []

    async def model(profile, history, **kwargs):
        names = {item["function"]["name"] for item in kwargs["tools"]}
        assert "delegate_agent" not in names and "handoff_agent" not in names
        observed.append((profile.model, history.copy()))
        if profile.model == "child":
            if mode == "subagent":
                assert history[-1]["content"] == "Give a concise summary"
                assert all("private parent context" not in str(message) for message in history)
            yield "Child summary."
        elif any(message.get("role") == "tool" for message in history):
            assert history[-1]["content"] == "Child summary."
            yield "Final parent summary."
        elif mode == "subagent":
            assert "subagent" in names
            schema = next(tool["function"]["parameters"] for tool in kwargs["tools"]
                          if tool["function"]["name"] == "subagent")
            child_type = schema["properties"]["subagent_type"]["enum"][0]
            yield ModelToolCall("call-child", "subagent", {
                "subagent_type": child_type, "description": "Give a concise summary",
            })
        else:
            name = "transfer_to_" + child["id"]
            assert name in names
            yield ModelToolCall("call-child", name, {})

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", model)
    monkeypatch.setattr(agent_runner, "provider_config", lambda kind, model: ProviderConfig(
        "openai", model, "https://test.invalid", ""))
    await generation_routes._run_model("local", generation, profile, parent_agent=parent,
                                       instructions=parent["instructions"], granted_scopes=frozenset({"shell:read"}))
    assert store.latest("local", generation.conversation_id).status == "complete"
    final = store.events("local", generation.run_id)[-1][1]["responseMessage"]["text"]
    assert final == ("Child summary." if mode == "handoff" else "Final parent summary.")
    assert any(model == "child" for model, _ in observed)
    with database.connect() as connection:
        assert connection.execute("SELECT count(*) FROM agent_checkpoints").fetchone()[0] >= 3


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", [
    "repeated_tools", "invalid_ask_user", "invalid_options", "invalid_mcp_arguments",
    "multiple_delegates", "orphaned_external_approval", "oversized_call",
])
async def test_generation_rejects_invalid_model_tool_actions(active_generation, monkeypatch, behavior):
    database, store, profile = active_generation
    generation, _ = store.begin("local", {"conversationId": "new", "text": "Do the task"})
    async def misbehaving(profile, history, **kwargs):
        if behavior == "repeated_tools":
            yield ModelToolCall("x", "file_read", {"path": "missing"})
        elif behavior == "invalid_ask_user":
            yield ModelToolCall("x", "ask_user_question", {"question": ""})
        elif behavior == "invalid_options":
            yield ModelToolCall("x", "ask_user_question", {"question": "Choose", "options": ["wrong"]})
        elif behavior == "invalid_mcp_arguments":
            yield ModelToolCall("x", "mcp_tool_call", {"name": "missing", "arguments": []})
        elif behavior == "multiple_delegates":
            for key in ("one", "two"):
                yield ModelToolCall(key, "delegate_agent", {"agent_id": "agent_test", "task": "thing"})
        elif behavior == "orphaned_external_approval":
            yield ModelToolCall("x", "mcp_tool_call", {"name": "test:read", "arguments": {}})
        elif behavior == "oversized_call":
            yield ModelToolCall("x", "ask_user_question", {"question": "a" * 3000})

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", misbehaving)
    if behavior == "orphaned_external_approval":
        from local_shell_mcp.webui.routes import _repo
        _repo().save_setting("local", "conversation.permissions." + generation.conversation_id, {"mcp": False})
    await generation_routes._run_model(
        "local", generation, profile,
        ask_user_enabled=behavior in {"invalid_ask_user", "invalid_options", "oversized_call"},
        mcp_enabled=behavior in {"invalid_mcp_arguments", "orphaned_external_approval"},
        parent_agent={"subagents": ["agent_test"]} if behavior == "multiple_delegates" else None,
        granted_scopes=frozenset({"shell:read", "shell:write", "shell:execute"}),
    )
    assert store.latest("local", generation.conversation_id).status == "error"
    last = store.events("local", generation.run_id)[-1][1]
    assert last["final"] is True
    assert "error" in last


@pytest.mark.asyncio
async def test_external_tool_failure_is_returned_without_leaking_secrets(active_generation, monkeypatch):
    _, store, profile = active_generation
    generation, _ = store.begin("local", {"text": "Use tool"})

    async def rejected_call(*args, **kwargs):
        raise RuntimeError("Bearer a-private-secret")

    async def model(profile, history, **kwargs):
        if history[-1].get("role") == "tool":
            assert "RuntimeError" in history[-1]["content"]
            yield "The external tool could not be called."
        else:
            yield ModelToolCall("call-one", "mcp_tool_call", {"name": "test:tool", "arguments": {}})

    from local_shell_mcp.webui import nested_mcp

    monkeypatch.setattr(nested_mcp, "approved_call", rejected_call)
    monkeypatch.setattr(generation_routes, "stream_model_with_tools", model)
    await generation_routes._run_model("local", generation, profile, mcp_enabled=True,
                                       granted_scopes=frozenset({"shell:read", "shell:execute"}))
    assert store.latest("local", generation.conversation_id).status == "complete"
    final_events = json.dumps(store.events("local", generation.run_id))
    assert "Bearer a-private-secret" not in final_events
    assert "The external tool could not be called." in final_events


@pytest.mark.asyncio
async def test_generation_http_bad_identifiers_and_non_active_abort(active_generation, monkeypatch):
    import httpx
    from starlette.applications import Starlette

    _, store, profile = active_generation
    monkeypatch.setattr(generation_routes, "provider_config", lambda *_: profile)
    app = Starlette(routes=generation_routes.generation_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/agents/chat", json={"agent_id": ["invalid"], "text": "hello"})
        assert response.status_code == 400
        response = await client.post("/api/agents/chat", json={"projectId": ["invalid"], "text": "hello"})
        assert response.status_code == 400
        assert (await client.post("/api/agents/chat/resume", json={"conversationId": 4})).status_code == 400
        assert (await client.post("/api/agents/chat/resume", json={"conversationId": "missing"})).status_code == 404
        generation, _ = store.begin("local", {"conversationId": "new", "text": "abort this"})
        response = await client.post("/api/agents/chat/abort", json={
            "conversationId": generation.conversation_id,
            "generationCreatedAt": generation.generation_created_at,
        })
        assert response.status_code == 200
        assert store.latest("local", generation.conversation_id).status == "aborted"
        response = await client.post("/api/agents/chat/resume", json={"conversationId": generation.conversation_id,
                                                                        "actionId": "continue"})
        assert response.status_code == 409


@pytest.mark.asyncio
async def test_generation_resume_rejects_invalid_human_action_and_inactive_state(active_generation, monkeypatch):
    import httpx
    from starlette.applications import Starlette

    _, store, profile = active_generation
    monkeypatch.setattr(generation_routes, "provider_config", lambda *_: profile)
    generation, _ = store.begin("local", {"conversationId": "new", "text": "continue"})
    pending = {"actionId": "one", "payload": {"type": "ask_user_question", "tool_call_id": "ask"}}
    assert store.pause_for_question("local", generation.run_id, pending, [], "partial")
    app = Starlette(routes=generation_routes.generation_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/agents/chat/resume"
        assert (await client.post(url, json={"conversationId": generation.conversation_id,
                                             "actionId": ""})).status_code == 400
        assert (await client.post(url, json={"conversationId": generation.conversation_id,
                                             "actionId": "one", "generationCreatedAt": -1})).status_code == 409
        assert (await client.post(url, json={"conversationId": generation.conversation_id,
                                             "actionId": "outdated"})).status_code == 409
        assert store.pending_action("local", generation.run_id)["actionId"] == "one"


@pytest.mark.asyncio
async def test_agent_without_machine_access_still_has_session_tools(active_generation, monkeypatch):
    _, store, profile = active_generation
    generation, _ = store.begin("local", {"conversationId": "new", "text": "Respond plainly"})

    async def session_tools_model(profile, history, **kwargs):
        assert {item["function"]["name"] for item in kwargs["tools"]} == {
            "session_manage", "plan_manage", "web_search", "web_fetch", "sleep",
        }
        yield "Plain chat works."

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", session_tools_model)
    await generation_routes._run_model(
        "local", generation, profile,
        parent_agent={"id": "agent_empty", "subagents": [], "instructions": "Act normally"},
    )
    assert store.latest("local", generation.conversation_id).status == "complete"
    assert store.events("local", generation.run_id)[-1][1]["responseMessage"]["text"] == "Plain chat works."

@pytest.mark.asyncio
async def test_resume_after_steer_uses_latest_message_creation_step(active_generation, monkeypatch):
    database, store, profile = active_generation
    generation, _ = store.begin("local", {"text": "Question"})
    old_step = "step_" + generation.run_id
    steer_step = old_step + "_after_steer_2"
    for index, ident in enumerate((old_step, steer_step)):
        store.append("local", generation.run_id, {"event": "on_run_step", "data": {
            "type": "message_creation", "id": ident, "index": index * 2, "created_at": 1234,
        }})
    monkeypatch.setattr(generation_routes, "_generation_store", lambda: store)
    monkeypatch.setattr(generation_routes, "_database", lambda: database)

    class FakeRunner:
        def __init__(self, *args, on_text, **kwargs):
            self.on_text = on_text
            self.partial_text = "resumed"

        async def run(self, history):
            assert history == [{"role": "user", "content": "Question"}]
            await self.on_text("resumed")

    monkeypatch.setattr(agent_runner, "AgentRunner", FakeRunner)
    await generation_routes._run_model("local", generation, profile,
                                      resume_history=[{"role": "user", "content": "Question"}])
    events = [event for _, event in store.events("local", generation.run_id)]
    assert any(event.get("event") == "on_message_delta" and event["data"]["id"] == steer_step
               for event in events)
    assert any(event.get("event") == "on_run_step_closed" and event["data"]["index"] == 2
               for event in events)


@pytest.mark.asyncio
async def test_terminal_resume_replays_final_after_snapshot_watermark(active_generation, monkeypatch):
    _, store, _ = active_generation
    generation, _ = store.begin("local", {"text": "What happened?"})
    assert store.finish("local", generation.run_id, status="complete", text="Done")
    monkeypatch.setattr(generation_routes, "_generation_store", lambda: store)
    packets = [packet.decode() async for packet in generation_routes._events(
        "local", generation, resume=True)]
    assert any('"sync":true' in packet for packet in packets)
    assert any('"final":true' in packet for packet in packets)


@pytest.mark.parametrize("agent_id, model_label, expected", [
    (None, None, "deepseek-v4.1-flash"),
    (None, "My model", "My model"),
    ("agent_named", "Private model", "Assistant"),
])
def test_generation_sender_uses_model_only_for_direct_chats(active_generation, agent_id, model_label, expected):
    _, store, _ = active_generation
    payload = {"text": "Hello", "model": "deepseek-v4.1-flash"}
    if agent_id:
        payload["agent_id"] = agent_id
    if model_label:
        payload["modelLabel"] = model_label
    generation, _ = store.begin("local", payload)
    snapshot, _ = store.resume_snapshot("local", generation.run_id)
    assert snapshot["sender"] == expected
    assert store.finish("local", generation.run_id, status="complete", text="Done")
    final = store.events("local", generation.run_id)[-1][1]["responseMessage"]
    assert final["sender"] == expected


def test_terminal_content_preserves_completed_tool_before_later_steer_and_text(active_generation):
    _, store, _ = active_generation
    generation, _ = store.begin('local', {'text': 'First execute, then change direction'})
    assert store.append('local', generation.run_id, {'event': 'on_run_step_completed', 'data': {
        'result': {'id': 'step-tool', 'tool_call': {'id': 'call-exec', 'name': 'file_read',
                                                  'args': {}, 'output': 'Old tool result'}}}})
    assert store.append('local', generation.run_id, {'event': 'on_steer_applied',
                     'data': {'part': {'type': 'steer', 'steerId': 'steer-1',
                                       'steer': 'Now take a new direction'}}})
    assert store.append('local', generation.run_id, {'event': 'on_message_delta',
                     'data': {'delta': {'content': {'type': 'text', 'text': 'Updated answer'}}}})
    snapshot, _ = store.resume_snapshot('local', generation.run_id)
    assert [item['type'] for item in snapshot['aggregatedContent']] == ['tool_call', 'steer', 'text']
    assert store.finish('local', generation.run_id, status='complete', text='Updated answer')
    final = store.events('local', generation.run_id)[-1][1]['responseMessage']['content']
    assert [item['type'] for item in final] == ['tool_call', 'steer', 'text']


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [
    {'content': [{'type': 'text', 'text': 'Bearer secret-token'}]},
    {'quotes': ['Bearer secret-token']},
])
async def test_structured_content_and_quotes_must_pass_submission_policy_before_admission(
        active_generation, monkeypatch, payload):
    import httpx
    from starlette.applications import Starlette
    from starlette.routing import Route

    from local_shell_mcp.webui import memory_protection

    db, _, _ = active_generation
    monkeypatch.setattr(generation_routes, '_database', lambda: db)
    monkeypatch.setattr(generation_routes, '_owner', lambda request: 'local')
    monkeypatch.setattr(memory_protection, 'configured_filters', lambda repo, owner: {
        'messages': {'pii': {'action': 'block', 'fields': ['content_part'],
                             'starterPatterns': ['bearer_header']}}})
    app = Starlette(routes=[Route('/chat', generation_routes.start_generation, methods=['POST'])])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url='http://test') as client:
        response = await client.post('/chat', json={
            'text': 'safe title', 'model': 'example', **payload})
    assert response.status_code == 400
    assert response.json()['error'] == 'content_filter_block'
    with db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == 0

async def test_handoff_without_system_prompt_retains_final_model_steps(active_generation, monkeypatch):
    database, store, profile = active_generation
    generation, _ = store.begin('local', {'text': 'Original request'})

    class HandoffRunner:
        def __init__(self, *args, **kwargs):
            self.partial_text = 'Specialist answered'

        async def run(self, original):
            assert original[0]['role'] == 'system'
            return [
                {'role': 'user', 'content': 'Original request'},
                {'role': 'assistant', 'content': 'Specialist answered'},
            ]

    monkeypatch.setattr(agent_runner, 'AgentRunner', HandoffRunner)
    monkeypatch.setattr(generation_routes, '_generation_store', lambda: store)
    monkeypatch.setattr(generation_routes, '_database', lambda: database)
    await generation_routes._run_model('local', generation, profile, instructions='Source only')
    assert store.get('local', generation.run_id).status == 'complete'
    recovered = store.history('local', generation.conversation_id)
    assert any(item.get('content') == 'Specialist answered' for item in recovered)


def test_aborted_checkpoint_replay_retains_streamed_answer_after_completed_tool(active_generation, monkeypatch):
    from local_shell_mcp.webui.generation_routes import _recovered_terminal_steps

    _, store, _ = active_generation
    generation, _ = store.begin('local', {'text': 'Explain what the tool found'})
    prior = [{'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': 'tool-a', 'type': 'function', 'function': {'name': 'file_read', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'tool-a', 'name': 'file_read', 'content': 'Important fact'}]
    monkeypatch.setattr(store, 'checkpoint_model_steps', lambda owner, run_id: prior)
    text = 'Partial explanation already displayed.'
    steps = _recovered_terminal_steps(store, 'local', generation.run_id, text)
    assert steps[-1] == {'role': 'assistant', 'content': text}
    assert steps[:2] == prior
    assert store.finish('local', generation.run_id, status='aborted', text=text, model_steps=steps)
    replay = store.history('local', generation.conversation_id)
    assert replay[-1] == {'role': 'assistant', 'content': text}
    assert any(item.get('role') == 'tool' and item.get('content') == 'Important fact' for item in replay)
    assert [part['role'] for part in replay].count('tool') == 1


def test_aborted_checkpoint_replay_does_not_duplicate_already_saved_assistant_prefix():
    from local_shell_mcp.webui.generation_routes import _recovered_terminal_steps

    class StubStore:
        def checkpoint_model_steps(self, owner, run_id):
            return [{'role': 'assistant', 'content': 'Partial'}]

    assert _recovered_terminal_steps(StubStore(), 'owner', 'run', 'Partial answer') == [
        {'role': 'assistant', 'content': 'Partial answer'}]


@pytest.mark.asyncio
async def test_resume_replays_attachments_consumed_outside_aggregated_content(active_generation, monkeypatch):
    _, store, _ = active_generation
    monkeypatch.setattr(generation_routes, '_generation_store', lambda: store)
    generation, _ = store.begin('local', {'text': 'Create a resource'})
    store.append('local', generation.run_id, {'event': 'on_message_delta',
        'data': {'id': 'step', 'delta': {'content': {'type': 'text', 'text': 'Prepared'}}}})
    attachment = {'type': 'ui_resources', 'messageId': generation.response_message_id,
                  'toolCallId': 'tool-1', 'ui_resources': [{'resourceId': 'resource-1'}]}
    store.append('local', generation.run_id, {'event': 'attachment', 'data': attachment})
    store.append('local', generation.run_id, {'event': 'on_pending_action',
        'data': {'actionId': 'ask-1'}})
    emitted = []
    stream = generation_routes._events('local', generation, resume=True)
    for _ in range(2):
        emitted.append((await anext(stream)).decode())
    await stream.aclose()
    decoded = [json.loads(packet.partition('data: ')[2].split('\n\n', 1)[0]) for packet in emitted]
    assert decoded[0]['sync'] is True
    assert decoded[1] == {'event': 'attachment', 'data': attachment}
    assert decoded[0]['resumeState']['aggregatedContent'][0]['text'] == 'Prepared'
