"""One durable SQLite database for controller state and the web workspace."""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import threading
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

DB_NAME = "lsm.sqlite3"
_LEGACY_CHUNK_BYTES = 1024 * 1024


_SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value BLOB NOT NULL,
    updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE TABLE IF NOT EXISTS state_append_chunks (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL REFERENCES state(key) ON DELETE CASCADE,
    value BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_state_append_chunks_key ON state_append_chunks(key,id);
CREATE TABLE IF NOT EXISTS state_append_lengths (
    key TEXT PRIMARY KEY REFERENCES state(key) ON DELETE CASCADE,
    total_size INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS legacy_imports (
    key TEXT PRIMARY KEY,
    source_mtime_ns INTEGER NOT NULL,
    source_size INTEGER NOT NULL,
    imported_digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
    agent_id TEXT,
    model TEXT,
    endpoint TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    unread_marker TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
-- Confirmed API consumption survives message edits and context compaction.
CREATE TABLE IF NOT EXISTS webui_conversation_usage (
    conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_known_input_tokens INTEGER NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    parent_id TEXT,
    role TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '{}',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at, id);
-- Server-only, immutable automatic context, initialized on first model use.
CREATE TABLE IF NOT EXISTS webui_prompt_snapshots (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY(conversation_id, kind, scope)
);
CREATE TABLE IF NOT EXISTS webui_manual_skill_contexts (
    message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    content TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations(owner, archived, updated_at DESC);
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner, updated_at DESC);
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    config TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE INDEX IF NOT EXISTS idx_agents_owner ON agents(owner, updated_at DESC);
CREATE TABLE IF NOT EXISTS action_records (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    metadata TEXT NOT NULL,
    credentials BLOB,
    version INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_action_agent ON action_records(owner,agent_id);
CREATE TABLE IF NOT EXISTS action_oauth_tokens (
    action_id TEXT NOT NULL REFERENCES action_records(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    kind TEXT NOT NULL,
    token BLOB NOT NULL,
    expires_at INTEGER,
    PRIMARY KEY (action_id,owner,kind)
);
CREATE TABLE IF NOT EXISTS action_oauth_flows (
    state_hash TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    action_id TEXT NOT NULL REFERENCES action_records(id) ON DELETE CASCADE,
    action_version INTEGER NOT NULL,
    run_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_action_oauth_flows_expiry ON action_oauth_flows(expires_at);
CREATE TABLE IF NOT EXISTS agent_versions (
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    PRIMARY KEY(agent_id,version)
);
CREATE TABLE IF NOT EXISTS web_login_tickets (
    hash TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    scopes TEXT NOT NULL,
    grant_until INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    renewable INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS web_sessions (
    hash TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    scopes TEXT NOT NULL,
    grant_until INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    renewable INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_web_sessions_expiry ON web_sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_web_tickets_expiry ON web_login_tickets(expires_at);
CREATE TABLE IF NOT EXISTS webui_message_bookmarks (
    owner TEXT NOT NULL,
    message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    PRIMARY KEY(owner,message_id)
);
CREATE INDEX IF NOT EXISTS idx_webui_message_bookmarks_owner
    ON webui_message_bookmarks(owner,created_at DESC,message_id);
CREATE TABLE IF NOT EXISTS webui_tags (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    tag TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,tag)
);
CREATE INDEX IF NOT EXISTS idx_webui_tags_owner ON webui_tags(owner,position);
CREATE TABLE IF NOT EXISTS webui_skills (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    record TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,name)
);
CREATE INDEX IF NOT EXISTS idx_webui_skills_owner ON webui_skills(owner,updated_at DESC);
CREATE TABLE IF NOT EXISTS webui_skill_folders (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    skill_id TEXT NOT NULL REFERENCES webui_skills(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(skill_id,path)
);
CREATE INDEX IF NOT EXISTS idx_webui_skill_folders_skill ON webui_skill_folders(skill_id,path);
CREATE TABLE IF NOT EXISTS webui_skill_files (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    skill_id TEXT NOT NULL REFERENCES webui_skills(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    data BLOB NOT NULL,
    mime TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(skill_id,path)
);
CREATE TABLE IF NOT EXISTS webui_schedules (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    request_id TEXT NOT NULL,
    config TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0,
    next_run INTEGER,
    run_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    consecutive_failure_count INTEGER NOT NULL DEFAULT 0,
    disabled_reason TEXT,
    last_run TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,request_id)
);
CREATE INDEX IF NOT EXISTS idx_webui_schedules_due ON webui_schedules(enabled,next_run);
CREATE TABLE IF NOT EXISTS webui_schedule_runs (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    schedule_id TEXT NOT NULL REFERENCES webui_schedules(id) ON DELETE CASCADE,
    due_at INTEGER NOT NULL,
    conversation_id TEXT,
    run_id TEXT,
    status TEXT NOT NULL DEFAULT 'claimed',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(schedule_id,due_at)
);
CREATE INDEX IF NOT EXISTS idx_webui_schedule_runs_schedule ON webui_schedule_runs(schedule_id,created_at DESC);
CREATE TABLE IF NOT EXISTS webui_memories (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    agent_id TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    token_count INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,agent_id,key)
);
CREATE INDEX IF NOT EXISTS idx_webui_memories_owner ON webui_memories(owner,updated_at DESC);
CREATE TABLE IF NOT EXISTS settings (
    owner TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY(owner, key)
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    agent_id TEXT,
    status TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    terminal_at INTEGER,
    events_compacted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS active_subagent_threads (
    owner TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    parent_run_id TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    updated_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER)),
    PRIMARY KEY(owner,thread_id)
);
CREATE INDEX IF NOT EXISTS idx_active_subagent_threads_parent
ON active_subagent_threads(parent_run_id,active);
CREATE TABLE IF NOT EXISTS generation_requests (
    owner TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    PRIMARY KEY(owner,client_request_id)
);
CREATE TABLE IF NOT EXISTS generation_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE INDEX IF NOT EXISTS idx_generation_events_run ON generation_events(run_id,seq);
CREATE INDEX IF NOT EXISTS idx_runs_conversation ON runs(conversation_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_response_message
    ON runs(json_extract(state,'$.responseMessageId'));
-- Detached subagent tasks are persisted at creation, before any child model/tool
-- execution. One task lease has one child generation and belongs to one trusted
-- owner + parent conversation; a thread can have multiple sequential leases.
CREATE TABLE IF NOT EXISTS subagent_threads (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    parent_conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    subagent_type TEXT NOT NULL,
    messages TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subagent_threads_parent ON
    subagent_threads(owner,parent_conversation_id,subagent_type);
CREATE TABLE IF NOT EXISTS subagent_tasks (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    parent_conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    parent_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    parent_agent_id TEXT NOT NULL,
    parent_tool_call_id TEXT NOT NULL,
    subagent_type TEXT NOT NULL,
    thread_id TEXT NOT NULL REFERENCES subagent_threads(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    agent_config TEXT NOT NULL,
    execution_options TEXT NOT NULL DEFAULT '{}',
    input TEXT NOT NULL,
    initial_messages TEXT NOT NULL,
    granted_scopes TEXT NOT NULL,
    grant_expires INTEGER,
    child_run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    child_conversation_id TEXT,
    child_registered INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('running','completed','error','cancelled')),
    result TEXT,
    error TEXT,
    result_claimed INTEGER NOT NULL DEFAULT 0,
    result_claim_key TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_until INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,parent_conversation_id,idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_subagent_tasks_scope ON
    subagent_tasks(owner,parent_conversation_id,created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_subagent_one_live_thread ON
    subagent_tasks(thread_id) WHERE status='running';
CREATE TABLE IF NOT EXISTS subagent_task_controls (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES subagent_tasks(id) ON DELETE CASCADE,
    invocation_key TEXT,
    action TEXT NOT NULL CHECK(action IN ('steer','queue','interrupt')),
    message TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('accepted','applied','rejected','failed')),
    boundary TEXT,
    reason TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subagent_controls_task ON
    subagent_task_controls(task_id,status,created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_subagent_control_invocation ON
    subagent_task_controls(task_id,invocation_key) WHERE invocation_key IS NOT NULL;
-- This is a durable reservation before poll/claim/control side effects.
-- A reserved-but-unconfirmed replay is fenced instead of reexecuted blindly.
CREATE TABLE IF NOT EXISTS subagent_task_invocations (
    owner TEXT NOT NULL,
    parent_conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    parent_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    parent_agent_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('reserved','completed')),
    result TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(owner,parent_conversation_id,parent_run_id,parent_agent_id,tool_call_id)
);
-- Original agent completion event, prepared in the same transaction as the
-- child task BEFORE its model starts. Source: subagentCompletionWakeup.ts.
CREATE TABLE IF NOT EXISTS subagent_wakeups (
    task_id TEXT PRIMARY KEY REFERENCES subagent_tasks(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    parent_conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    parent_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    parent_agent_id TEXT NOT NULL,
    envelope TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
       CHECK(status IN ('pending','dispatched','done','retired','dead')),
    run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    lease_owner TEXT,
    lease_until INTEGER,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER,
    failure_history TEXT NOT NULL DEFAULT '[]',
    requeue_count INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subagent_wakeups_pending ON
    subagent_wakeups(status,created_at);
-- Original LibreChat Agent Trigger source admission: separate API-key identity,
-- envelope idempotency, ordered SQLite lane and per-replica leased dispatch.
CREATE TABLE IF NOT EXISTS agent_event_source_keys (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    label TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    permissions TEXT NOT NULL,
    expires_at INTEGER,
    revoked_at INTEGER,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_event_keys_owner ON agent_event_source_keys(owner,created_at);
CREATE TABLE IF NOT EXISTS agent_event_bindings (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    source_key_id TEXT NOT NULL REFERENCES agent_event_source_keys(id) ON DELETE CASCADE,
    actor_id TEXT NOT NULL,
    parent_conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    parent_message_id TEXT NOT NULL,
    parent_agent_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL UNIQUE REFERENCES conversations(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_event_bindings_owner ON agent_event_bindings(owner,source_key_id);
CREATE TABLE IF NOT EXISTS agent_event_deliveries (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    owner TEXT NOT NULL,
    source_key_id TEXT NOT NULL REFERENCES agent_event_source_keys(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    envelope TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('fire','continue','steer')),
    ordering_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','leased','succeeded','dead')),
    run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at INTEGER NOT NULL,
    lease_owner TEXT,
    lease_until INTEGER,
    error_code TEXT,
    error_type TEXT,
    result TEXT,
    coalesce_key TEXT,
    coalesce_until INTEGER,
    batch_root_id TEXT,
    batch_count INTEGER NOT NULL DEFAULT 1,
    batch_bytes INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,source_key_id,id)
);
CREATE INDEX IF NOT EXISTS idx_agent_event_deliveries_lane
    ON agent_event_deliveries(owner,ordering_key,seq,status);
CREATE INDEX IF NOT EXISTS idx_agent_event_deliveries_eligible
    ON agent_event_deliveries(status,available_at,lease_until);
-- Fenced foreground HTTP chat generation owner; independent of detached
-- internal subagent completion wakeup leases and native Job/Shell ownership.
CREATE TABLE IF NOT EXISTS generation_actor_leases (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    token TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    pid INTEGER
);
CREATE INDEX IF NOT EXISTS idx_generation_actor_leases_expiry
    ON generation_actor_leases(expires_at);
-- Host-owned ordinary background calls are process-local (source background.ts).
-- A restart never silently retries an irreversible tool. The one-shot result,
-- unknown outcome and parent-auth lineage remain durable for honest polling.
-- Original LibreChat event-actor detached action: one immutable action per
-- bound-child delivery, persisted in the SAME transaction as the native task.
-- A lost launch acknowledgement is indeterminate and must not re-execute.
CREATE TABLE IF NOT EXISTS agent_event_detached_actions (
    delivery_id TEXT PRIMARY KEY REFERENCES agent_event_deliveries(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL UNIQUE,
    tool_name TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    argument_hash TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN
       ('reserved','running','launch_indeterminate','succeeded','failed','cancelled')),
    evidence TEXT,
    recovery_after INTEGER NOT NULL,
    observed_at INTEGER,
    continuation_id TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_event_detached_tasks
    ON agent_event_detached_actions(owner,task_id,status);
CREATE TABLE IF NOT EXISTS agent_background_tools (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    authorization_conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    parent_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    parent_tool_call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    argument_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','completed','error','cancelled','uncertain')),
    result TEXT,
    error_type TEXT,
    claimed INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_until INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,conversation_id,parent_run_id,parent_tool_call_id)
);
CREATE INDEX IF NOT EXISTS idx_background_tool_scope
  ON agent_background_tools(owner,authorization_conversation_id,created_at);
-- Replay an acknowledged poll only to the same authenticated Agent tool call.
-- An independent tool call cannot claim an already consumed result.
CREATE TABLE IF NOT EXISTS agent_background_tool_claims (
    task_id TEXT PRIMARY KEY REFERENCES agent_background_tools(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    claimant_run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    claimant_call_id TEXT NOT NULL,
    response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_durable_tasks (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    authorization_conversation_id TEXT,
    run_id TEXT,
    call_id TEXT NOT NULL,
    agent_id TEXT,
    tool TEXT NOT NULL,
    kind TEXT NOT NULL,
    machine TEXT NOT NULL,
    requirements TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    idempotency_key TEXT,
    key_hash TEXT,
    scopes TEXT NOT NULL,
    grant_expires INTEGER,
    native_id TEXT,
    state TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    next_attempt_at INTEGER,
    last_error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_durable_key
    ON agent_durable_tasks(machine,tool,key_hash) WHERE key_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_durable_native
    ON agent_durable_tasks(machine,kind,native_id)
    WHERE native_id IS NOT NULL AND kind != 'retry';
CREATE INDEX IF NOT EXISTS idx_agent_durable_recovery ON agent_durable_tasks(state,next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_agent_durable_owner_state
    ON agent_durable_tasks(owner,state,next_attempt_at);
CREATE TABLE IF NOT EXISTS agent_run_cancellations (
    run_id TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    content_type TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);

CREATE TABLE IF NOT EXISTS attachment_uploads (
    file_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    path TEXT NOT NULL,
    st_dev TEXT,
    st_ino TEXT,
    content_sha256 TEXT,
    content_size INTEGER,
    file_identity TEXT,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
CREATE TABLE IF NOT EXISTS tool_attachment_links (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    response_message_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    file_id TEXT NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
    PRIMARY KEY (run_id,tool_call_id,file_id)
);
CREATE INDEX IF NOT EXISTS idx_tool_attachment_response ON tool_attachment_links(response_message_id);
CREATE TABLE IF NOT EXISTS attachment_deletions (
    file_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    original_path TEXT NOT NULL,
    quarantine_path TEXT NOT NULL,
    phase TEXT NOT NULL CHECK(phase IN ('prepared','committed')),
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s', 'now') AS INTEGER))
);
-- A follow-up turn the owner queued behind a running generation. The backend
-- owns admission: it claims the head row when the predecessor terminalizes and
-- starts a real generation itself. `revision` is an immutable per-conversation
-- enqueue sequence the client orders by; `claimed` rows that cannot prove
-- admission keep failure_code so they are never silently resent.
CREATE TABLE IF NOT EXISTS agent_queued_turns (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    parent_message_id TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN
       ('queued','claimed','admitted','cancelled','dead')),
    text TEXT NOT NULL,
    files TEXT NOT NULL DEFAULT '[]',
    quotes TEXT NOT NULL DEFAULT '[]',
    manual_skills TEXT NOT NULL DEFAULT '[]',
    code_approval_mode TEXT,
    priority INTEGER NOT NULL DEFAULT 0,
    expected_predecessor_created_at INTEGER,
    -- Principal scopes captured at enqueue. Admission revalidates them against
    -- a still-live session, so a sign-out stops an already queued turn.
    granted_scopes TEXT NOT NULL DEFAULT '[]',
    effective_predecessor_created_at INTEGER,
    root_predecessor INTEGER NOT NULL DEFAULT 0,
    failure_code TEXT,
    failure_message TEXT,
    admitted_run_id TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(owner,conversation_id,client_request_id)
);
CREATE INDEX IF NOT EXISTS idx_agent_queued_turns_pending
    ON agent_queued_turns(owner,conversation_id,status,revision);
CREATE INDEX IF NOT EXISTS idx_agent_queued_turns_request
    ON agent_queued_turns(owner,conversation_id,client_request_id);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS message_search USING fts5(
    message_id UNINDEXED, conversation_id UNINDEXED, text, tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS message_search_insert AFTER INSERT ON messages BEGIN
    INSERT INTO message_search(message_id, conversation_id, text)
    VALUES(new.id, new.conversation_id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS message_search_delete AFTER DELETE ON messages BEGIN
    DELETE FROM message_search WHERE message_id = old.id;
END;
CREATE TRIGGER IF NOT EXISTS message_search_update AFTER UPDATE OF text ON messages BEGIN
    DELETE FROM message_search WHERE message_id = old.id;
    INSERT INTO message_search(message_id, conversation_id, text)
    VALUES(new.id, new.conversation_id, new.text);
END;
"""


class SQLiteDatabase:
    def __init__(self, state_dir: Path) -> None:
        self.root = Path(state_dir)
        self.path = self.root / DB_NAME
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            # O_CREAT without EXCL tolerates simultaneous first-run processes.
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(descriptor)
        with self.connect() as db:
            # Enable bounded physical reclamation before the first schema is
            # allocated. Existing databases are converted by the Controller's
            # startup migration, not during ordinary database opens.
            if db.execute("PRAGMA page_count").fetchone()[0] == 0:
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.executescript("PRAGMA journal_mode=WAL; " + _SCHEMA)
            # The first Draft used INTEGER inode columns. SQLite's INTEGER
            # affinity coerces unsigned Windows file IDs beyond 2^63-1 to
            # lossy REAL even if Python supplies a string. Append a TEXT
            # identity instead of destructively rebuilding the table.
            db.execute("BEGIN IMMEDIATE")
            convo_columns = {row["name"] for row in db.execute("PRAGMA table_info(conversations)")}
            if "unread_marker" not in convo_columns:
                db.execute("ALTER TABLE conversations ADD COLUMN unread_marker TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS idx_conversations_unread ON conversations(owner) "
                       "WHERE unread_marker IS NOT NULL")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(attachment_uploads)")}
            if "file_identity" not in columns:
                db.execute("ALTER TABLE attachment_uploads ADD COLUMN file_identity TEXT")
            db.commit()
            try:
                db.executescript(_FTS_SCHEMA)
            except sqlite3.OperationalError as exc:
                if not any(marker in str(exc).lower() for marker in (
                    "no such module: fts5", "error in tokenizer constructor", "no such tokenizer",
                )):
                    raise
                self.fts_enabled = False
            else:
                self.fts_enabled = True
            # Explicitly distinguish renewable first-party WebUI logins from
            # bounded OAuth handoffs. Upgraded sessions remain nonrenewable
            # until the user authenticates again; never elevate old grants.
            db.execute("BEGIN IMMEDIATE")
            for name in ("web_login_tickets", "web_sessions"):
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({name})")}
                if "renewable" not in existing:
                    db.execute(f"ALTER TABLE {name} ADD COLUMN renewable INTEGER NOT NULL DEFAULT 0")
            db.commit()
            # PR #353 created this table before delegated child conversations
            # needed a separate inherited permission scope. Migrate the real
            # existing Controller DB in-place; serialize concurrent cold starts.
            db.execute("BEGIN IMMEDIATE")
            durable_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(agent_durable_tasks)")
            }
            if "authorization_conversation_id" not in durable_columns:
                db.execute("ALTER TABLE agent_durable_tasks "
                           "ADD COLUMN authorization_conversation_id TEXT")
            if "agent_id" not in durable_columns:
                db.execute("ALTER TABLE agent_durable_tasks ADD COLUMN agent_id TEXT")
            # Upgrade pre-retry completion queue rows without losing accepted
            # turns or violating the existing native durable Job migrations.
            existing_wakeup = {
                row["name"] for row in db.execute("PRAGMA table_info(subagent_wakeups)")
            }
            for column, definition in (
                ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                ("next_attempt_at", "INTEGER"),
                ("failure_history", "TEXT NOT NULL DEFAULT '[]'"),
                ("requeue_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if column not in existing_wakeup:
                    db.execute(f"ALTER TABLE subagent_wakeups ADD COLUMN {column} {definition}")
            # Existing Controllers may already have an external Trigger queue.
            # Add source 750ms/8-event/512KiB bound-child coalescing in place.
            event_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(agent_event_deliveries)")
            }
            for column, definition in (
                ("coalesce_key", "TEXT"),
                ("coalesce_until", "INTEGER"),
                ("batch_root_id", "TEXT"),
                ("batch_count", "INTEGER NOT NULL DEFAULT 1"),
                ("batch_bytes", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if column not in event_columns:
                    db.execute(f"ALTER TABLE agent_event_deliveries ADD COLUMN {column} {definition}")
            db.execute("CREATE INDEX IF NOT EXISTS idx_agent_event_delivery_batch "
                       "ON agent_event_deliveries(owner,coalesce_key,batch_root_id,coalesce_until)")
            schedule_columns = {row["name"] for row in db.execute("PRAGMA table_info(webui_schedules)")}
            if "consecutive_failure_count" not in schedule_columns:
                db.execute("ALTER TABLE webui_schedules ADD COLUMN consecutive_failure_count INTEGER NOT NULL DEFAULT 0")
            if "disabled_reason" not in schedule_columns:
                db.execute("ALTER TABLE webui_schedules ADD COLUMN disabled_reason TEXT")
            # A lease recorded by a dead process used to stay valid until its
            # renewal window expired, which made the owning conversation look
            # permanently stuck after a restart. The owning PID lets an orderly
            # shutdown release its own leases without touching another
            # Controller's rows. Existing rows keep a NULL PID and expire
            # normally.
            lease_columns = {row["name"] for row in db.execute("PRAGMA table_info(generation_actor_leases)")}
            if "pid" not in lease_columns:
                db.execute("ALTER TABLE generation_actor_leases ADD COLUMN pid INTEGER")
            run_columns = {row["name"] for row in db.execute("PRAGMA table_info(runs)")}
            if "terminal_at" not in run_columns:
                db.execute("ALTER TABLE runs ADD COLUMN terminal_at INTEGER")
                db.execute("UPDATE runs SET terminal_at=updated_at "
                           "WHERE status IN ('complete','error','aborted','interrupted')")
            # A database created before admission scopes were captured must not
            # silently admit queued turns with no authorization at all.
            queued_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(agent_queued_turns)")
            }
            if queued_columns and "granted_scopes" not in queued_columns:
                db.execute("ALTER TABLE agent_queued_turns "
                           "ADD COLUMN granted_scopes TEXT NOT NULL DEFAULT '[]'")
            if "events_compacted" not in run_columns:
                db.execute("ALTER TABLE runs ADD COLUMN events_compacted INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE INDEX IF NOT EXISTS idx_runs_event_retention "
                       "ON runs(terminal_at) WHERE events_compacted=0 "
                       "AND status IN ('complete','aborted','error','interrupted')")
            db.execute("CREATE INDEX IF NOT EXISTS idx_event_deliveries_run "
                       "ON agent_event_deliveries(run_id,status)")
            # History attachment reads use this expression as their first
            # lookup key. Repair a legacy same-named index as well: IF NOT
            # EXISTS alone would silently retain an unusable query plan.
            response_index = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='idx_runs_response_message'",
            ).fetchone()
            expected_index = (
                "CREATE INDEX idx_runs_response_message "
                "ON runs(json_extract(state,'$.responseMessageId')) WHERE json_valid(state)"
            )
            if response_index is not None:
                actual_index = " ".join(response_index["sql"].split()).replace("IF NOT EXISTS ", "")
                if actual_index != expected_index:
                    db.execute("DROP INDEX idx_runs_response_message")
            # Do not make malformed legacy run state a new write constraint.
            # SQLite checks json_valid before the indexed expression, so legacy
            # rows outside the index retain their previous read/write behavior.
            db.execute("CREATE INDEX IF NOT EXISTS idx_runs_response_message "
                       "ON runs(json_extract(state,'$.responseMessageId')) WHERE json_valid(state)")
            malformed_index = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='idx_runs_malformed_state'",
            ).fetchone()
            expected_malformed_index = (
                "CREATE INDEX idx_runs_malformed_state ON runs(1) WHERE NOT json_valid(state)"
            )
            if malformed_index is not None:
                actual = " ".join(malformed_index["sql"].split()).replace("IF NOT EXISTS ", "")
                if actual != expected_malformed_index:
                    db.execute("DROP INDEX idx_runs_malformed_state")
            # Usually empty, so a compatibility probe visits the small index
            # rather than JSON-validating every run on every history read.
            db.execute("CREATE INDEX IF NOT EXISTS idx_runs_malformed_state "
                       "ON runs(1) WHERE NOT json_valid(state)")
            # Source event-driven completion readiness: committing a parent
            # turn or durable child terminal row clears its waiting backoff in
            # the SAME transaction. No cross-process in-memory wake event.
            db.execute("CREATE TRIGGER IF NOT EXISTS subagent_wakeup_parent_settled "
                       "AFTER UPDATE OF status ON runs "
                       "WHEN NEW.status IN ('complete','aborted','error','interrupted','requires_action') "
                       "BEGIN UPDATE subagent_wakeups SET next_attempt_at=NULL "
                       "WHERE parent_conversation_id=NEW.conversation_id "
                       "AND status='pending'; END")
            db.execute("CREATE TRIGGER IF NOT EXISTS subagent_wakeup_child_settled "
                       "AFTER UPDATE OF status ON subagent_tasks "
                       "WHEN NEW.status!='running' "
                       "BEGIN UPDATE subagent_wakeups SET next_attempt_at=NULL "
                       "WHERE task_id=NEW.id AND status='pending'; END")
            # Drop obsolete context compression metadata from existing databases.
            # Run once on upgrade; never rewrite messages or tool results.
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                db.execute("UPDATE runs SET state=json_remove(state, '$.fadingTiers') "
                           "WHERE json_type(state, '$.fadingTiers') IS NOT NULL")
                db.execute("UPDATE conversations SET metadata=json_remove(metadata, '$.fadingTiers') "
                           "WHERE json_type(metadata, '$.fadingTiers') IS NOT NULL")
                db.execute("PRAGMA user_version=2")

    @contextlib.contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def backup(self, destination: Path) -> None:
        """Consistent online backup including controller and chat records."""
        destination = Path(destination)
        if destination.resolve() == self.path.resolve():
            raise ValueError("Cannot back up database over itself")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as source, sqlite3.connect(destination) as output:
            source.backup(output)


_KEY_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_KEY_LOCKS_GUARD = threading.Lock()
_LOCK_DEPTH = threading.local()
_SHARED_DATABASE_INIT_LOCK = threading.Lock()


@lru_cache(maxsize=16)
def shared_database(state_dir: Path) -> SQLiteDatabase:
    # functools.lru_cache allows concurrent cache misses to invoke the wrapped
    # function more than once. Serialise schema/WAL setup on cold startup.
    with _SHARED_DATABASE_INIT_LOCK:
        return SQLiteDatabase(state_dir)


class SQLiteStateStore:
    """StateStore-compatible transactional key/value interface in the shared DB."""

    def __init__(self, state_dir: Path, *, migrate_files: bool = True) -> None:
        self.database = shared_database(Path(state_dir).resolve())
        self.root = self.database.root
        if migrate_files:
            self.migrate_files()

    def read_bytes(self, key: str) -> bytes | None:
        with self.database.connect() as db:
            # Base value and append chunks must come from the same SQLite
            # snapshot, even when another Controller replaces the key.
            rows = db.execute(
                "SELECT value,0 AS sequence FROM state WHERE key=? "
                "UNION ALL SELECT value,id AS sequence FROM state_append_chunks "
                "WHERE key=? ORDER BY sequence", (key, key),
            )
            parts = [bytes(row[0]) for row in rows]
            return b"".join(parts) if parts else None

    def write_bytes(self, key: str, value: bytes) -> None:
        with self.database.connect() as db:
            db.execute(
                "INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) "
                "DO UPDATE SET value=excluded.value, updated_at=CAST(strftime('%s', 'now') AS INTEGER)",
                (key, sqlite3.Binary(value)),
            )
            db.execute("DELETE FROM state_append_chunks WHERE key=?", (key,))
            db.execute("DELETE FROM state_append_lengths WHERE key=?", (key,))

    def append_bytes(self, key: str, value: bytes) -> int:
        with self.database.connect() as db:
            db.execute("INSERT OR IGNORE INTO state(key,value) VALUES(?,X'')", (key,))
            if value:
                db.execute("INSERT INTO state_append_chunks(key,value) VALUES(?,?)",
                           (key, sqlite3.Binary(value)))
                db.execute(
                    "INSERT INTO state_append_lengths(key,total_size) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET total_size=total_size+excluded.total_size",
                    (key, len(value)),
                )
            size = db.execute(
                "SELECT length(s.value) + COALESCE(a.total_size,0) FROM state s "
                "LEFT JOIN state_append_lengths a ON a.key=s.key WHERE s.key=?",
                (key,),
            ).fetchone()[0]
            return int(size)

    def size_bytes(self, key: str) -> int | None:
        with self.database.connect() as db:
            row = db.execute(
                "SELECT length(s.value) + COALESCE(a.total_size,0) FROM state s "
                "LEFT JOIN state_append_lengths a ON a.key=s.key WHERE s.key=?",
                (key,),
            ).fetchone()
            return int(row[0]) if row else None

    def delete(self, key: str) -> None:
        with self.database.connect() as db:
            db.execute("DELETE FROM state WHERE key=?", (key,))

    def list_keys(self, prefix: str = "") -> list[str]:
        with self.database.connect() as db:
            # LIKE is ASCII-case-insensitive and interprets wildcard characters.
            # State keys are literal, case-sensitive strings across all backends.
            rows = db.execute(
                "SELECT key FROM state WHERE key>=? AND instr(key,?)=1 ORDER BY key",
                (prefix, prefix),
            )
            return [row[0] for row in rows]

    def read_prefix_bytes(self, prefix: str = "") -> dict[str, bytes]:
        """Return every key under prefix with the same payload `read_bytes` would."""
        with self.database.connect() as db:
            rows = db.execute(
                "SELECT key, value FROM state WHERE key>=? AND instr(key,?)=1 ORDER BY key",
                (prefix, prefix),
            ).fetchall()
            chunks = db.execute(
                "SELECT key, value FROM state_append_chunks "
                "WHERE key>=? AND instr(key,?)=1 ORDER BY key, id",
                (prefix, prefix),
            ).fetchall()
        payloads = {str(row[0]): bytes(row[1]) for row in rows}
        extras: dict[str, list[bytes]] = {}
        for key, value in chunks:
            extras.setdefault(str(key), []).append(bytes(value))
        for key, parts in extras.items():
            payloads[key] = payloads.get(key, b"") + b"".join(parts)
        return payloads

    @contextlib.contextmanager
    def lock(self, key: str) -> Iterator[None]:
        """Reentrant local locking plus cross-process advisory lock for transactions."""
        shard = f"shard-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:2]}"
        name = (str(self.database.path.resolve()), shard)
        with _KEY_LOCKS_GUARD:
            lock = _KEY_LOCKS.setdefault(name, threading.RLock())
        with lock:
            depths = getattr(_LOCK_DEPTH, "depths", None)
            if depths is None:
                depths = {}
                _LOCK_DEPTH.depths = depths
            if depths.get(name, 0):
                depths[name] += 1
                try:
                    yield
                finally:
                    depths[name] -= 1
                return
            lock_dir = self.root / "locks"
            lock_dir.mkdir(parents=True, exist_ok=True)
            # fs_ops shards its path locks into the same directory; prefix the
            # state lock files so unrelated state keys and workspace paths
            # never exclude each other.
            path = lock_dir / f"state-{shard}.lock"
            with path.open("a+b") as handle:
                if os.name == "nt":
                    import msvcrt

                    # Byte-range locks work beyond EOF on Windows. Do not read
                    # or write that byte before acquiring the lock: another
                    # process may already hold it, and Windows rejects the
                    # attempted read with PermissionError instead of waiting.
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                depths[name] = 1
                try:
                    yield
                finally:
                    depths.pop(name, None)
                    if os.name == "nt":
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _legacy_paths(self) -> Iterator[Path]:
        """Enumerate durable state, never job outputs, browser caches or uploads."""
        root = self.root
        root_files = {"oauth-jwt-secret", "remote-workers.generation"}
        # Some state keys are created by optional tools; import their JSON
        # objects without accidentally treating build artifacts as state.
        for path in sorted(root.iterdir()):
            if path.is_symlink() or not path.is_file():
                continue
            if path.name.startswith("hosted-chat"):
                # Hosted Chat was an unpublished prototype. Do not carry its
                # profiles, conversations, secrets or archives into the new UI.
                continue
            if path.name in root_files or path.suffix in {".json", ".jsonl"}:
                yield path
        for name in (
            "sessions", "audit-archive", "audit-payloads", "remote", "agent_config",
        ):
            parent = root / name
            if parent.is_symlink() or not parent.is_dir():
                continue
            for path in sorted(parent.rglob("*")):
                relative = path.relative_to(parent)
                if not path.is_file() or path.is_symlink():
                    continue
                if any((parent.joinpath(*relative.parts[:depth])).is_symlink()
                       for depth in range(1, len(relative.parts))):
                    continue
                yield path

    @staticmethod
    def _import_legacy_file(db: sqlite3.Connection, key: str, path: Path, expected: os.stat_result) -> str:
        """Stream one stable source snapshot inside the caller's transaction."""
        digest = hashlib.sha256()
        appended_size = 0
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            before = os.fstat(source.fileno())
            def signature(info):
                return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
            if signature(before) != signature(expected):
                raise RuntimeError(f"Legacy state changed during import; retry required: {key}")
            first = source.read(_LEGACY_CHUNK_BYTES)
            digest.update(first)
            db.execute("INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) "
                       "DO UPDATE SET value=excluded.value,updated_at=CAST(strftime('%s', 'now') AS INTEGER)", (key, sqlite3.Binary(first)))
            db.execute("DELETE FROM state_append_chunks WHERE key=?", (key,))
            db.execute("DELETE FROM state_append_lengths WHERE key=?", (key,))
            while chunk := source.read(_LEGACY_CHUNK_BYTES):
                digest.update(chunk)
                appended_size += len(chunk)
                db.execute("INSERT INTO state_append_chunks(key,value) VALUES(?,?)", (key, sqlite3.Binary(chunk)))
            if signature(os.fstat(source.fileno())) != signature(before):
                raise RuntimeError(f"Legacy state changed during import; retry required: {key}")
            if appended_size:
                db.execute("INSERT INTO state_append_lengths(key,total_size) VALUES(?,?)", (key, appended_size))
        return digest.hexdigest()

    def migrate_files(self) -> int:
        """Import legacy durable state, atomically, without deleting originals.

        On repeated startup, only files changed since the previous import are
        considered. SQLite-local edits win over stale file updates, while
        never-modified imported rows can be refreshed during cutover.
        """
        count = 0
        with self.lock("__schema/legacy_file_import"), self.database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for path in self._legacy_paths():
                key = path.relative_to(self.root).as_posix()
                try:
                    key.encode("utf-8")
                except UnicodeEncodeError:
                    # POSIX surrogate-escaped filesystem entries are not valid
                    # SQLite TEXT keys. Keep those files untouched.
                    continue
                info = path.stat()
                previous = db.execute(
                    "SELECT source_mtime_ns,source_size,imported_digest FROM legacy_imports WHERE key=?",
                    (key,),
                ).fetchone()
                if previous and previous[0] == info.st_mtime_ns and previous[1] == info.st_size:
                    continue
                existing = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
                if existing is None and previous:
                    # A committed import journal without its destination row is
                    # a later SQLite deletion. Old file writers must not revive
                    # state that the Controller has deliberately removed.
                    continue
                if existing is not None:
                    # Imported files may span multiple SQLite chunks. Compare
                    # the complete committed bytes before replacing any of them;
                    # ordinary SQLite writes/appends remain authoritative.
                    if previous is None:
                        continue
                    current_digest = hashlib.sha256(bytes(existing[0]))
                    for part in db.execute("SELECT value FROM state_append_chunks WHERE key=? ORDER BY id", (key,)):
                        current_digest.update(bytes(part[0]))
                    if current_digest.hexdigest() != previous[2]:
                        continue
                digest = self._import_legacy_file(db, key, path, info)
                count += 1
                db.execute(
                    "INSERT INTO legacy_imports(key,source_mtime_ns,source_size,imported_digest) "
                    "VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                    "source_mtime_ns=excluded.source_mtime_ns, "
                    "source_size=excluded.source_size, imported_digest=excluded.imported_digest",
                    (key, info.st_mtime_ns, info.st_size, digest),
                )
            return count
