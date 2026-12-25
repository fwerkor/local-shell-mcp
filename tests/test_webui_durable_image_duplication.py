"""Regression coverage for durable native-image duplication.

Two defects shared one cause: a tool message's `raw_result` kept the complete
native MCP envelope including the original base64 image, even though `content`
and `artifact` already carry the model-visible projection.

* One large screenshot pushed the owned checkpoint past the durable limit and
  aborted the whole generation with an opaque `CheckpointTooLargeError`.
* The same bytes stayed in `runs.state.modelSteps` forever, bloating the state
  database without adding replay value.
"""

import json

import pytest

from local_shell_mcp.sqlite_store import SQLiteDatabase
from local_shell_mcp.webui.checkpoints import (
    CHECKPOINT_HARD_LIMIT_BYTES,
    SQLiteCheckpointSaver,
    maintain_checkpoints,
)
from local_shell_mcp.webui.durable_state_reclaim import (
    MIN_RECLAIMABLE_BYTES,
    reclaim_duplicated_tool_images,
    reclaimable_bytes,
)
from local_shell_mcp.webui.error_diagnostics import _classify
from local_shell_mcp.webui.mcp_projection import (
    _durable_raw_result,
    mcp_tool_history_message,
    openai_wire_messages,
)
from local_shell_mcp.webui.providers import ModelToolCall

# Large enough that a single retained copy crosses the durable checkpoint limit.
HUGE_B64 = "A" * (CHECKPOINT_HARD_LIMIT_BYTES * 2)
# Small enough to pass the native media budget, for wire-projection assertions.
SMALL_B64 = "A" * 4096


def _envelope(data: str) -> str:
    return json.dumps({
        "content": [{"type": "image", "mimeType": "image/jpeg", "data": data},
                    {"type": "text", "text": "/tmp/shot.jpg"}],
        "structuredContent": {"ok": True, "path": "/tmp/shot.jpg", "bytes": len(data) * 3 // 4},
        "isError": False,
    })


def _tool_message(call_id="call-1", data=HUGE_B64):
    call = ModelToolCall(call_id, "image_view", {"path": "/tmp/shot.jpg"})
    return mcp_tool_history_message(call, _envelope(data), "openai")


def test_durable_envelope_drops_image_bytes_and_keeps_everything_else():
    message = _tool_message()
    stored = json.loads(message["raw_result"])
    assert HUGE_B64 not in message["raw_result"]
    assert stored["structuredContent"] == json.loads(_envelope(HUGE_B64))["structuredContent"]
    assert stored["isError"] is False
    image, text = stored["content"]
    assert image["mimeType"] == "image/jpeg"
    assert image["bytes"] == len(HUGE_B64) * 3 // 4
    assert text == {"type": "text", "text": "/tmp/shot.jpg"}
    # The model-visible projection is untouched: replay still carries the image.
    small = _tool_message("call-2", SMALL_B64)
    assert SMALL_B64 in json.dumps(small["artifact"])
    wire = openai_wire_messages([
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call-2", "type": "function",
             "function": {"name": "image_view", "arguments": "{}"}}]},
        small,
    ])
    assert any("data:image/jpeg;base64," in str(block) for message in wire
               for block in (message.get("content") or []) if isinstance(block, dict))


def test_durable_envelope_is_unchanged_without_images():
    raw = json.dumps({"content": [{"type": "text", "text": "plain"}], "isError": False})
    assert _durable_raw_result(raw) is raw
    assert _durable_raw_result("not json") == "not json"
    # A non-media tool keeps its complete raw result for exact audit replay.
    call = ModelToolCall("call-1", "mcp_tool_call", {"name": "demo:read"})
    raw = json.dumps({"data": {"result": {"content": [{"type": "text", "text": "hello"}]}}})
    assert mcp_tool_history_message(call, raw, "openai")["raw_result"] == raw


def test_durable_envelope_preserves_noncanonical_json_whitespace():
    # Compacting an unchanged envelope must not rewrite its JSON representation.
    raw = '{ "content" : [ { "type" : "text", "text" : "plain" } ] }'
    assert raw != json.dumps(json.loads(raw), separators=(",", ":"))
    assert _durable_raw_result(raw) is raw

    call = ModelToolCall("call-1", "image_view", {"path": "/tmp/plain.txt"})
    assert mcp_tool_history_message(call, raw, "openai")["raw_result"] is raw


