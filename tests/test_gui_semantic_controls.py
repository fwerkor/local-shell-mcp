from types import SimpleNamespace

import pytest

from local_shell_mcp.gui.base import GuiManager, GuiUnavailableError
from local_shell_mcp.gui.linux_atspi_helper import _semantic_action
from local_shell_mcp.tools import GuiAction, GuiStateResult, _format_gui_state_text


@pytest.mark.parametrize("kind", ["select", "expand", "collapse"])
def test_semantic_control_requires_element_without_coordinates(kind):
    for payload in ({"type": kind}, {"type": kind, "element_id": "e1", "x": 1}):
        with pytest.raises(ValueError, match=kind):
            GuiAction.model_validate(payload)
        with pytest.raises(ValueError, match=kind):
            GuiManager._validate_action_batch([payload])
    payload = {"type": kind, "element_id": "e1"}
    assert GuiAction.model_validate(payload).type == kind
    GuiManager._validate_action_batch([payload])


@pytest.mark.parametrize("kind,method", [("select", "Select"), ("expand", "Expand"), ("collapse", "Collapse")])
@pytest.mark.parametrize("supported", [True, False])
def test_windows_semantic_controls_never_focus(monkeypatch, kind, method, supported):
    from local_shell_mcp.gui import windows

    calls = []
    pattern = SimpleNamespace(**{method: lambda: calls.append(method)}) if supported else None
    locator = SimpleNamespace(GetSelectionItemPattern=lambda: pattern, GetExpandCollapsePattern=lambda: pattern)
    backend = windows.WindowsGuiBackend()
    monkeypatch.setattr(windows, "_automation", lambda: SimpleNamespace())
    monkeypatch.setattr(backend, "_resolve_element_locator", lambda *_: locator)
    monkeypatch.setattr(backend, "_find_window", lambda *_: pytest.fail("unexpected physical focus"))
    args = ({"id": "w"}, {"path": [0]}, {"type": kind})
    if supported:
        assert backend._perform_action_sync(*args) == {"semantic": True, "method": method}
        assert calls == [method]
    else:
        with pytest.raises(GuiUnavailableError, match=kind):
            backend._perform_action_sync(*args)
        assert calls == []


@pytest.mark.parametrize("kind,attribute,value", [("select", "AXSelected", True), ("expand", "AXExpanded", True), ("collapse", "AXExpanded", False)])
@pytest.mark.parametrize("supported", [True, False])
def test_macos_semantic_controls_never_focus(monkeypatch, kind, attribute, value, supported):
    from local_shell_mcp.gui import macos

    calls = []
    locator = object()

    def set_value(element, attr, val):
        calls.append((element, attr, val))
        return 0 if supported else 1

    ax = SimpleNamespace(AXIsProcessTrusted=lambda: True, AXUIElementSetAttributeValue=set_value)
    backend = macos.MacOSGuiBackend()
    monkeypatch.setattr(macos, "_native", lambda: (ax, object()))
    monkeypatch.setattr(backend, "_current_record", lambda window: window)
    monkeypatch.setattr(backend, "_resolve_ax_locator", lambda *_: locator)
    monkeypatch.setattr(backend, "_find_ax_window", lambda *_: pytest.fail("unexpected physical focus"))
    args = ({"id": "w"}, {"path": [0]}, {"type": kind})
    if supported:
        assert backend._perform_action_sync(*args) == {"semantic": True, "method": attribute}
    else:
        with pytest.raises(GuiUnavailableError, match=kind):
            backend._perform_action_sync(*args)
    assert calls == [(locator, attribute, value)]


@pytest.mark.parametrize("kind", ["select", "expand", "collapse"])
@pytest.mark.parametrize("supported", [True, False])
def test_atspi_semantic_controls_require_exact_native_action(monkeypatch, kind, supported):
    from local_shell_mcp.gui import linux_atspi_helper as helper

    calls = []
    names = ["click", kind] if supported else ["click"]
    iface = SimpleNamespace(get_n_actions=lambda: len(names), get_action_name=lambda index: names[index],
                            do_action=lambda index: calls.append(names[index]) or True)
    element = SimpleNamespace(get_action_iface=lambda: iface)
    monkeypatch.setattr(helper, "_resolve_window", lambda _: (None, object(), 0))
    monkeypatch.setattr(helper, "_resolve_path", lambda *_: element)
    monkeypatch.setattr(helper, "_accessible_id", lambda _: "observed")
    monkeypatch.setattr(helper, "_element_signature", lambda _: "fp")
    payload = {"window_id": "w", "locator": {"path": [0], "accessible_id": "observed", "fingerprint": "fp"},
               "action": {"type": kind}}
    if supported:
        assert _semantic_action(payload) == {"semantic": True, "method": kind}
        assert calls == [kind]
    else:
        with pytest.raises(ValueError, match=kind):
            _semantic_action(payload)
        assert calls == []


def test_text_observation_includes_native_control_metadata():
    metadata = GuiStateResult(ok=True, state_id="new", elements=[
        {"id": "e1", "role": "tree item", "name": "Folder", "actions": ["expand"], "focused": True, "depth": 2},
        {"id": "e2", "role": "label", "name": "Read only", "actionable": False, "enabled": False},
    ])
    text = _format_gui_state_text(metadata)
    assert 'actions=["expand"]' in text
    assert "[focused]" in text and "depth=2" in text
    assert "disabled, not actionable" in text


@pytest.mark.asyncio
async def test_linux_semantic_controls_only_dispatch_to_accessibility_helper(monkeypatch):
    from local_shell_mcp.gui import linux

    backend = linux.LinuxGuiBackend()
    calls = []
    monkeypatch.setattr(linux, "_desktop_environment", lambda: {"XDG_SESSION_TYPE": "x11"})

    def helper(payload, _env=None):
        calls.append(payload)
        return {"semantic": True}

    monkeypatch.setattr(backend, "_helper", helper)
    monkeypatch.setattr(backend, "_focus_window", lambda *_a, **_kw: pytest.fail("unexpected physical focus"))
    for kind in ("select", "expand", "collapse"):
        assert await backend.perform_action(
            {"id": "w"}, {"semantic": {"path": [0]}}, {"type": kind}
        ) == {"semantic": True}
    assert [payload["action"]["type"] for payload in calls] == ["select", "expand", "collapse"]
    assert all(payload["command"] == "semantic_action" for payload in calls)


@pytest.mark.asyncio
async def test_observation_distinguishes_locator_availability():
    from local_shell_mcp.gui.base import GuiSnapshot

    class Backend:
        name = "fixture"

        async def snapshot(self, *_args, **_kwargs):
            return GuiSnapshot(
                window={"id": "w", "bounds": {"x": 0, "y": 0, "width": 100, "height": 100}},
                elements=[{"id": "e1", "name": "Button"}, {"id": "e2", "name": "Label"}],
                locators={"e1": "native"},
            )

    result = await GuiManager(Backend()).snapshot("w", screenshot=False)
    assert [(row["id"], row["actionable"]) for row in result["elements"]] == [
        ("e1", True), ("e2", False),
    ]
