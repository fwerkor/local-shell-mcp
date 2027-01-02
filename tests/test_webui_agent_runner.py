"""Integrated source Agent execution with real LSM tools, human review and SQLite."""

import asyncio
import json

import httpx
import pytest
from conftest import poll_until_deadline
from starlette.applications import Starlette

from local_shell_mcp.settings import get_settings
from local_shell_mcp.sqlite_store import shared_database
from local_shell_mcp.webui import agent_runner, generation_routes
from local_shell_mcp.webui.agent_runner import AgentRunner
from local_shell_mcp.webui.agent_runtime import AgentSuspended, RuntimeSafetyError
from local_shell_mcp.webui.agents import AgentRepository
from local_shell_mcp.webui.generations import GenerationStore
from local_shell_mcp.webui.providers import ModelToolCall, ProviderConfig
from local_shell_mcp.webui.routes import _repo


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    get_settings.cache_clear()
    database = shared_database(get_settings().state_dir)
    store = GenerationStore(database)
    profile = ProviderConfig("openai", "test", "https://test.invalid", "")
    monkeypatch.setattr(agent_runner, "provider_config", lambda kind, model: profile)
    monkeypatch.setattr(generation_routes, "provider_config", lambda kind, model: profile)
    _repo().save_setting("local", "agent.machine_policy.global", {"local": "write"})
    yield tmp_path, database, store, profile
    get_settings.cache_clear()


async def _wait_tasks():
    tasks = list(generation_routes._TASKS.values())
    if tasks:
        # Slow Windows CI runners can spend several seconds on file tool
        # dispatch before the continuation finishes. Keep a bounded wait.
        await asyncio.wait_for(asyncio.gather(*tasks), 30)


@pytest.mark.asyncio
async def test_model_retry_preference_applies_to_generation_and_summary(runtime, monkeypatch):
    from local_shell_mcp.webui import agent_runtime
    from local_shell_mcp.webui.context_budget import SummaryRequestLimits

    _, database, store, profile = runtime
    generation, _ = store.begin("local", {"text": "keep trying"})
    async def emit(_text):
        pass

    arguments = dict(scopes=set(), grant_expires=None, stream_tools=None,
                     stream_text=None, on_text=emit, profile=profile)
    assert AgentRunner("local", generation, database, store, **arguments).model_max_retries is None
    _repo().save_setting("local", "user.preferences", {"modelMaxRetries": 42})
    runner = AgentRunner("local", generation, database, store, **arguments)
    assert runner.model_max_retries == 42
    requests = 0

    async def fail_once(*args, **kwargs):
        nonlocal requests
        requests += 1
        if requests <= 12:
            raise httpx.RemoteProtocolError("temporary")
        return "summary"

    runner._request_summary_once = fail_once
    runner._wait_summary_retry = lambda _delay: asyncio.sleep(0)
    result = await runner._request_summary(
        profile, [], SummaryRequestLimits(100_000, disable_reasoning=True),
    )
    assert result == "summary"
    assert requests == 13

    generation, _ = store.begin("local", {"text": "keep the model turn alive"})
    attempts = 0

    async def recover_after_twelve_failures(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 12:
            raise httpx.RemoteProtocolError("temporary")
        yield "recovered"

    async def no_sleep(_seconds):
        pass

    monkeypatch.setattr(agent_runtime.asyncio, "sleep", no_sleep)
    runner = AgentRunner("local", generation, database, store, **{
        **arguments,
        "stream_tools": recover_after_twelve_failures,
        "stream_text": recover_after_twelve_failures,
    })
    history = await runner.run(store.history("local", generation.conversation_id))
    assert attempts == 13
    assert history[-1]["content"] == "recovered"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "dangerous", "all"])
