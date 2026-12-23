"""A model switch stores absent identifiers, not JSON nulls."""

from __future__ import annotations

from pathlib import Path

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui.storage import WorkspaceRepository


def test_update_conversation_clears_ids_without_storing_nulls(tmp_path: Path) -> None:
    repo = WorkspaceRepository(SQLiteDatabase(tmp_path / ".local-shell-mcp"))
    convo = repo.create_conversation("alice", {
        "endpoint": "agents",
        "model": "agent-model",
        "agent_id": "agent-1",
        "assistant_id": "assistant-1",
    })
    cid = convo["conversationId"]
    assert convo["agent_id"] == "agent-1"

    switched = repo.update_conversation("alice", cid, {
        "endpoint": "Opencode",
        "model": "deepseek-v4-pro",
        "agent_id": None,
        "assistant_id": None,
        "spec": None,
        "modelLabel": None,
    })

    assert switched is not None
    assert switched["model"] == "deepseek-v4-pro"
    assert switched["endpoint"] == "Opencode"
    assert "agent_id" not in switched
    assert "assistant_id" not in switched
    with repo.database.connect() as db:
        raw = db.execute("SELECT agent_id, metadata FROM conversations WHERE id=?", (cid,)).fetchone()
    assert raw["agent_id"] is None
    assert '"agent_id"' not in raw["metadata"]
    assert '"assistant_id"' not in raw["metadata"]


def test_existing_null_ids_read_as_absent(tmp_path: Path) -> None:
    repo = WorkspaceRepository(SQLiteDatabase(tmp_path / ".local-shell-mcp"))
    cid = repo.create_conversation("alice", {"endpoint": "Opencode", "model": "model-1"})["conversationId"]
    with repo.database.connect() as db:
        db.execute(
            "UPDATE conversations SET metadata=? WHERE id=?",
            ('{"assistant_id":null,"spec":null,"iconURL":null,"modelLabel":null}', cid),
        )

    loaded = repo.conversation("alice", cid)
    assert loaded is not None
    assert "assistant_id" not in loaded
