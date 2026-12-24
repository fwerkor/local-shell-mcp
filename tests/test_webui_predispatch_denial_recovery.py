"""Pre-dispatch policy denials stay recoverable; run-level revocation stays fatal.

Regression coverage for an InteSchool maintenance run that a delegated child
aborted with ``RuntimeSafetyError``: the child touched a machine outside the
Agent's ACL, a decision made *before* any native RPC, yet the denial killed the
whole conversation instead of returning a tool result.
"""
from __future__ import annotations

import pytest

from local_shell_mcp.settings import get_settings
from local_shell_mcp.webui import agent_runner
from local_shell_mcp.webui import durable_tasks as durable
from local_shell_mcp.webui import lsm_tool_registry as registry
from local_shell_mcp.webui.agent_runner import AgentRunner
from local_shell_mcp.webui.agent_runtime import RuntimeSafetyError
from local_shell_mcp.webui.agents import AgentRepository
from local_shell_mcp.webui.generations import GenerationStore
from local_shell_mcp.webui.machine_permissions import RunAuthorizationRevoked
from local_shell_mcp.webui.providers import ModelToolCall, ProviderConfig
from local_shell_mcp.webui.routes import _repo

SCOPES = {"shell:read", "shell:write", "shell:execute", "remote:use"}


async def discard(_text):
    return None


@pytest.fixture
def denied_machine(tmp_path, monkeypatch):
    """An Agent whose ACL omits `worker1`; `local` stays writable."""
    monkeypatch.setattr(
        "local_shell_mcp.webui.machine_permissions._registered_defaults",
        lambda: {"local": "write", "worker1": "write"},
    )
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "true")
    get_settings.cache_clear()
    registry._registry_for_state.cache_clear()
    repo = _repo()
    cid = repo.create_conversation("local", {"title": "Denied machine"})["conversationId"]
    repo.save_setting("local", "agent.machine_policy.conversation." + cid,
                      {"local": "write", "worker1": "write"})
    agents = AgentRepository(repo.database)
    agent = agents.create("local", {
        "name": "Scoped", "provider": "openAI", "model": "test",
        "machine_permissions": {"local": "write"},
        "machine_default_permission": "none",
        "subagents": {"enabled": True, "allowSelf": True},
    })
    yield repo, cid, agents, agent
    registry._registry_for_state.cache_clear()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_agent_machine_acl_denial_is_a_tool_result_not_a_run_failure(denied_machine, monkeypatch):
    """The reported crash: an ACL denial must never terminate the generation."""
    repo, cid, _, agent = denied_machine
    dispatched = []

    async def invoke(*args, **kwargs):
        dispatched.append(args)
        return '{"ok": true}'

    monkeypatch.setattr(registry, "_invoke_registered", invoke)

    with pytest.raises(registry.ToolPermissionDenied) as denial:
        await registry.call_tool(
            "local", cid, ModelToolCall("denied", "run_shell", {"machine": "worker1", "command": "true"}),
            granted_scopes=SCOPES, agent_id=agent["id"],
        )
    assert "worker1" in str(denial.value)
    assert "No operation was dispatched" in str(denial.value)
    # Nothing reached a native executor.
    assert dispatched == []


@pytest.mark.asyncio
async def test_denied_durable_creation_leaves_no_reservation_to_reconcile(denied_machine, monkeypatch):
    """A refused creation must not strand a lease the reconciler would chase."""
    repo, cid, _, agent = denied_machine
    with repo.database.connect() as db:
        db.execute("INSERT INTO runs(id,conversation_id,status,state,created_at,updated_at) "
                   "VALUES('run-denied',?,'running','{}',1,1)", (cid,))

    async def unexpected(*args, **kwargs):
        pytest.fail("A denied durable creation must never dispatch")

    monkeypatch.setattr(registry, "_invoke_registered", unexpected)

    with pytest.raises(registry.ToolPermissionDenied):
        await registry.call_tool(
            "local", cid, ModelToolCall("denied-job", "job_start", {"machine": "worker1", "command": "true"}),
            granted_scopes=SCOPES, run_id="run-denied", agent_id=agent["id"],
        )
    with repo.database.connect() as db:
        rows = db.execute("SELECT COUNT(*) FROM agent_durable_tasks").fetchone()[0]
    assert rows == 0


@pytest.mark.asyncio
async def test_replayed_reservation_survives_a_later_denial(denied_machine, monkeypatch):
    """A replay must not delete a lease that already owns a native task."""
    repo, cid, agents, agent = denied_machine
    with repo.database.connect() as db:
        db.execute("INSERT INTO runs(id,conversation_id,status,state,created_at,updated_at) "
                   "VALUES('run-replay',?,'running','{}',1,1)", (cid,))
    intent = durable.reserve("local", cid, "run-replay", "replayed", "job_start",
                             {"machine": "worker1", "command": "true"}, SCOPES, None,
                             agent_id=agent["id"])
    assert durable.bind(intent, {"job_id": "native-job"})
    with repo.database.connect() as db:
        db.execute("UPDATE agent_durable_tasks SET state='active' WHERE id=?", (intent.id,))

    with pytest.raises(registry.ToolPermissionDenied):
        await registry.call_tool(
            "local", cid, ModelToolCall("replayed", "job_start", {"machine": "worker1", "command": "true"}),
            granted_scopes=SCOPES, run_id="run-replay", agent_id=agent["id"],
        )
    with repo.database.connect() as db:
        row = db.execute("SELECT state,native_id FROM agent_durable_tasks WHERE id=?", (intent.id,)).fetchone()
    assert row["state"] == "active" and row["native_id"] == "native-job"