async def test_real_batch_edit_and_reject_resume_updates_only_reviewed_file(runtime, monkeypatch, mode):
    root, database, store, profile = runtime
    agent = AgentRepository(database).create("local", {
        "name": "Writer", "provider": "openAI", "model": "test", "tools": ["file_write"],
    })
    if mode == "legacy":
        _repo().save_setting("local", "endpoints", {"agents": {"toolApproval": {
            "enabled": True, "ask": ["file_write"],
        }}})
    else:
        _repo().save_setting("local", "approval.mode", mode)
    generation, _ = store.begin("local", {"text": "write two files"}, agent)
    requests = 0

    async def model(profile, history, **kwargs):
        nonlocal requests
        requests += 1
        if requests == 1:
            yield "Checking with you first."
            yield ModelToolCall("first", "file_write", {"path": "old.txt", "content": "old"})
            yield ModelToolCall("second", "file_write", {"path": "rejected.txt", "content": "no"})
        else:
            messages = [message for message in history if message.get("role") == "tool"]
            assert len(messages) == 2
            assert messages[1]["content"] == "Blocked: keep it unchanged"
            yield "Completed approved edits."

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", model)
    await generation_routes._run_model("local", generation, profile, parent_agent=agent,
                                       granted_scopes=frozenset({"shell:read", "shell:write"}))
    pending = store.pending_action("local", generation.run_id)
    assert len(pending["payload"]["action_requests"]) == 2
    assert not (root / "old.txt").exists()
    app = Starlette(routes=generation_routes.generation_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/agents/chat/resume", json={
            "conversationId": generation.conversation_id, "actionId": pending["actionId"],
            "decisions": [{"tool_call_id": "first", "decision": "edit",
                           "editedArguments": {"path": "reviewed.txt", "content": "approved"}},
                          {"tool_call_id": "second", "decision": "reject", "reason": "keep it unchanged"}],
        })
        assert response.status_code == 200, response.text
        await _wait_tasks()
    assert (root / "reviewed.txt").read_text() == "approved"
    assert not (root / "old.txt").exists() and not (root / "rejected.txt").exists()
    assert store.latest("local", generation.conversation_id).status == "complete"
    assert store.approved_review("local", generation.run_id) is None
    final = store.events("local", generation.run_id)[-1][1]["responseMessage"]["text"]
    assert final == "Checking with you first.Completed approved edits."


@pytest.mark.asyncio
async def test_completed_native_call_is_not_reexecuted_after_node_checkpoint_restart(runtime, monkeypatch):
    _, database, store, profile = runtime
    generation, _ = store.begin("local", {"text": "read"})
    count = 0
    texts = []

    async def model(profile, history, **kwargs):
        if history[-1].get("role") != "tool":
            yield ModelToolCall("once", "file_read", {"path": "input.txt"})
        else:
            yield "done"

    async def text_model(*args, **kwargs):
        yield "unused"

    async def execute(*args, **kwargs):
        nonlocal count
        count += 1
        return "native result"

    async def emit(text):
        texts.append(text)

    from local_shell_mcp.webui import lsm_tool_registry
    monkeypatch.setattr(lsm_tool_registry, "call_tool", execute)
    runner = AgentRunner("local", generation, database, store, scopes={"shell:read", "shell:write"},
                         grant_expires=None, stream_tools=model, stream_text=text_model, on_text=emit, profile=profile)
    original_save = runner._save

    async def crash_after_tools(state, calls):
        if not calls and state.messages[-1].get("role") == "tool":
            raise OSError("process stopped after result write")
        await original_save(state, calls)

    runner._save = crash_after_tools
    with pytest.raises(OSError, match="process stopped"):
        await runner.run(store.history("local", generation.conversation_id))
    assert count == 1
    restarted = AgentRunner("local", generation, database, store, scopes={"shell:read", "shell:write"},
                            grant_expires=None, stream_tools=model, stream_text=text_model, on_text=emit, profile=profile)
    messages = await restarted.run([])
    assert count == 1 and messages[-1]["content"] == "done"
    assert texts == ["done"]


@pytest.mark.asyncio
async def test_suspended_question_uses_checkpoint_and_same_tool_id_after_new_runner(runtime):
    _, database, store, profile = runtime
    generation, _ = store.begin("local", {"text": "ask"})
    text = []

    async def model(profile, history, **kwargs):
        if history[-1].get("role") == "tool":
            assert history[-1]["tool_call_id"] == "question"
            yield "answer received"
        else:
            yield ModelToolCall("question", "ask_user_question", {"questions": [{"id": "format", "question": "Which format?"}]})

    async def emit(chunk):
        text.append(chunk)

    arguments = dict(scopes=set(), grant_expires=None, stream_tools=model, stream_text=model,
                     on_text=emit, profile=profile, ask_user_enabled=True)
    first = AgentRunner("local", generation, database, store, **arguments)
    with pytest.raises(AgentSuspended):
        await first.run(store.history("local", generation.conversation_id))
    pending = store.pending_action("local", generation.run_id)
    _, history, _ = store.answer_question("local", generation.run_id, pending["actionId"],
                                          {"answers": {"format": "Markdown"}})
    second = AgentRunner("local", generation, database, store, resume_history=history, **arguments)
    await second.run(history)
    assert text == ["answer received"]