def test_two_large_images_stay_under_the_durable_checkpoint_limit(tmp_path):
    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        conn.execute("INSERT INTO runs(id,conversation_id,status) VALUES('run','thread','running')")
    saver = SQLiteCheckpointSaver(db, "alice")
    config = saver.config("thread", "run", event_actor=True)
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call-1", "type": "function",
             "function": {"name": "image_view", "arguments": "{}"}}]},
        _tool_message("call-1"),
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call-2", "type": "function",
             "function": {"name": "image_view", "arguments": "{}"}}]},
        _tool_message("call-2"),
    ]
    # Previously this raised CheckpointTooLargeError and aborted the generation.
    config = saver.put(config, {"id": "00000000000000000001",
                                "channel_values": {"messages": messages}}, {})
    stored = saver.get_tuple(config)
    assert stored is not None
    assert len(json.dumps(stored["checkpoint"])) < CHECKPOINT_HARD_LIMIT_BYTES


def test_oversized_checkpoint_degrades_instead_of_aborting(tmp_path):
    """A tool message's host-only payload may be shed; the turn must survive."""
    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        conn.execute("INSERT INTO runs(id,conversation_id,status) VALUES('run','thread','running')")
    saver = SQLiteCheckpointSaver(db, "alice", hard_limit_bytes=256 * 1024)
    config = saver.config("thread", "run", event_actor=True)
    payload = "B" * (300 * 1024)
    message = {"role": "tool", "tool_call_id": "call-1", "content": "visible result",
               "raw_result": payload,
               "artifact": {"content": [{"type": "image_url", "image_url": {"url": payload}}]}}
    config = saver.put(config, {"id": "00000000000000000002",
                                "channel_values": {"messages": [message]}}, {})
    stored = saver.get_tuple(config)["checkpoint"]["channel_values"]["messages"][0]
    # Replay-only fields were dropped; the model-visible result is intact.
    assert stored["content"] == "visible result"
    assert "raw_result" not in stored
    assert stored["artifact"]["content"] == []


def test_trim_stops_after_raw_results_when_no_artifact_remains(tmp_path):
    """The second trim stage only exists for artifact payloads."""
    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        conn.execute("INSERT INTO runs(id,conversation_id,status) VALUES('run','thread','running')")
    saver = SQLiteCheckpointSaver(db, "alice", hard_limit_bytes=64 * 1024)
    config = saver.config("thread", "run", event_actor=True)
    payload = "C" * (120 * 1024)
    message = {"role": "tool", "tool_call_id": "call-1", "content": "visible result",
               "raw_result": payload}
    config = saver.put(config, {"id": "00000000000000000003",
                                "channel_values": {"messages": [message]}}, {})
    stored = saver.get_tuple(config)["checkpoint"]["channel_values"]["messages"][0]
    assert stored == {"role": "tool", "tool_call_id": "call-1", "content": "visible result"}


def test_authoritative_history_over_the_limit_still_raises(tmp_path):
    """`content` alone is authoritative; there is nothing left to shed."""
    from local_shell_mcp.webui.checkpoints import CheckpointTooLargeError

    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        conn.execute("INSERT INTO runs(id,conversation_id,status) VALUES('run','thread','running')")
    saver = SQLiteCheckpointSaver(db, "alice", hard_limit_bytes=32 * 1024)
    config = saver.config("thread", "run", event_actor=True)
    # No raw_result and no artifact: the only trim candidate is the state itself.
    message = {"role": "tool", "tool_call_id": "call-1", "content": "D" * (64 * 1024)}
    with pytest.raises(CheckpointTooLargeError):
        saver.put(config, {"id": "00000000000000000004",
                           "channel_values": {"messages": [message]}}, {})


def test_every_trim_stage_failing_still_raises(tmp_path):
    """Artifacts exist, but no stage shrinks the state under the limit."""
    from local_shell_mcp.webui.checkpoints import CheckpointTooLargeError

    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        conn.execute("INSERT INTO runs(id,conversation_id,status) VALUES('run','thread','running')")
    saver = SQLiteCheckpointSaver(db, "alice", hard_limit_bytes=32 * 1024)
    config = saver.config("thread", "run", event_actor=True)
    payload = "E" * (40 * 1024)
    message = {"role": "tool", "tool_call_id": "call-1", "content": "F" * (64 * 1024),
               "raw_result": payload,
               "artifact": {"content": [{"type": "image_url", "image_url": {"url": payload}}]}}
    with pytest.raises(CheckpointTooLargeError):
        saver.put(config, {"id": "00000000000000000005",
                           "channel_values": {"messages": [message]}}, {})


