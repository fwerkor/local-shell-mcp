from __future__ import annotations

from local_shell_mcp.gui import delta
from local_shell_mcp.gui.delta import GuiElementDeltaCache


def _rows():
    return [{"id": f"e{i}", "name": f"Field {i}", "value": "a" * 100} for i in range(20)]


def _apply(previous, changed, metadata):
    rows = {row["id"]: row for row in previous}
    for element_id in metadata["removed_element_ids"]:
        del rows[element_id]
    rows.update({row["id"]: row for row in changed})
    return [rows[element_id] for element_id in metadata.get("element_order", rows)]


def test_delta_reconstructs_current_tree_and_order():
    cache = GuiElementDeltaCache()
    rows = _rows()
    assert cache.observe("a", ("window",), rows, None) == (rows, None)
    updated = [*rows]
    updated[3] = {**updated[3], "value": "new"}
    updated.pop(5)
    updated.insert(1, {"id": "new", "name": "inserted"})
    changed, metadata = cache.observe("b", ("window",), updated, "a")
    assert metadata is not None
    assert metadata["base_state_id"] == "a"
    assert metadata["removed_element_ids"] == ["e5"]
    assert metadata["element_count"] == len(updated)
    assert _apply(rows, changed, metadata) == updated
    unchanged, metadata = cache.observe("c", ("window",), updated, "b")
    assert unchanged == []
    assert metadata == {"base_state_id": "b", "removed_element_ids": [], "element_count": len(updated)}


def test_delta_scope_and_expiry_and_eviction(monkeypatch):
    now = 0.0
    monkeypatch.setattr(delta.time, "monotonic", lambda: now)
    cache = GuiElementDeltaCache(capacity=2, ttl_s=10)
    rows = _rows()
    cache.observe("a", ("alice", "window1"), rows, None)
    assert cache.observe("b", ("bob", "window1"), rows, "a") == (rows, None)
    assert cache.observe("c", ("alice", "window2"), rows, "a") == (rows, None)
    assert cache.observe("d", ("alice", "window1"), rows, "a") == (rows, None)
    now = 11.0
    assert cache.observe("e", ("alice", "window1"), rows, "d") == (rows, None)


def test_delta_falls_back_on_ambiguous_or_larger_payload():
    cache = GuiElementDeltaCache()
    rows = _rows()
    cache.observe("a", (), rows, None)
    duplicate = [rows[0], rows[0]]
    assert cache.observe("b", (), duplicate, "a") == (duplicate, None)
    assert cache.observe("bad", (), [{"name": "no ID"}], "a") == ([{"name": "no ID"}], None)
    assert cache.observe("c", (), [], "a") == ([], None)
    changed = [{**row, "name": "changed"} for row in rows]
    assert cache.observe("d", (), changed, "a") == (changed, None)


def test_tool_projection_delta_has_new_state_and_no_old_locator(monkeypatch):
    from local_shell_mcp import tools

    monkeypatch.setattr(tools, "_GUI_ELEMENT_DELTA_CACHE", GuiElementDeltaCache())
    rows = _rows()
    data = {"backend": "fake", "window": {"id": "w", "pid": 1}, "state_id": "old", "elements": rows}
    first = tools._gui_state_call_result(data, None, None, delta_scope=("owner",))
    assert "element_delta" not in first.structuredContent
    updated = [*rows]
    updated[2] = {**rows[2], "value": "updated"}
    second = tools._gui_state_call_result(
        {**data, "state_id": "new", "elements": updated}, None, None,
        delta_scope=("owner",), previous_state_id="old",
    )
    assert second.structuredContent["state_id"] == "new"
    assert second.structuredContent["elements"] == [updated[2]]
    assert second.structuredContent["element_delta"]["base_state_id"] == "old"
    assert "updated" in second.content[0].text
    assert "new state_id" in second.content[0].text