@pytest.mark.asyncio
async def test_unknown_unselected_tool_and_expired_grant_never_dispatch(runtime):
    _, database, store, profile = runtime
    generation, _ = store.begin("local", {"text": "safe"})

    async def model(profile_arg, messages, **kwargs):
        if not any(m.get("role") == "tool" for m in messages):
            yield ModelToolCall("wrong", "run_shell", {"command": "touch never"})
        else:
            yield "The tool was unavailable; nothing was executed."

    async def emit(text):
        pass

    agent = {"id": "agent_test", "tools": []}
    runner = AgentRunner("local", generation, database, store, scopes={"shell:read", "shell:write", "shell:execute"},
                         grant_expires=None, stream_tools=model, stream_text=model, on_text=emit, profile=profile, agent=agent)
    messages = await runner.run(store.history("local", generation.conversation_id))
    # A stale/unadvertised tool call is a recoverable model-visible failure,
    # not a fatal generation error.
    tool_message = next(m for m in messages if m.get("role") == "tool")
    assert tool_message["tool_call_id"] == "wrong"
    assert tool_message["content"].startswith("Tool failed (ToolNotEnabled)")
    assert "run_shell" in tool_message["content"]
    # The model gets one more turn to recover from the failure.
    assert messages[-1]["role"] == "assistant"
    assert not (get_settings().workspace_root / "never").exists()
    expired = AgentRunner("local", generation, database, store, scopes=set(), grant_expires=1,
                          stream_tools=model, stream_text=model, on_text=emit, profile=profile)
    with pytest.raises(RuntimeSafetyError, match="expired"):
        await expired.run([])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ask_user_question", "mcp_tool_call", "subagent", "delegate_agent"])
async def test_model_cannot_pause_or_execute_an_unselected_optional_tool(runtime, name):
    _, database, store, profile = runtime
    generation, _ = store.begin("local", {"text": "safe"})
    _repo().save_setting("local", "endpoints", {"agents": {"toolApproval": {"enabled": True}}})

    async def model(profile_arg, messages, **kwargs):
        if not any(m.get("role") == "tool" for m in messages):
            yield ModelToolCall("unselected", name, {"question": "Do it?"})
        else:
            yield "The optional tool was not available; continuing without it."

    async def emit(text):
        pass

    runner = AgentRunner("local", generation, database, store, scopes={"shell:read", "shell:write"},
                         grant_expires=None, stream_tools=model, stream_text=model, on_text=emit, profile=profile,
                         agent={"id": "agent_test", "tools": []})
    messages = await runner.run(store.history("local", generation.conversation_id))
    tool_message = next(m for m in messages if m.get("role") == "tool")
    assert tool_message["content"].startswith("Tool failed (ToolNotEnabled)")
    # An unadvertised optional tool must neither pause for approval nor run.
    assert store.pending_action("local", generation.run_id) is None
    assert len([m for m in messages if m.get("role") == "tool"]) == 1


@pytest.mark.asyncio
async def test_completed_model_checkpoint_never_invokes_provider_again(runtime):
    _, database, store, profile = runtime
    generation, _ = store.begin("local", {"text": "finish"})
    calls = []
    text = []

    async def model(*args, **kwargs):
        calls.append(True)
        yield "completed response"

    async def emit(chunk):
        text.append(chunk)

    options = dict(scopes=set(), grant_expires=None, stream_tools=model, stream_text=model,
                   on_text=emit, profile=profile)
    first = AgentRunner("local", generation, database, store, **options)
    await first.run(store.history("local", generation.conversation_id))
    reopened = AgentRunner("local", generation, database, store, **options)
    await reopened.run([])
    assert calls == [True] and text == ["completed response"]
    assert reopened.partial_text == "completed response"