def test_unshrinkable_checkpoint_still_reports_a_readable_reason():
    from local_shell_mcp.webui.checkpoints import CheckpointTooLargeError

    headline, reason = _classify(CheckpointTooLargeError(20_000_000, 15_728_640))
    assert "checkpoint limit" in headline
    assert "20000000" in reason and "15728640" in reason


def test_reclaim_slims_persisted_model_steps(tmp_path):
    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        # A pre-fix row: raw_result still holds the complete native envelope.
        message = {"role": "tool", "tool_call_id": "call-1",
                   "content": "visible result", "raw_result": _envelope(HUGE_B64),
                   "artifact": {"content": [{"type": "image_url", "image_url": {"url": SMALL_B64}}]}}
        state = json.dumps({"modelSteps": [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call-1", "type": "function",
                 "function": {"name": "image_view", "arguments": "{}"}}]},
            message,
            {"role": "assistant", "content": "done"},
        ], "model": "m"})
        conn.execute("INSERT INTO runs(id,conversation_id,status,state) VALUES('run','thread','complete',?)",
                     (state,))
        plain = json.dumps({"modelSteps": [{"role": "tool", "tool_call_id": "x",
                                            "content": "text", "raw_result": "text"}]})
        conn.execute("INSERT INTO runs(id,conversation_id,status,state) VALUES('plain','thread','complete',?)",
                     (plain,))
    assert reclaimable_bytes(db) >= MIN_RECLAIMABLE_BYTES
    reclaimed = reclaim_duplicated_tool_images(db)
    assert reclaimed >= MIN_RECLAIMABLE_BYTES
    with db.connect() as conn:
        stored = json.loads(conn.execute("SELECT state FROM runs WHERE id='run'").fetchone()["state"])
        untouched = conn.execute("SELECT state FROM runs WHERE id='plain'").fetchone()["state"]
    assert HUGE_B64 not in json.dumps(stored)
    assert stored["model"] == "m"
    assert stored["modelSteps"][2] == {"role": "assistant", "content": "done"}
    slimmed = json.loads(stored["modelSteps"][1]["raw_result"])
    assert slimmed["structuredContent"]["path"] == "/tmp/shot.jpg"
    assert slimmed["content"][0]["bytes"] == len(HUGE_B64) * 3 // 4
    # The model-visible projections are never rewritten.
    assert stored["modelSteps"][1]["content"] == "visible result"
    assert stored["modelSteps"][1]["artifact"]["content"][0]["image_url"]["url"] == SMALL_B64
    # A text-only envelope is never rewritten.
    assert untouched == plain
    # Idempotent: a second pass has nothing left to reclaim.
    assert reclaim_duplicated_tool_images(db) == 0
    assert reclaimable_bytes(db) == 0


def test_terminal_run_without_terminal_at_is_still_reclaimed(tmp_path):
    """Legacy terminal rows left terminal_at NULL, which made rows immortal."""
    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        conn.execute("INSERT INTO runs(id,conversation_id,status,terminal_at,updated_at) "
                     "VALUES('legacy','thread','complete',NULL,1)")
    saver = SQLiteCheckpointSaver(db, "alice", history_limit=3)
    config = saver.config("thread", "legacy", event_actor=True)
    for index in range(3):
        config = saver.put(config, {"id": f"{index:020d}",
                                    "channel_values": {"messages": [{"content": "x" * 1000}]}}, {})
    assert maintain_checkpoints(db, now=2_000_000_000.0) == 3
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM agent_checkpoints").fetchone()[0] == 0