@pytest.mark.asyncio
async def test_run_level_revocation_still_stops_the_generation(denied_machine, monkeypatch):
    """Cancelling the run, or deleting its Agent, must still abort the run."""
    repo, cid, agents, agent = denied_machine

    async def invoke(*args, **kwargs):
        return '{"ok": true}'

    monkeypatch.setattr(registry, "_invoke_registered", invoke)

    with repo.database.connect() as db:
        db.execute("INSERT INTO runs(id,conversation_id,status,state,created_at,updated_at) "
                   "VALUES('run-cancelled',?,'running','{}',1,1)", (cid,))
    durable.cancel_run("local", "run-cancelled")
    with pytest.raises(RunAuthorizationRevoked, match="cancelled"):
        await registry.call_tool(
            "local", cid, ModelToolCall("cancelled", "file_read", {"path": "a.txt"}),
            granted_scopes=SCOPES, run_id="run-cancelled", agent_id=agent["id"],
        )

    agents.delete("local", agent["id"])
    with pytest.raises(RunAuthorizationRevoked, match="no longer exists"):
        await registry.call_tool(
            "local", cid, ModelToolCall("deleted", "file_read", {"path": "a.txt"}),
            granted_scopes=SCOPES, agent_id=agent["id"],
        )


@pytest.mark.asyncio
async def test_delegated_child_denial_does_not_abort_the_parent_run(denied_machine, monkeypatch):
    """End to end: a child's ACL denial returns a tool result to the parent."""
    repo, cid, _, agent = denied_machine
    store = GenerationStore(repo.database)
    generation, _ = store.begin("local", {"text": "Maintain"}, agent)
    profile = ProviderConfig("openai", "test", "https://test.invalid", "")
    dispatched = []

    async def invoke(*args, **kwargs):
        dispatched.append(args)
        return '{"ok": true}'

    monkeypatch.setattr(registry, "_invoke_registered", invoke)
    # The delegated child resolves its own provider profile from the saved Agent.
    monkeypatch.setattr(agent_runner, "provider_config", lambda *args, **kwargs: profile)

    # One shared model serves both the parent and its delegated child.
    turns = iter([
        ("call", ModelToolCall("delegate", "subagent", {
            "description": "Touch the other machine", "subagent_type": "self",
        })),
        ("call", ModelToolCall("child-shell", "run_shell", {
            "machine": "worker1", "command": "true",
        })),
        ("text", "The child cannot reach that machine."),
        ("text", "Reported: the delegated task could not reach that machine."),
    ])

    async def model(passed_profile, messages, **kwargs):
        kind, payload = next(turns)
        if kind == "call":
            yield payload
            return
        tool_results = [m for m in messages if m.get("role") == "tool"]
        if payload.startswith("The child"):
            assert tool_results[-1]["tool_call_id"] == "child-shell"
            assert tool_results[-1]["content"].startswith("Blocked: ")
            assert "No operation was dispatched" in tool_results[-1]["content"]
        else:
            assert tool_results[-1]["tool_call_id"] == "delegate"
        yield payload

    runner = AgentRunner(
        "local", generation, repo.database, store, scopes=SCOPES, grant_expires=None,
        stream_tools=model, stream_text=model, on_text=discard, profile=profile, agent=agent,
    )
    messages = await runner.run(store.history("local", generation.conversation_id))
    assert messages[-1]["content"].startswith("Reported: the delegated task could not reach")
    assert store.latest("local", generation.conversation_id).status != "error"
    # The denied machine was never dispatched, on any attempt.
    assert dispatched == []


@pytest.mark.asyncio
async def test_native_denial_is_blocked_but_revocation_still_aborts(denied_machine, monkeypatch):
    """A policy denial is a tool result; a revoked grant still stops the run."""
    repo, cid, _, agent = denied_machine
    store = GenerationStore(repo.database)
    generation, _ = store.begin("local", {"text": "Maintain"}, agent)
    profile = ProviderConfig("openai", "test", "https://test.invalid", "")
    runner = AgentRunner(
        "local", generation, repo.database, store, scopes=SCOPES, grant_expires=None,
        stream_tools=None, stream_text=None, on_text=discard, profile=profile, agent=agent,
    )
    state = runner._context(agent, profile=profile)
    from local_shell_mcp.webui.agent_runtime import AgentLoopState

    loop_state = AgentLoopState(state, [])
    call = ModelToolCall("native", "run_shell", {"machine": "local", "command": "true"})

    async def denied(*args, **kwargs):
        raise registry.ToolPermissionDenied("Access to machine local is not granted. "
                                            "No operation was dispatched.")

    monkeypatch.setattr(registry, "call_tool", denied)
    result = await runner._invoke(call, loop_state)
    assert result.startswith("Blocked: ")
    assert "No operation was dispatched" in result

    async def revoked(*args, **kwargs):
        raise RunAuthorizationRevoked("Agent session authorization has expired")

    monkeypatch.setattr(registry, "call_tool", revoked)
    with pytest.raises(RuntimeSafetyError, match="expired"):
        await runner._invoke(call, loop_state)