@pytest.mark.asyncio
async def test_auth_none_uses_native_scope_catalog_for_start_and_resume(runtime, monkeypatch):
    _, _, store, _ = runtime
    from local_shell_mcp.oauth import ALL_OAUTH_SCOPES
    from local_shell_mcp.webui.lsm_tool_registry import available_tools

    captured = []

    async def capture(*args, **kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(generation_routes, "_start_task", capture)
    app = Starlette(routes=generation_routes.generation_routes())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/agents/chat", json={"text": "scope check"})
        assert response.status_code == 202
        cid = response.json()["conversationId"]
        assert captured[-1]["granted_scopes"] == frozenset(ALL_OAUTH_SCOPES)
        names = {tool["function"]["name"] for tool in available_tools(
            "local", cid, scopes=set(captured[-1]["granted_scopes"]),
        )}
        assert {"browser_session", "browser_snapshot", "link_list", "link_create"} <= names
        generation = store.latest("local", cid)
        pending = {"actionId": "scope-answer", "payload": {"type": "ask_user_question", "tool_call_id": "scope",
                   "questions": [{"id": "choice", "question": "Continue?"}]}}
        history = [{"role": "assistant", "tool_calls": [{"id": "scope", "type": "function",
                    "function": {"name": "ask_user_question", "arguments": "{}"}}]}]
        assert store.pause_for_question("local", generation.run_id, pending, history, "")
        response = await client.post("/api/agents/chat/resume", json={
            "conversationId": cid, "actionId": "scope-answer", "answers": {"choice": "yes"},
        })
        assert response.status_code == 200, response.text
        assert captured[-1]["granted_scopes"] == frozenset(ALL_OAUTH_SCOPES)


def test_oauth_grant_is_never_expanded_to_controller_scopes(runtime, monkeypatch):
    from types import SimpleNamespace

    from starlette.requests import Request

    from local_shell_mcp import settings

    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(auth_mode="oauth"))
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {
        "principal": SimpleNamespace(claims={"scope": "shell:read", "exp": 123}),
    }})
    assert generation_routes._request_grant(request) == ({"shell:read"}, 123)
    missing = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {}})
    assert generation_routes._request_grant(missing) == (set(), None)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [70000, 500000])
@pytest.mark.parametrize("reviewed", [False, True])
async def test_native_result_remains_lossless_while_model_uses_source_ingestion_limit(runtime, monkeypatch, size, reviewed):
    import json

    from local_shell_mcp.webui.approval_runtime import truncate_approval_result

    root, database, store, profile = runtime
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_FILE_READ_BYTES", "1000000")
    get_settings.cache_clear()
    payload = "head:" + "x" * size + ":tail"
    (root / "native-large.txt").write_text(payload, encoding="utf-8")
    generation, _ = store.begin("local", {"text": "Read the native result"})
    received = []

    async def model(profile, history, **kwargs):
        if history[-1].get("role") != "tool":
            yield ModelToolCall("large", "file_read", {"path": "native-large.txt"})
        else:
            received.append(history[-1]["content"])
            yield "done"

    async def emit(text):
        pass

    runner = AgentRunner("local", generation, database, store, scopes={"shell:read"},
                         grant_expires=None, stream_tools=model, stream_text=model,
                         on_text=emit, profile=profile)
    if reviewed:
        _repo().save_setting("local", "endpoints", {"agents": {"toolApproval": {"enabled": True, "ask": ["file_read"]}}})
        with pytest.raises(AgentSuspended):
            await runner.run(store.history("local", generation.conversation_id))
        pending = store.pending_action("local", generation.run_id)
        _, history, partial, batch = store.claim_approval("local", generation.run_id, pending["actionId"],
            [{"tool_call_id": "large", "decision": "approve"}])
        runner = AgentRunner("local", generation, database, store, scopes={"shell:read"},
                             grant_expires=None, stream_tools=model, stream_text=model,
                             on_text=emit, profile=profile, approved_batch=batch, resume_history=history,
                             resume_namespace="", partial_text=partial)
        await runner.run(history)
    else:
        await runner.run(store.history("local", generation.conversation_id))
    raw = next(iter(runner.cache.values()))["output"]
    assert json.loads(raw)["data"]["content"] == payload
    assert received == [raw]  # checkpoint/continuation must retain raw output
    from local_shell_mcp.webui.mcp_projection import openai_wire_messages
    wire = openai_wire_messages([{"role": "tool", "tool_call_id": "large", "content": raw}])
    assert wire[0]["content"] == truncate_approval_result(raw, 400000)
    if size >= 400000:
        assert "truncated:" in wire[0]["content"] and ":tail" in wire[0]["content"]
    saved = list(runner.saver.list(runner.config))
    assert any(write[2].get("content") == raw for checkpoint in saved
               for write in checkpoint["pendingWrites"] if isinstance(write[2], dict))