def test_reclaim_ignores_malformed_and_non_reclaimable_rows(tmp_path):
    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        rows = {
            # Contains raw_result but is not JSON at all.
            "broken": '{"modelSteps": [{"raw_result": ',
            # Valid JSON, but neither an object nor a list of steps.
            "scalar": json.dumps("modelSteps"),
            # Valid JSON whose steps are not a list.
            "badsteps2": json.dumps({"modelSteps": {"raw_result": "x"}}),
            # Valid JSON, but not an object.
            "notobject": json.dumps(["modelSteps"]),
            # Valid JSON without canonical steps.
            "nosteps": json.dumps({"model": "m"}),
            # Tool messages with no raw_result, or a non-string one.
            "noraw": json.dumps({"modelSteps": [
                {"role": "tool", "content": "a"},
                {"role": "tool", "content": "b", "raw_result": 7},
                "not-a-dict"]}),
            # A raw_result that is not JSON, and one already slimmed.
            "notjson": json.dumps({"modelSteps": [
                {"role": "tool", "content": "a", "raw_result": "plain text"}]}),
            # A tool envelope with no image payload left to remove.
            "already": json.dumps({"modelSteps": [
                {"role": "tool", "content": "a",
                 "raw_result": json.dumps({"content": [{"type": "text", "text": "x"}]})}]}),
            # Reclaimable bytes below the write threshold.
            "tiny": json.dumps({"modelSteps": [
                {"role": "tool", "content": "a",
                 "raw_result": json.dumps({"content": [
                     {"type": "image", "data": "A" * 64}]})}]}),
        }
        for run_id, state in rows.items():
            conn.execute("INSERT INTO runs(id,conversation_id,status,state) VALUES(?,?,?,?)",
                         (run_id, "thread", "complete", state))
    assert reclaimable_bytes(db) == 0
    assert reclaim_duplicated_tool_images(db) == 0
    with db.connect() as conn:
        for run_id, state in rows.items():
            stored = conn.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()["state"]
            assert stored == state


def test_reclaim_skips_a_run_deleted_between_discovery_and_write(tmp_path):
    db = SQLiteDatabase(tmp_path)
    with db.connect() as conn:
        conn.execute("INSERT INTO conversations(id,owner,title) VALUES('thread','alice','t')")
        conn.execute("INSERT INTO runs(id,conversation_id,status,state) VALUES('gone','thread','complete',?)",
                     (json.dumps({"modelSteps": [
                         {"role": "tool", "content": "a",
                          "raw_result": _envelope(HUGE_B64)}]}),))
    real_connect = db.connect
    opened = {"n": 0}

    class _Dropping:
        """Delete the row after discovery, before its write transaction."""

        def __enter__(self):
            opened["n"] += 1
            if opened["n"] == 2:
                # A concurrent writer removes the row after discovery.
                with real_connect() as other:
                    other.execute("DELETE FROM runs WHERE id='gone'")
            self._inner = real_connect()
            return self._inner.__enter__()

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

    db.connect = _Dropping
    try:
        assert reclaim_duplicated_tool_images(db) == 0
    finally:
        db.connect = real_connect
    assert opened["n"] == 2


async def _no_sleep(_seconds):
    return None


def test_reclaim_drains_until_a_pass_reclaims_nothing(monkeypatch):
    import asyncio

    from local_shell_mcp.webui import durable_state_reclaim as module

    calls = {"n": 0}

    def scripted(database, *, limit=module.BATCH_SIZE):
        calls["n"] += 1
        if calls["n"] == 1:
            return module.MIN_RECLAIMABLE_BYTES * 2
        if calls["n"] == 2:
            return module.MIN_RECLAIMABLE_BYTES - 1
        raise asyncio.CancelledError

    monkeypatch.setattr(module, "reclaim_duplicated_tool_images", scripted)
    monkeypatch.setattr(module, "MAINTENANCE_SECONDS", 0)
    monkeypatch.setattr(module.asyncio, "sleep", _no_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(module.serve_durable_state_reclaim(object()))
    # A productive pass keeps draining; a quiet one ends the cycle.
    assert calls["n"] == 3


def test_reclaim_keeps_serving_after_a_failed_pass(monkeypatch, caplog):
    import asyncio
    import logging

    from local_shell_mcp.webui import durable_state_reclaim as module

    calls = {"n": 0}

    def flaky(database, *, limit=module.BATCH_SIZE):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        raise asyncio.CancelledError

    monkeypatch.setattr(module, "reclaim_duplicated_tool_images", flaky)
    monkeypatch.setattr(module, "MAINTENANCE_SECONDS", 0)
    with (caplog.at_level(logging.ERROR, logger=module.log.name),
          pytest.raises(asyncio.CancelledError)):
        asyncio.run(module.serve_durable_state_reclaim(object()))
    # A failed pass is logged and retried; cancellation still propagates.
    assert calls["n"] == 2
    assert "Durable state reclaim failed" in caplog.text
