"""Server-owned admission of queued follow-up turns.

The client never submits a queued turn itself: `useQueueDrain` declines the
boundary while any server-owned row exists and `ask()` refuses while a reveal is
pending. This module is therefore the only thing that can turn a queued row into
a real generation, and it must run whenever a predecessor terminalizes.

Ordering: only a cleanly completed predecessor may admit. An error, abort or
interrupt leaves every queued row in place, exactly as the client's reveal logic
expects ("A Stop or an error leaves every chip in place").

Authorization: a queued row stores the principal scopes captured at enqueue.
Admission revalidates them against a still-live owner session and re-resolves
the machine ACL, so a sign-out or a permission change stops an already queued
turn instead of letting it run with stale authority.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

log = logging.getLogger(__name__)

# An echoed rejection reason is shown to the owner. Provider and storage
# exceptions can embed a base URL, a key or a filesystem path.
_UNSAFE_MARKERS = (
    "key", "token", "secret", "password", "authorization", "bearer",
    "http://", "https://", "/root/", "/home/", "/workspace/", "api_key",
)


def _stored_scopes(row: Any) -> frozenset[str]:
    try:
        parsed = json.loads(row["granted_scopes"] or "[]")
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(parsed, list):
        return frozenset()
    return frozenset(item for item in parsed if isinstance(item, str))


def _live_session_scopes(owner: str) -> frozenset[str] | None:
    """Return the owner's currently granted scopes, or None when signed out.

    A queued turn was authorized by a browser session that may since have been
    revoked. Admitting without a live session would execute model-requested
    tools with no revocable credential behind them.
    """
    from ..settings import get_settings

    if get_settings().auth_mode == "none":
        from ..oauth import ALL_OAUTH_SCOPES

        return frozenset(ALL_OAUTH_SCOPES)
    from .auth import WebAuthStore

    store = WebAuthStore(get_settings().state_dir)
    now = int(time.time())
    with store.database.connect() as db:
        rows = db.execute(
            "SELECT scopes FROM web_sessions WHERE owner=? AND expires_at>? AND grant_until>?",
            (owner, now, now),
        ).fetchall()
    if not rows:
        return None
    granted: set[str] = set()
    for row in rows:
        granted.update(row["scopes"].split())
    return frozenset(granted)


async def admit_next(owner: str, conversation_id: str, *, predecessor_created_at: int | None,
                     predecessor_status: str) -> bool:
    """Admit the head queued turn behind a terminal predecessor.

    Returns True when a generation was started. Every failure path leaves the
    row in a state the client can act on: `dead` for a definite rejection, or
    `claimed` with ADMISSION_INDETERMINATE when admission cannot be proven.
    """
    if predecessor_status != "complete":
        # The client keeps every chip on an error, abort or interrupt.
        return False

    from .generation_routes import _database, _generation_store, _start_task
    from .generations import GenerationConflict
    from .queued_turns import QueuedTurnStore, merged_text

    database = _database()
    store = QueuedTurnStore(database)
    row = store.claim(owner, conversation_id)
    if row is None:
        return False

    queued_turn_id = row["id"]
    try:
        live_scopes = _live_session_scopes(owner)
        if live_scopes is None:
            store.mark_dead(queued_turn_id, "The browser session that queued this turn is no longer valid.")
            return False
        stored_scopes = _stored_scopes(row)
        if not stored_scopes or not stored_scopes.issubset(live_scopes):
            store.mark_dead(queued_turn_id, "Queued turn authorization no longer covers this turn.")
            return False

        from .agents import AgentRepository
        from .artifact_prompts import artifact_mode
        from .content_filters import (
            ContentFilterBlocked,
            validate_agent_instructions,
            validate_message_submission,
        )
        from .machine_permissions import effective_machine_access
        from .memory_protection import configured_filters
        from .misc_routes import effective_features
        from .providers import provider_config, selected_provider
        from .storage import WorkspaceRepository

        repository = WorkspaceRepository(database)
        agent = None
        with database.connect() as db:
            convo = db.execute("SELECT model,endpoint,agent_id FROM conversations WHERE id=? AND owner=?",
                               (row["conversation_id"], owner)).fetchone()
        if convo is None:
            store.mark_dead(queued_turn_id, "Conversation not found.")
            return False
        if convo["agent_id"]:
            agent = AgentRepository(database).get(owner, convo["agent_id"])
            if agent is None:
                store.mark_dead(queued_turn_id, "The Agent bound to this conversation no longer exists.")
                return False

        model = (agent or {}).get("model") or convo["model"] or None
        provider = selected_provider({"endpoint": convo["endpoint"] or "agents"}, agent)
        profile = provider_config(provider, model)

        quotes = json.loads(row["quotes"] or "[]")
        text = row["text"]
        filters = configured_filters(repository, owner)
        validate_message_submission(text, filters)
        for quote in quotes:
            validate_message_submission(quote, filters)
        validate_agent_instructions(str((agent or {}).get("instructions") or ""), filters)

        payload: dict[str, Any] = {
            # begin() persists only `text`, so a queued quote must be folded in
            # here exactly as the steer path does. Passing `quotes` through
            # would silently drop the user's quoted selection.
            "text": merged_text(text, quotes),
            "conversationId": row["conversation_id"],
            "parentMessageId": row["parent_message_id"],
            "endpoint": convo["endpoint"] or "agents",
            "provider": provider,
            "model": model or "",
            "clientRequestId": row["client_request_id"],
        }
        files = json.loads(row["files"] or "[]")
        if files:
            payload["files"] = files
        skills = json.loads(row["manual_skills"] or "[]")
        if skills:
            payload["manualSkills"] = skills
        if agent is not None:
            payload["agent_id"] = agent["id"]

        generation, fresh = _generation_store().begin(owner, payload, agent)
        if not fresh:
            # The client retried an idempotency key that already owns a run.
            store.mark_admitted(queued_turn_id, generation.run_id,
                                effective_predecessor_created_at=predecessor_created_at,
                                root_predecessor=predecessor_created_at is None)
            return False

        # Re-resolve the machine ACL at admission. This raises when the captured
        # scopes no longer cover the conversation, which is what stops a queued
        # turn whose authority was narrowed after it was queued.
        effective_machine_access(
            owner, generation.conversation_id, agent=agent,
            scopes=set(stored_scopes), repo=repository, agent_only=True,
        )
        features = effective_features(owner, generation.conversation_id, repo=repository)
        started = await _start_task(
            owner, generation, profile, agent,
            ask_user_enabled=True, mcp_enabled=features["mcp"],
            artifacts_mode=artifact_mode(payload, agent),
            granted_scopes=frozenset(stored_scopes),
            # No request context exists here. Omitting the cookie keeps the
            # run on the captured scopes, which _check_grant revalidates by
            # expiry, instead of minting a fresh browser-bound lease.
            webui_cookie=None,
        )
        if not started:
            # A run was created but never executed. It cannot be proven whether
            # a replacement actor took it, so retain the claim for reconciliation.
            store.mark_indeterminate(queued_turn_id, "A generation was created but could not be started.")
            return False
        store.mark_admitted(queued_turn_id, generation.run_id,
                            effective_predecessor_created_at=predecessor_created_at,
                            root_predecessor=predecessor_created_at is None)
        return True
    except GenerationConflict:
        # Another admission owns the conversation. Leave the row queued so it
        # is retried behind the winner rather than losing the turn.
        return False
    except ContentFilterBlocked as exc:
        store.mark_dead(queued_turn_id, "Queued turn blocked by configured content policy.")
        log.info("Queued turn rejected by content policy (%s)", type(exc).__name__)
        return False
    except (ValueError, KeyError, PermissionError) as exc:
        # Only stable validation failures may be echoed. An unexpected message
        # from provider or storage code could carry a URL or a credential, so
        # anything unrecognized is reported by type alone.
        message = str(exc)
        safe = (len(message) <= 200 and message.isprintable()
                and not any(marker in message.lower() for marker in _UNSAFE_MARKERS))
        store.mark_dead(queued_turn_id,
                        f"Queued turn could not be admitted: {message}" if safe
                        else f"Queued turn could not be admitted ({type(exc).__name__}).")
        log.info("Queued turn admission rejected (%s)", type(exc).__name__)
        return False
    except Exception as exc:
        # An unexpected failure may have crossed the execution boundary. Retain
        # the durable claim instead of silently risking a duplicate submission.
        store.mark_indeterminate(queued_turn_id, f"Admission outcome is unknown ({type(exc).__name__}).")
        log.warning("Queued turn admission is indeterminate (%s)", type(exc).__name__)
        return False