@pytest.mark.asyncio
async def test_explicit_question_approval_is_a_separate_interrupt_before_asking(runtime):
    """Original policy exemption is overridden by an exact ask entry."""
    _, database, store, profile = runtime
    agent = AgentRepository(database).create("local", {
        "name": "Questioner", "provider": "openAI", "model": "test", "tools": ["ask_user_question"],
    })
    _repo().save_setting("local", "endpoints", {"agents": {"toolApproval": {
        "enabled": True, "ask": ["ask_user_question"],
    }}})
    generation, _ = store.begin("local", {"text": "Choose an output format"}, agent)
    call_count = 0

    async def model(profile, history, **kwargs):
        nonlocal call_count
        call_count += 1
        if not any(message.get("role") == "tool" for message in history):
            yield ModelToolCall("ask-one", "ask_user_question", {"question": "Which format?"})
        else:
            assert history[-1]["tool_call_id"] == "ask-one"
            assert json.loads(history[-1]["content"]) == {"answer": "markdown"}
            yield "Answer acknowledged."

    async def emit(text):
        pass

    opts = dict(scopes=set(), grant_expires=None, stream_tools=model, stream_text=model,
                on_text=emit, agent=agent, profile=profile, ask_user_enabled=True)
    with pytest.raises(AgentSuspended):
        await AgentRunner("local", generation, database, store, **opts).run(
            store.history("local", generation.conversation_id))
    approval = store.pending_action("local", generation.run_id)
    assert approval["payload"]["type"] == "tool_approval"
    assert approval["payload"]["action_requests"][0]["tool_call_id"] == "ask-one"
    _, history, text, batch = store.claim_approval("local", generation.run_id, approval["actionId"],
                                                   [{"tool_call_id": "ask-one", "decision": "approve"}])
    with pytest.raises(AgentSuspended):
        await AgentRunner("local", generation, database, store, **opts,
                          resume_history=history, partial_text=text, approved_batch=batch).run(history)
    question = store.pending_action("local", generation.run_id)
    assert question["actionId"] != approval["actionId"]
    assert question["payload"]["type"] == "ask_user_question"
    assert question["payload"]["tool_call_id"] == "ask-one"
    assert store.approved_review("local", generation.run_id) is None
    _, answered_history, _ = store.answer_question("local", generation.run_id, question["actionId"],
                                                    {"answer": "markdown"})
    await AgentRunner("local", generation, database, store, **opts,
                      resume_history=answered_history).run(answered_history)
    assert call_count == 2


@pytest.mark.asyncio
async def test_explicit_question_deny_returns_blocked_tool_without_asking(runtime):
    _, database, store, profile = runtime
    agent = AgentRepository(database).create("local", {
        "name": "Questioner", "provider": "openAI", "model": "test", "tools": ["ask_user_question"],
    })
    _repo().save_setting("local", "endpoints", {"agents": {"toolApproval": {
        "enabled": True, "deny": ["ask_user_question"], "reason": "Questions disabled",
    }}})
    generation, _ = store.begin("local", {"text": "Question"}, agent)

    async def model(profile, history, **kwargs):
        if not any(message.get("role") == "tool" for message in history):
            yield ModelToolCall("denied-one", "ask_user_question", {"question": "Which format?"})
        else:
            assert history[-1]["content"] == "Blocked: Questions disabled"
            yield "Question skipped."

    async def emit(text):
        pass

    runner = AgentRunner("local", generation, database, store, scopes=set(), grant_expires=None,
                         stream_tools=model, stream_text=model, on_text=emit,
                         agent=agent, profile=profile, ask_user_enabled=True)
    result = await runner.run(store.history("local", generation.conversation_id))
    assert result[-1]["content"] == "Question skipped."
    assert store.pending_action("local", generation.run_id) is None


async def test_agent_action_from_saved_browser_schema_through_real_http_and_model(runtime, monkeypatch):
    """Browser-saved OpenAPI tool reaches the existing AgentRunner without LSM tool duplication."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from local_shell_mcp.webui.action_spec import normalize_action_tool_name, tool_name
    from local_shell_mcp.webui.actions import ActionRepository

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = json.dumps({
                "path": self.path,
                "authorized": self.headers.get("Authorization") == "Bearer private-test-token",
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("LSM_ACTION_ALLOWED_ADDRESSES", f"127.0.0.1:{server.server_port}")
    try:
        _, database, store, profile = runtime
        url = f"http://127.0.0.1:{server.server_port}"
        agent = AgentRepository(database).create("local", {
            "name": "Action Agent", "provider": "openAI", "model": "test",
        })
        spec = {
            "openapi": "3.0.0", "servers": [{"url": url}], "paths": {
                "/echo/{id}": {"get": {
                    "operationId": "fetchItem", "description": "Lookup item",
                    "parameters": [
                        {"name": "id", "in": "path", "required": True,
                         "schema": {"type": "string"}},
                    ],
                }},
            },
        }
        agent, action = ActionRepository(database).save("local", agent["id"], {
            "functions": [{"type": "function", "function": {"name": "fetchItem"}}],
            "metadata": {"domain": url, "raw_spec": json.dumps(spec),
                         "auth": {"type": "service_http", "authorization_type": "bearer"},
                         "api_key": "private-test-token"},
        })
        tool = normalize_action_tool_name(tool_name("fetchItem", url))
        assert tool in [x["function"]["name"] for x in ActionRepository(database).tool_schemas("local", agent)]
        assert "private-test-token" not in json.dumps(agent)

        generation, _ = store.begin("local", {"text": "look up the record"}, agent)
        results = []

        async def emit(text):
            results.append(text)

        async def model(_profile, history, *, tools, **kwargs):
            advertised = {item["function"]["name"] for item in tools}
            last_user = next((m.get("content") for m in reversed(history) if m.get("role") == "user"), "")
            excluded = last_user == "unselected test"
            if excluded:
                # The per-run exclusion narrows this generation's tool set.
                assert tool not in advertised
            else:
                assert tool in advertised
            assert "private-test-token" not in json.dumps(tools)
            if history[-1]["role"] == "tool":
                if excluded:
                    assert history[-1]["content"].startswith("Tool failed (ToolNotEnabled)")
                    yield "The excluded action was not available."
                else:
                    response = json.loads(history[-1]["content"])
                    assert response == {"path": "/echo/123", "authorized": True}
                    yield "Action completed."
            else:
                yield ModelToolCall("actual-action", tool, {"id": "123"})

        runner = AgentRunner("local", generation, database, store,
                             scopes=set(), grant_expires=None, stream_tools=model,
                             stream_text=model, on_text=emit, agent=agent, profile=profile)
        completed = await runner.run(store.history("local", generation.conversation_id))
        assert completed[-1]["content"] == "Action completed."
        assert results == ["Action completed."]
        events = json.dumps([event for _, event in store.events("local", generation.run_id)])
        assert "actual-action" in events
        assert "private-test-token" not in events

        # Tool selection is not a blanket grant. A per-run exclusion must prevent execution.
        generation2, _ = store.begin("local", {"text": "unselected test"}, agent)
        denied_runner = AgentRunner("local", generation2, database, store, scopes=set(),
                                    grant_expires=None, stream_tools=model, stream_text=model,
                                    on_text=emit, agent=agent, profile=profile, selected_tools=[])
        denied = await denied_runner.run(store.history("local", generation2.conversation_id))
        denied_tool = next(m for m in denied if m.get("role") == "tool")
        assert denied_tool["content"].startswith("Tool failed (ToolNotEnabled)")
        # The excluded tool must never be executed; the completed step is the
        # recoverable ToolNotEnabled failure, not a real invocation.
        completed_events = [e for _, e in store.events("local", generation2.run_id)
                            if e.get("event") == "on_run_step_completed"]
        failing = [e for e in completed_events
                   if e.get("data", {}).get("result", {}).get("tool_call", {}).get("name") == tool]
        assert failing and all(
            str(e["data"]["result"]["tool_call"].get("output", "")).startswith("Tool failed (ToolNotEnabled)")
            or e["data"]["result"]["tool_call"].get("executed") is False
            for e in failing
        )
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


@pytest.mark.asyncio
async def test_oauth_action_prompt_callback_resumes_same_agent_tool_call(runtime, monkeypatch):
    """Original React ToolCall auth payload -> bind -> callback -> model tool continuation."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    from local_shell_mcp.webui import action_oauth, action_routes
    from local_shell_mcp.webui.action_spec import normalize_action_tool_name, tool_name
    from local_shell_mcp.webui.actions import ActionRepository
    from local_shell_mcp.webui.agent_routes import agent_routes

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = json.dumps({"authorized": self.headers.get("Authorization") == "Bearer FROM-IDP"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("LSM_ACTION_ALLOWED_ADDRESSES", f"127.0.0.1:{server.server_port}")
        monkeypatch.setenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL", "https://chat.example.org")
        get_settings.cache_clear()
        _, database, store, profile = runtime
        url = f"http://127.0.0.1:{server.server_port}"
        agent = AgentRepository(database).create("local", {
            "provider": "openAI", "model": "test", "name": "OAuth Agent",
        })
        spec = {"openapi": "3.0.0", "servers": [{"url": url}], "paths": {
            "/read": {"get": {"operationId": "readData", "responses": {"200": {"description": "OK"}}}},
        }}
        agent, action = ActionRepository(database).save("local", agent["id"], {
            "metadata": {"domain": url, "raw_spec": json.dumps(spec), "auth": {
                "type": "oauth", "authorization_url": "https://id.example.org/authorize",
                "client_url": "https://id.example.org/token", "scope": "read",
                "token_exchange_method": "default_post"},
                "oauth_client_id": "PUBLIC-ID", "oauth_client_secret": "PRIVATE-IDP-SECRET"},
            "functions": [{"type": "function", "function": {"name": "readData"}}],
        })
        tool = normalize_action_tool_name(tool_name("readData", url))
        _repo().save_setting("local", "user.preferences", {"conversationTitleMode": "off"})
        generation, _ = store.begin("local", {"text": "use the OAuth action"}, agent)
        results = []

        async def model(_profile, history, *, tools, **kwargs):
            assert tool in {item["function"]["name"] for item in tools}
            assert "PRIVATE-IDP-SECRET" not in json.dumps(tools)
            if history[-1].get("role") == "tool":
                assert json.loads(history[-1]["content"])["authorized"] is True
                results.append(history[-1]["content"])
                yield "Done."
            else:
                yield ModelToolCall("action-call-1", tool, {})

        async def emit(value):
            results.append(value)

        async def token_exchange(url, payload, creds, method):
            assert payload["code"] == "idp-code"
            assert creds["oauth_client_secret"] == "PRIVATE-IDP-SECRET"
            return {"access_token": "FROM-IDP", "refresh_token": "KEEP-PRIVATE", "expires_in": 1000}

        monkeypatch.setattr(action_oauth, "_exchange", token_exchange)
        monkeypatch.setattr(action_routes, "_repository", lambda: ActionRepository(database))
        monkeypatch.setattr(generation_routes, "stream_model_with_tools", model)
        runner = AgentRunner("local", generation, database, store, scopes=set(), grant_expires=None,
                             stream_tools=model, stream_text=model, on_text=emit, profile=profile, agent=agent)
        execution = asyncio.create_task(runner.run(store.history("local", generation.conversation_id)))
        try:
            prompt = None
            for _ in poll_until_deadline():
                await asyncio.sleep(.05)
                for _, item in store.events("local", generation.run_id):
                    if item.get("event") == "on_run_step_delta" and item.get("data", {}).get("delta", {}).get("auth"):
                        prompt = item
                        break
                if prompt:
                    break
            assert prompt is not None, "Agent never emitted original React auth prompt"
            auth_url = prompt["data"]["delta"]["auth"]
            oauth_params = parse_qs(urlsplit(auth_url).query)
            assert prompt["data"]["delta"]["tool_calls"][0]["id"] == "action-call-1"
            assert oauth_params["redirect_uri"] == [
                f"https://chat.example.org/api/actions/{action['action_id']}/oauth/callback"]
            app = Starlette(routes=agent_routes())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="https://chat.example.org") as client:
                path = f"/api/actions/{action['action_id']}/oauth"
                bound = await client.post(path + "/bind")
                assert bound.status_code == 200, bound.text
                callback = await client.get(path + "/callback", params={
                    "state": oauth_params["state"][0], "code": "idp-code"})
                assert callback.status_code == 302
                assert callback.headers["location"].startswith("/oauth/success")
            with pytest.raises(AgentSuspended):
                await asyncio.wait_for(execution, timeout=5)
            # OAuth is a durable human interrupt, not a running ten-minute
            # Python poll. The callback reclaims the checkpoint with a fresh
            # LSM grant and must not invoke the model a second time.
            tasks = list(generation_routes._TASKS.values())
            assert len(tasks) == 1
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=60)
            assert store.latest("local", generation.conversation_id).status == "complete"
            history = [event for _, event in store.events("local", generation.run_id)]
            assert history[-1]["responseMessage"]["text"] == "Done."
            assert json.loads(results[0])["authorized"] is True
            event_text = json.dumps(store.events("local", generation.run_id))
            for secret in ("PRIVATE-IDP-SECRET", "FROM-IDP", "KEEP-PRIVATE"):
                assert secret not in event_text
                assert secret not in json.dumps(history)
            assert any(item.get("event") == "on_run_step_completed" for _, item in store.events("local", generation.run_id))
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
    finally:
        server.shutdown()
        thread.join(timeout=1)
        server.server_close()
        get_settings.cache_clear()

@pytest.mark.asyncio
async def test_native_web_search_default_on_and_explicit_chat_opt_out(runtime, monkeypatch):
    """A real model tool call reaches the native search host, and off hides both tools."""
    from local_shell_mcp.webui import web_research

    _, database, store, profile = runtime
    generation, _ = store.begin("local", {"text": "Find a diffusion paper"})
    assert generation.web_search_enabled is True
    seen = []

    async def fake_search(query):
        seen.append(query)
        return {"query": query, "results": [{"title": "Paper", "url": "https://arxiv.org/abs/2502.09992",
                                            "snippet": "Diffusion"}]}

    async def model(profile, history, **kwargs):
        names = {tool["function"]["name"] for tool in kwargs["tools"]}
        assert {"web_search", "web_fetch"} <= names
        if not any(message.get("role") == "tool" for message in history):
            yield ModelToolCall("search-1", "web_search", {"query": "diffusion language models"})
        else:
            assert "arxiv.org" in history[-1]["content"]
            yield "Found the paper."

    monkeypatch.setattr(web_research, "web_search", fake_search)
    monkeypatch.setattr(generation_routes, "stream_model_with_tools", model)
    await generation_routes._run_model("local", generation, profile, granted_scopes=frozenset())
    assert seen == ["diffusion language models"]
    assert store.latest("local", generation.conversation_id).status == "complete"

    disabled, _ = store.begin("local", {
        "text": "No search please", "ephemeralAgent": {"web_search": False},
    })
    assert disabled.web_search_enabled is False
    restarted = store.get("local", disabled.run_id)
    assert restarted.web_search_enabled is False
    runner = AgentRunner("local", restarted, database, store, scopes=set(), grant_expires=None,
                         stream_tools=model, stream_text=model, on_text=lambda text: None,
                         profile=profile, web_search_enabled=restarted.web_search_enabled)
    available = {tool["function"]["name"] for tool in runner._context(None).tools}
    assert not ({"web_search", "web_fetch"} & available)


@pytest.mark.asyncio
async def test_controller_sleep_available_to_restricted_agent_and_resumes(runtime, monkeypatch):
    _, database, store, profile = runtime
    agent = AgentRepository(database).create("local", {
        "name": "Polling bot", "provider": "openAI", "model": "test", "tools": [],
    })
    generation, _ = store.begin("local", {"text": "wait briefly"}, agent)
    requests = []

    async def model(profile, history, **kwargs):
        requests.append(history)
        names = {tool["function"]["name"] for tool in kwargs["tools"]}
        assert "sleep" in names
        if len(requests) == 1:
            yield ModelToolCall("wait", "sleep", {"seconds": 0.01})
        else:
            assert json.loads(history[-1]["content"])["slept_seconds"] >= 0.009
            yield "Ready."

    monkeypatch.setattr(generation_routes, "stream_model_with_tools", model)
    await generation_routes._run_model("local", generation, profile, parent_agent=agent,
                                       granted_scopes=frozenset())
    assert len(requests) == 2
    assert store.latest("local", generation.conversation_id).status == "complete"
    events = [event for _, event in store.events("local", generation.run_id)]
    dispatched = [e for e in events if e.get("event") == "on_tool_calls_dispatched"]
    assert dispatched[0]["data"]["toolCalls"][0]["name"] == "sleep"
    assert any(e.get("event") == "on_run_step_closed" for e in events)


def test_runner_binds_model_session(runtime):
    _, database, store, profile = runtime
    job, _ = store.begin("local", {"text": "Hi", "provider": "openai", "model": "test"})
    async def emit(*args):
        pass

    runner = AgentRunner("local", job, database, store, scopes=set(),
                         grant_expires=None, stream_tools=emit, stream_text=emit,
                         on_text=emit, profile=profile)
    context = runner._context(None, profile=profile)
    assert context.profile.session_id == job.conversation_id
