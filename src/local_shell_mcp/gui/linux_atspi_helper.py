from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any

# The helper runs both as a package module and as a standalone script using
# the distribution's Python (which may not have the LSM dependencies).
if __package__:
    from .limits import (
        GUI_MAX_DEPTH,
        GUI_MAX_ELEMENT_ACTIONS,
        GUI_MAX_ELEMENT_TEXT_BYTES,
        GUI_MAX_ELEMENTS,
        GUI_MAX_ELEMENTS_TOTAL_BYTES,
        GUI_MAX_WINDOW_TEXT_BYTES,
        GUI_MAX_WINDOWS,
        GUI_MAX_WINDOWS_TOTAL_BYTES,
    )
    from .limits import (
        json_size as _json_size,
    )
    from .limits import (
        key_parts as _key_parts,
    )
    from .limits import (
        truncate_text as _truncate_text,
    )
else:
    from limits import (  # type: ignore[no-redef]
        GUI_MAX_DEPTH,
        GUI_MAX_ELEMENT_ACTIONS,
        GUI_MAX_ELEMENT_TEXT_BYTES,
        GUI_MAX_ELEMENTS,
        GUI_MAX_ELEMENTS_TOTAL_BYTES,
        GUI_MAX_WINDOW_TEXT_BYTES,
        GUI_MAX_WINDOWS,
        GUI_MAX_WINDOWS_TOTAL_BYTES,
    )
    from limits import (
        json_size as _json_size,
    )
    from limits import (
        key_parts as _key_parts,
    )
    from limits import (
        truncate_text as _truncate_text,
    )

Atspi: Any | None = None

GUI_MAX_ATSPI_SCAN = GUI_MAX_WINDOWS * 4
GUI_MAX_RESPONSE_BYTES = 256 * 1024

_KEYSYMS = {
    "BACKSPACE": 0xFF08,
    "TAB": 0xFF09,
    "ENTER": 0xFF0D,
    "RETURN": 0xFF0D,
    "ESC": 0xFF1B,
    "ESCAPE": 0xFF1B,
    "HOME": 0xFF50,
    "LEFT": 0xFF51,
    "UP": 0xFF52,
    "RIGHT": 0xFF53,
    "DOWN": 0xFF54,
    "PAGEUP": 0xFF55,
    "PAGEDOWN": 0xFF56,
    "END": 0xFF57,
    "DELETE": 0xFFFF,
    "SPACE": 0x20,
}

_MODIFIERS = {
    "SHIFT": 0xFFE1,
    "CTRL": 0xFFE3,
    "CONTROL": 0xFFE3,
    "ALT": 0xFFE9,
    "OPTION": 0xFFE9,
    "META": 0xFFEB,
    "SUPER": 0xFFEB,
    "WIN": 0xFFEB,
    "CMD": 0xFFEB,
    "COMMAND": 0xFFEB,
}


def _keysym(text: str) -> int:
    upper = text.upper()
    if upper in _KEYSYMS:
        return _KEYSYMS[upper]
    if len(text) != 1:
        raise ValueError(f"Unsupported AT-SPI key name: {text}")
    codepoint = ord(text)
    if codepoint <= 0xFF:
        return codepoint
    return 0x01000000 | codepoint



def _atspi() -> Any:
    global Atspi
    if Atspi is not None:
        return Atspi
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi as module
    except Exception as exc:
        raise RuntimeError(
            "AT-SPI Python bindings are unavailable. Install python3-gi and "
            f"gir1.2-atspi-2.0: {type(exc).__name__}: {exc}"
        ) from exc
    Atspi = module
    return module


def _bounds(obj: Any) -> dict[str, int]:
    try:
        component = obj.get_component_iface()
        if component is None:
            raise RuntimeError
        rect = component.get_extents(Atspi.CoordType.SCREEN)
        return {
            "x": int(rect.x),
            "y": int(rect.y),
            "width": max(0, int(rect.width)),
            "height": max(0, int(rect.height)),
        }
    except Exception:
        return {"x": 0, "y": 0, "width": 0, "height": 0}


def _state(obj: Any, state: Any) -> bool:
    try:
        return bool(obj.get_state_set().contains(state))
    except Exception:
        return False


def _apps() -> list[Any]:
    apps = []
    scanned = 0
    try:
        desktop_count = Atspi.get_desktop_count()
    except Exception:
        return apps
    for desktop_index in range(min(max(0, int(desktop_count)), GUI_MAX_WINDOWS)):
        try:
            desktop = Atspi.get_desktop(desktop_index)
            child_count = desktop.get_child_count()
        except Exception:
            continue
        for index in range(child_count):
            if scanned >= GUI_MAX_ATSPI_SCAN:
                return apps
            scanned += 1
            try:
                app = desktop.get_child_at_index(index)
            except Exception:
                continue
            if app is not None:
                apps.append(app)
    return apps


def _kscreen_monitors() -> list[dict[str, Any]]:
    doctor = shutil.which("kscreen-doctor")
    if not doctor:
        return []
    try:
        result = subprocess.run(
            [doctor, "-o"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []

    monitors: list[dict[str, Any]] = []
    blocks = re.split(r"(?=^Output:)", result.stdout, flags=re.MULTILINE)
    for block in blocks:
        if not block.startswith("Output:"):
            continue
        if len(monitors) >= GUI_MAX_WINDOWS:
            break
        if not re.search(r"\benabled\b", block) or not re.search(
            r"\bconnected\b", block
        ):
            continue
        geometry = re.search(
            r"Geometry:\s*(-?\d+),(-?\d+)\s+(\d+)x(\d+)",
            block,
        )
        if geometry is None:
            continue
        width = int(geometry.group(3))
        height = int(geometry.group(4))
        if width <= 0 or height <= 0:
            continue
        scale_match = re.search(r"Scale:\s*([0-9]+(?:\.[0-9]+)?)", block)
        output_match = re.match(r"Output:\s*(\d+)", block)
        monitors.append(
            {
                "index": int(output_match.group(1)) if output_match else len(monitors),
                "x": int(geometry.group(1)),
                "y": int(geometry.group(2)),
                "width": width,
                "height": height,
                "scale": float(scale_match.group(1)) if scale_match else 1.0,
                "primary": bool(re.search(r"\bprimary\b", block)),
            }
        )
    return monitors


def _monitors() -> list[dict[str, Any]]:
    try:
        import gi

        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk

        display = Gdk.Display.get_default()
        if display is not None:
            monitors = []
            for index in range(min(display.get_n_monitors(), GUI_MAX_WINDOWS)):
                monitor = display.get_monitor(index)
                geometry = monitor.get_geometry()
                monitors.append(
                    {
                        "index": index,
                        "x": int(geometry.x),
                        "y": int(geometry.y),
                        "width": int(geometry.width),
                        "height": int(geometry.height),
                        "scale": int(monitor.get_scale_factor()),
                        "primary": bool(monitor.is_primary()),
                    }
                )
            if monitors:
                return monitors
    except Exception:
        pass
    return _kscreen_monitors()


def _windows() -> list[tuple[Any, Any, int]]:
    result = []
    scanned = 0
    for app in _apps():
        try:
            app.get_process_id()
            count = app.get_child_count()
        except Exception:
            continue
        for index in range(count):
            if scanned >= GUI_MAX_ATSPI_SCAN:
                return result
            scanned += 1
            try:
                window = app.get_child_at_index(index)
                if window is None:
                    continue
                bounds = _bounds(window)
                role = str(window.get_role_name() or "")
            except Exception:
                continue
            if bounds["width"] <= 1 or bounds["height"] <= 1:
                continue
            if role not in {"frame", "dialog", "window", "application"} and index > 0:
                continue
            if not _window_is_visible(window):
                continue
            result.append((app, window, index))
            if len(result) >= GUI_MAX_WINDOWS:
                return result
    return result


def _window_is_visible(window: Any) -> bool:
    try:
        state_set = window.get_state_set()
    except Exception:
        return True
    state_type = getattr(Atspi, "StateType", None)
    if state_type is None:
        return True
    iconified = getattr(state_type, "ICONIFIED", None)
    if iconified is not None:
        with contextlib.suppress(Exception):
            if bool(state_set.contains(iconified)):
                return False
    showing = getattr(state_type, "SHOWING", None)
    if showing is not None:
        try:
            return bool(state_set.contains(showing))
        except Exception:
            return True
    return True


def _bounded_window_identity_text(value: Any) -> str | None:
    text = value if isinstance(value, str) else str(value or "")
    if (
        not text
        or len(text) > GUI_MAX_WINDOW_TEXT_BYTES
        or len(text.encode("utf-8")) > GUI_MAX_WINDOW_TEXT_BYTES
    ):
        return None
    return text


def _window_provider_identity(window: Any) -> str | None:
    try:
        accessible_id = _bounded_window_identity_text(window.get_accessible_id())
    except Exception:
        accessible_id = None
    if accessible_id is not None:
        return f"id\0{accessible_id}"

    try:
        application = getattr(window, "app", None)
        bus_name = _bounded_window_identity_text(
            getattr(application, "bus_name", "") if application is not None else ""
        )
        object_path = _bounded_window_identity_text(getattr(window, "path", ""))
    except Exception:
        return None
    if bus_name is None or object_path is None:
        return None
    return f"object\0{bus_name}\0{object_path}"


def _window_signature(window: Any) -> str | None:
    identity = _window_provider_identity(window)
    if identity is None:
        return None
    try:
        role = _truncate_text(
            window.get_role_name(),
            GUI_MAX_WINDOW_TEXT_BYTES,
        )
    except Exception:
        role = ""
    fingerprint = f"{identity}\0{role}"
    return hashlib.sha256(fingerprint.encode()).hexdigest()[:12]


def _accessible_id(obj: Any) -> str | None:
    try:
        raw_accessible_id = obj.get_accessible_id()
    except Exception:
        raw_accessible_id = ""
    accessible_id = (
        raw_accessible_id
        if isinstance(raw_accessible_id, str)
        else str(raw_accessible_id or "")
    )
    if (
        not accessible_id
        or len(accessible_id) > GUI_MAX_ELEMENT_TEXT_BYTES
        or len(accessible_id.encode("utf-8")) > GUI_MAX_ELEMENT_TEXT_BYTES
    ):
        return None
    return accessible_id


def _element_provider_identity(obj: Any) -> str | None:
    accessible_id = _accessible_id(obj)
    if accessible_id is not None:
        return f"id\0{accessible_id}"

    try:
        application = getattr(obj, "app", None)
        raw_bus_name = (
            getattr(application, "bus_name", "") if application is not None else ""
        )
        raw_object_path = getattr(obj, "path", "")
    except Exception:
        return None
    bus_name = raw_bus_name if isinstance(raw_bus_name, str) else str(raw_bus_name or "")
    object_path = (
        raw_object_path
        if isinstance(raw_object_path, str)
        else str(raw_object_path or "")
    )
    for value in (bus_name, object_path):
        if (
            not value
            or len(value) > GUI_MAX_ELEMENT_TEXT_BYTES
            or len(value.encode("utf-8")) > GUI_MAX_ELEMENT_TEXT_BYTES
        ):
            return None
    return f"object\0{bus_name}\0{object_path}"


def _element_signature(obj: Any) -> str | None:
    identity = _element_provider_identity(obj)
    if identity is None:
        return None
    try:
        role = _truncate_text(
            obj.get_role_name(),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        )
    except Exception:
        role = ""
    try:
        name = _truncate_text(
            obj.get_name(),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        )
    except Exception:
        name = ""
    bounds = _bounds(obj)
    fingerprint = (
        f"{identity}\0{role}\0{name}\0{bounds['x']}\0{bounds['y']}\0"
        f"{bounds['width']}\0{bounds['height']}"
    )
    return hashlib.sha256(fingerprint.encode()).hexdigest()[:16]


def _record(app: Any, window: Any, index: int) -> dict[str, Any]:
    del index
    pid = int(app.get_process_id())
    signature = _window_signature(window)
    if not signature:
        raise LookupError("AT-SPI window does not expose a stable provider identity")
    return {
        "id": f"atspi:{pid}:{signature}",
        "title": _truncate_text(window.get_name(), GUI_MAX_WINDOW_TEXT_BYTES),
        "app": _truncate_text(app.get_name(), GUI_MAX_WINDOW_TEXT_BYTES),
        "pid": pid,
        "bounds": _bounds(window),
    }


def _resolve_window(window_id: str) -> tuple[Any, Any, int]:
    parts = window_id.split(":")
    if len(parts) not in {3, 4} or parts[0] != "atspi":
        raise ValueError(f"Invalid AT-SPI window id: {window_id}")
    pid = int(parts[1])
    preferred_index: int | None
    signature: str | None
    if len(parts) == 4:
        preferred_index = int(parts[2])
        signature = parts[3]
    elif parts[2].isdigit():
        preferred_index = int(parts[2])
        signature = None
    else:
        preferred_index = None
        signature = parts[2]
    scanned = 0
    for app in _apps():
        try:
            if int(app.get_process_id()) != pid:
                continue
            count = app.get_child_count()
        except Exception:
            continue

        candidates = []
        for index in range(count):
            if scanned >= GUI_MAX_ATSPI_SCAN:
                break
            scanned += 1
            try:
                window = app.get_child_at_index(index)
            except Exception:
                continue
            if window is None:
                continue
            if signature is None:
                if preferred_index is not None and index == preferred_index:
                    return app, window, index
                continue
            if _window_signature(window) == signature:
                candidates.append((window, index))

        if signature is not None:
            if len(candidates) == 1:
                window, index = candidates[0]
                return app, window, index
            if len(candidates) > 1:
                raise LookupError(f"Window identity is ambiguous after reordering: {window_id}")
    raise LookupError(f"Window is no longer available: {window_id}")


def _resolve_path(window: Any, path: list[int]) -> Any:
    current = window
    for index in path:
        current = current.get_child_at_index(int(index))
        if current is None:
            raise LookupError("AT-SPI element path is no longer valid")
    return current


def _snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    app, window, window_index = _resolve_window(str(payload["window_id"]))
    max_elements = max(1, min(int(payload.get("max_elements", 300)), GUI_MAX_ELEMENTS))
    max_depth = max(1, min(int(payload.get("max_depth", 12)), GUI_MAX_DEPTH))
    include_elements = bool(payload.get("include_elements", True))
    elements = []
    locators = {}
    elements_bytes = 2
    if include_elements:
        queue: list[tuple[Any, list[int], int]] = [(window, [], 0)]
        while queue and len(elements) < max_elements:
            obj, path, depth = queue.pop(0)
            element_id = f"e{len(elements) + 1}"
            role = ""
            name = ""
            with contextlib.suppress(Exception):
                role = _truncate_text(obj.get_role_name(), GUI_MAX_ELEMENT_TEXT_BYTES)
            with contextlib.suppress(Exception):
                name = _truncate_text(obj.get_name(), GUI_MAX_ELEMENT_TEXT_BYTES)
            actions = []
            try:
                iface = obj.get_action_iface()
                if iface is not None:
                    action_count = max(0, min(int(iface.get_n_actions()), GUI_MAX_ELEMENT_ACTIONS))
                    actions = [
                        _truncate_text(
                            iface.get_action_name(i),
                            GUI_MAX_ELEMENT_TEXT_BYTES,
                        )
                        for i in range(action_count)
                    ]
            except Exception:
                pass
            identity = _element_provider_identity(obj)
            signature = _element_signature(obj)
            element = {
                "id": element_id,
                "role": role,
                "name": name,
                "bounds": _bounds(obj),
                "enabled": _state(obj, Atspi.StateType.ENABLED),
                "focused": _state(obj, Atspi.StateType.FOCUSED),
                "editable": _state(obj, Atspi.StateType.EDITABLE),
                "actions": actions if signature is not None else [],
                "depth": depth,
            }
            extra = _json_size(element) + (1 if elements else 0)
            if elements_bytes + extra > GUI_MAX_ELEMENTS_TOTAL_BYTES:
                break
            elements.append(element)
            elements_bytes += extra
            if signature is not None and identity is not None:
                locators[element_id] = {
                    "path": path,
                    "identity": identity,
                    "accessible_id": _accessible_id(obj) or "",
                    "fingerprint": signature,
                }
            if depth >= max_depth:
                continue
            try:
                child_count = obj.get_child_count()
            except Exception:
                child_count = 0
            remaining = max(0, max_elements - len(elements) - len(queue))
            for child_index in range(min(child_count, remaining)):
                try:
                    child = obj.get_child_at_index(child_index)
                except Exception:
                    child = None
                if child is not None:
                    queue.append((child, [*path, child_index], depth + 1))
    return {
        "window": _record(app, window, window_index),
        "elements": elements,
        "locators": locators,
    }


def _resolve_locator(payload: dict[str, Any]) -> dict[str, Any]:
    _app, window, _window_index = _resolve_window(str(payload["window_id"]))
    raw_locator = payload.get("locator", {})
    if isinstance(raw_locator, dict):
        locator = [int(value) for value in raw_locator.get("path", [])]
        expected_identity = str(raw_locator.get("identity") or "")
        expected_accessible_id = str(raw_locator.get("accessible_id") or "")
        expected_fingerprint = str(raw_locator.get("fingerprint") or "")
    else:
        locator = [int(value) for value in raw_locator]
        expected_identity = ""
        expected_accessible_id = ""
        expected_fingerprint = ""
    obj = _resolve_path(window, locator)
    if isinstance(raw_locator, dict):
        if expected_identity:
            if _element_provider_identity(obj) != expected_identity:
                raise LookupError("AT-SPI target element changed since observation")
        else:
            current_accessible_id = _accessible_id(obj)
            if (
                not expected_accessible_id
                or current_accessible_id != expected_accessible_id
            ):
                raise LookupError("AT-SPI target element changed since observation")
    if expected_fingerprint and _element_signature(obj) != expected_fingerprint:
        raise LookupError("AT-SPI target element changed since observation")
    return {"bounds": _bounds(obj)}


def _assert_fresh(payload: dict[str, Any]) -> None:
    raw_deadline = payload.get("_observation_deadline")
    if raw_deadline is None:
        action = payload.get("action")
        if isinstance(action, dict):
            raw_deadline = action.get("_observation_deadline")
    if raw_deadline is None:
        return
    try:
        deadline = float(raw_deadline)
    except (TypeError, ValueError):
        raise LookupError("GUI observation deadline is invalid") from None
    if time.monotonic() > deadline:
        raise LookupError("GUI observation expired before native input")


def _report_input_progress(payload: dict[str, Any], event: dict[str, Any]) -> None:
    raw_fd = payload.get("_progress_fd")
    if raw_fd is None:
        return
    try:
        fd = int(raw_fd)
    except (TypeError, ValueError):
        return
    encoded = (
        json.dumps(event, separators=(",", ":"), ensure_ascii=True) + "\n"
    ).encode("ascii")
    os.write(fd, encoded)


def _semantic_action(payload: dict[str, Any]) -> dict[str, Any]:
    _app, window, _window_index = _resolve_window(str(payload["window_id"]))
    raw_locator = payload.get("locator", {})
    if isinstance(raw_locator, dict):
        locator = [int(value) for value in raw_locator.get("path", [])]
        expected_identity = str(raw_locator.get("identity") or "")
        expected_accessible_id = str(raw_locator.get("accessible_id") or "")
        expected_fingerprint = str(raw_locator.get("fingerprint") or "")
    else:
        locator = [int(value) for value in raw_locator]
        expected_identity = ""
        expected_accessible_id = ""
        expected_fingerprint = ""
    obj = _resolve_path(window, locator)
    if isinstance(raw_locator, dict):
        if expected_identity:
            if _element_provider_identity(obj) != expected_identity:
                raise LookupError("AT-SPI target element changed since observation")
        else:
            current_accessible_id = _accessible_id(obj)
            if (
                not expected_accessible_id
                or current_accessible_id != expected_accessible_id
            ):
                raise LookupError("AT-SPI target element changed since observation")
    if expected_fingerprint and _element_signature(obj) != expected_fingerprint:
        raise LookupError("AT-SPI target element changed since observation")
    action = payload["action"]
    kind = str(action["type"])

    if kind == "focus":
        active_state = getattr(Atspi.StateType, "ACTIVE", None)
        if obj is window and active_state is not None and _state(window, active_state):
            _assert_fresh(payload)
            return {"semantic": True, "already_active": True}
        component = obj.get_component_iface()
        if component is None:
            raise RuntimeError("AT-SPI target cannot be focused")
        _assert_fresh(payload)
        if not component.grab_focus():
            raise RuntimeError("AT-SPI target cannot be focused")
        return {"semantic": True}

    if kind == "set_value":
        editable = obj.get_editable_text_iface()
        if editable is None:
            raise ValueError("Target element does not support AT-SPI EditableText")
        _assert_fresh(payload)
        if not editable.set_text_contents(str(action.get("text", ""))):
            raise RuntimeError("AT-SPI EditableText rejected the new value")
        return {"semantic": True}

    if kind in {"click", "select", "expand", "collapse"}:
        iface = obj.get_action_iface()
        if iface is None:
            raise ValueError("Target element has no AT-SPI action interface")
        count = min(
            max(0, int(iface.get_n_actions())),
            GUI_MAX_ELEMENT_ACTIONS,
        )
        if count <= 0:
            raise ValueError("Target element has no AT-SPI actions")
        preferred = {"click", "press", "activate", "jump", "open"} if kind == "click" else {kind}
        chosen: int | None = None
        chosen_name = ""
        alternatives: dict[str, int] = {}
        for index in range(count):
            name = str(iface.get_action_name(index) or "").lower()
            if name in preferred:
                chosen = index
                chosen_name = name
                break
            if name in {"select", "expand", "collapse"}:
                alternatives.setdefault(name, index)
        if chosen is None and kind == "click" and action.get("_auto_semantic"):
            states = getattr(Atspi, "StateType", None)
            expandable = getattr(states, "EXPANDABLE", None)
            expanded = getattr(states, "EXPANDED", None)
            if expandable is not None and expanded is not None:
                # A failed state query is not evidence that a node is collapsed.
                with contextlib.suppress(Exception):
                    state_set = obj.get_state_set()
                    if state_set.contains(expandable):
                        name = "collapse" if state_set.contains(expanded) else "expand"
                        if name in alternatives:
                            chosen, chosen_name = alternatives[name], name
            if chosen is None and "select" in alternatives:
                chosen, chosen_name = alternatives["select"], "select"
        if chosen is None:
            if kind == "click":
                raise ValueError("Target element has no preferred AT-SPI activation action")
            raise ValueError(f"Target element has no AT-SPI {kind} action")
        _assert_fresh(payload)
        if not iface.do_action(chosen):
            raise RuntimeError("AT-SPI action failed")
        return {
            "semantic": True,
            "method": chosen_name or "action",
        }

    raise ValueError(f"Unsupported semantic AT-SPI action: {kind}")


def _focus_keyboard_target(payload: dict[str, Any]) -> None:
    window_id = str(payload.get("window_id") or "")
    if not window_id:
        raise ValueError("keyboard synthesis requires window_id")
    raw_locator = payload.get("locator")
    _semantic_action(
        {
            "window_id": window_id,
            "locator": raw_locator if raw_locator is not None else [],
            "action": {
                "type": "focus",
                "_observation_deadline": payload.get("_observation_deadline"),
            },
        }
    )

    _app, window, _window_index = _resolve_window(window_id)
    if raw_locator is None:
        obj = window
    elif isinstance(raw_locator, dict):
        locator = [int(value) for value in raw_locator.get("path", [])]
        obj = _resolve_path(window, locator)
        expected_identity = str(raw_locator.get("identity") or "")
        expected_accessible_id = str(raw_locator.get("accessible_id") or "")
        expected_fingerprint = str(raw_locator.get("fingerprint") or "")
        if expected_identity:
            identity_matches = _element_provider_identity(obj) == expected_identity
        else:
            identity_matches = bool(expected_accessible_id) and (
                _accessible_id(obj) == expected_accessible_id
            )
        if not identity_matches or (
            expected_fingerprint
            and _element_signature(obj) != expected_fingerprint
        ):
            raise LookupError("AT-SPI target element changed since observation")
    else:
        obj = _resolve_path(window, [int(value) for value in raw_locator])

    if not _state(obj, Atspi.StateType.FOCUSED):
        raise RuntimeError("AT-SPI keyboard target did not remain focused")
    _assert_fresh(payload)


def _bounds_tuple(bounds: Any) -> tuple[int, int, int, int]:
    if not isinstance(bounds, dict):
        return (0, 0, 0, 0)
    return tuple(
        int(bounds.get(key, 0) or 0)
        for key in ("x", "y", "width", "height")
    )


def _prepare_pointer_target(payload: dict[str, Any]) -> dict[str, int]:
    window_id = str(payload.get("window_id") or "")
    if not window_id:
        raise ValueError("pointer synthesis requires window_id")
    expected_bounds = payload.get("window_bounds")
    if not isinstance(expected_bounds, dict):
        raise ValueError("pointer synthesis requires window_bounds")

    _app, window, _window_index = _resolve_window(window_id)
    if _bounds_tuple(_bounds(window)) != _bounds_tuple(expected_bounds):
        raise LookupError("AT-SPI target window changed since observation")
    component = window.get_component_iface()
    if component is None:
        raise RuntimeError("AT-SPI target window cannot be focused")
    _assert_fresh(payload)
    if not component.grab_focus():
        raise RuntimeError("AT-SPI target window cannot be focused")

    _app, window, _window_index = _resolve_window(window_id)
    current_bounds = _bounds(window)
    if _bounds_tuple(current_bounds) != _bounds_tuple(expected_bounds):
        raise LookupError("AT-SPI target window changed while focusing")

    raw_locator = payload.get("locator")
    if raw_locator is not None:
        if not isinstance(raw_locator, dict):
            raise LookupError("AT-SPI target locator is invalid")
        locator = [int(value) for value in raw_locator.get("path", [])]
        obj = _resolve_path(window, locator)
        expected_identity = str(raw_locator.get("identity") or "")
        expected_accessible_id = str(raw_locator.get("accessible_id") or "")
        expected_fingerprint = str(raw_locator.get("fingerprint") or "")
        if expected_identity:
            identity_matches = _element_provider_identity(obj) == expected_identity
        else:
            identity_matches = bool(expected_accessible_id) and (
                _accessible_id(obj) == expected_accessible_id
            )
        if not identity_matches or (
            expected_fingerprint
            and _element_signature(obj) != expected_fingerprint
        ):
            raise LookupError("AT-SPI target element changed since observation")
    _assert_fresh(payload)
    return current_bounds


def _release_inputs(payload: dict[str, Any]) -> dict[str, Any]:
    pressed = payload.get("pressed")
    if not isinstance(pressed, list):
        return {"released": 0}
    released = 0
    for item in reversed(pressed[:200]):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        if kind == "mouse":
            try:
                button = int(item["button"])
                x = int(item["x"])
                y = int(item["y"])
            except (KeyError, TypeError, ValueError):
                continue
            with contextlib.suppress(Exception):
                if Atspi.generate_mouse_event(x, y, f"b{button}r"):
                    released += 1
        elif kind == "key":
            try:
                symbol = int(item["symbol"])
            except (KeyError, TypeError, ValueError):
                continue
            with contextlib.suppress(Exception):
                if Atspi.generate_keyboard_event(
                    symbol,
                    None,
                    Atspi.KeySynthType.RELEASE,
                ):
                    released += 1
    return {"released": released}


def _mouse_transition(name: str) -> tuple[int, str] | None:
    if len(name) < 3 or name[0] != "b" or name[-1] not in {"p", "r"}:
        return None
    try:
        button = int(name[1:-1])
    except ValueError:
        return None
    if button <= 0:
        return None
    return button, "press" if name[-1] == "p" else "release"


def _raw(payload: dict[str, Any]) -> dict[str, Any]:
    kind = str(payload["kind"])

    if kind == "bound_pointer":
        window_bounds = _prepare_pointer_target(payload)
        events = payload.get("events")
        if not isinstance(events, list) or not events or len(events) > 200:
            raise ValueError("bound_pointer requires 1..200 events")
        left = int(window_bounds["x"])
        top = int(window_bounds["y"])
        right = left + int(window_bounds["width"])
        bottom = top + int(window_bounds["height"])
        pressed_buttons: dict[int, tuple[int, int]] = {}
        last_x, last_y = left, top
        generated = 0
        try:
            for event in events:
                if not isinstance(event, dict):
                    raise ValueError("bound_pointer events must be objects")
                x = int(event["x"])
                y = int(event["y"])
                name = str(event["event"])
                if not (left <= x < right and top <= y < bottom):
                    raise LookupError(
                        "Pointer target moved outside the selected window"
                    )
                _assert_fresh(payload)
                if not Atspi.generate_mouse_event(x, y, name):
                    raise RuntimeError("AT-SPI mouse synthesis failed")
                generated += 1
                last_x, last_y = x, y

                transition = _mouse_transition(name)
                if transition is not None:
                    button, state = transition
                    if state == "press":
                        pressed_buttons[button] = (x, y)
                        _report_input_progress(
                            payload,
                            {
                                "kind": "mouse",
                                "button": button,
                                "x": x,
                                "y": y,
                                "state": "press",
                            },
                        )
                    else:
                        _report_input_progress(
                            payload,
                            {
                                "kind": "mouse",
                                "button": button,
                                "x": x,
                                "y": y,
                                "state": "release",
                            },
                        )
                        pressed_buttons.pop(button, None)
                elif name == "abs" and pressed_buttons:
                    for button in list(pressed_buttons):
                        pressed_buttons[button] = (x, y)
                        _report_input_progress(
                            payload,
                            {
                                "kind": "mouse",
                                "button": button,
                                "x": x,
                                "y": y,
                                "state": "move",
                            },
                        )
        finally:
            for button, _point in reversed(list(pressed_buttons.items())):
                with contextlib.suppress(Exception):
                    if Atspi.generate_mouse_event(
                        last_x,
                        last_y,
                        f"b{button}r",
                    ):
                        _report_input_progress(
                            payload,
                            {
                                "kind": "mouse",
                                "button": button,
                                "x": last_x,
                                "y": last_y,
                                "state": "release",
                            },
                        )
        return {"generated": True, "events": generated}

    if kind == "mouse":
        x = int(payload["x"])
        y = int(payload["y"])
        name = str(payload["event"])
        _assert_fresh(payload)
        ok = Atspi.generate_mouse_event(x, y, name)
        if not ok:
            raise RuntimeError("AT-SPI mouse synthesis failed")
        transition = _mouse_transition(name)
        if transition is not None:
            button, state = transition
            _report_input_progress(
                payload,
                {
                    "kind": "mouse",
                    "button": button,
                    "x": x,
                    "y": y,
                    "state": state,
                },
            )
        return {"generated": True}

    if kind == "mouse_sequence":
        events = payload.get("events")
        if not isinstance(events, list) or not events or len(events) > 200:
            raise ValueError("mouse_sequence requires 1..200 events")
        pressed_buttons: dict[int, tuple[int, int]] = {}
        last_x = 0
        last_y = 0
        try:
            for event in events:
                if not isinstance(event, dict):
                    raise ValueError("mouse_sequence events must be objects")
                x = int(event["x"])
                y = int(event["y"])
                name = str(event["event"])
                _assert_fresh(payload)
                if not Atspi.generate_mouse_event(x, y, name):
                    raise RuntimeError("AT-SPI mouse synthesis failed")
                last_x, last_y = x, y
                transition = _mouse_transition(name)
                if transition is not None:
                    button, state = transition
                    if state == "press":
                        pressed_buttons[button] = (x, y)
                    else:
                        pressed_buttons.pop(button, None)
                    _report_input_progress(
                        payload,
                        {
                            "kind": "mouse",
                            "button": button,
                            "x": x,
                            "y": y,
                            "state": state,
                        },
                    )
                elif name == "abs" and pressed_buttons:
                    for button in list(pressed_buttons):
                        pressed_buttons[button] = (x, y)
                        _report_input_progress(
                            payload,
                            {
                                "kind": "mouse",
                                "button": button,
                                "x": x,
                                "y": y,
                                "state": "move",
                            },
                        )
        finally:
            for button in reversed(list(pressed_buttons)):
                with contextlib.suppress(Exception):
                    if Atspi.generate_mouse_event(
                        last_x,
                        last_y,
                        f"b{button}r",
                    ):
                        _report_input_progress(
                            payload,
                            {
                                "kind": "mouse",
                                "button": button,
                                "x": last_x,
                                "y": last_y,
                                "state": "release",
                            },
                        )
        return {"generated": True, "events": len(events)}

    if kind == "text":
        _focus_keyboard_target(payload)
        text = str(payload.get("text", ""))
        _assert_fresh(payload)
        ok = Atspi.generate_keyboard_event(0, text, Atspi.KeySynthType.STRING)
        if not ok:
            raise RuntimeError("AT-SPI text synthesis failed")
        return {"generated": True, "characters": len(text)}

    if kind == "key_chord":
        _focus_keyboard_target(payload)
        parts = _key_parts(payload.get("keys"))
        modifiers: list[int] = []
        ordinary: list[int] = []
        for part in parts:
            symbol = _MODIFIERS.get(part.upper())
            if symbol is not None:
                modifiers.append(symbol)
                continue
            key = part.lower() if len(part) == 1 and part.isalpha() else part
            ordinary.append(_keysym(key))
        if len(ordinary) != 1:
            raise ValueError("key action requires exactly one non-modifier key")

        pressed: list[int] = []
        try:
            for symbol in modifiers:
                _assert_fresh(payload)
                if not Atspi.generate_keyboard_event(
                    symbol,
                    None,
                    Atspi.KeySynthType.PRESS,
                ):
                    raise RuntimeError("AT-SPI key press synthesis failed")
                pressed.append(symbol)
                _report_input_progress(
                    payload,
                    {"kind": "key", "symbol": symbol, "state": "press"},
                )

            ordinary_symbol = ordinary[0]
            _assert_fresh(payload)
            if not Atspi.generate_keyboard_event(
                ordinary_symbol,
                None,
                Atspi.KeySynthType.PRESS,
            ):
                raise RuntimeError("AT-SPI key press synthesis failed")
            pressed.append(ordinary_symbol)
            _report_input_progress(
                payload,
                {"kind": "key", "symbol": ordinary_symbol, "state": "press"},
            )

            _assert_fresh(payload)
            if not Atspi.generate_keyboard_event(
                ordinary_symbol,
                None,
                Atspi.KeySynthType.RELEASE,
            ):
                raise RuntimeError("AT-SPI key release synthesis failed")
            _report_input_progress(
                payload,
                {"kind": "key", "symbol": ordinary_symbol, "state": "release"},
            )
            pressed.pop()
        finally:
            for symbol in reversed(pressed):
                with contextlib.suppress(Exception):
                    if Atspi.generate_keyboard_event(
                        symbol,
                        None,
                        Atspi.KeySynthType.RELEASE,
                    ):
                        _report_input_progress(
                            payload,
                            {"kind": "key", "symbol": symbol, "state": "release"},
                        )
        return {"generated": True, "keys": parts}

    if kind == "keysym":
        _assert_fresh(payload)
        ok = Atspi.generate_keyboard_event(
            int(payload["keysym"]),
            None,
            Atspi.KeySynthType.SYM,
        )
        if not ok:
            raise RuntimeError("AT-SPI key synthesis failed")
        return {"generated": True}

    raise ValueError(f"Unsupported raw AT-SPI action: {kind}")


def _main(payload: dict[str, Any]) -> dict[str, Any]:
    _atspi()
    command = str(payload.get("command") or "")
    if command == "list":
        windows = []
        windows_bytes = 2
        for app, window, index in _windows():
            try:
                record = _record(app, window, index)
            except Exception:
                continue
            extra = _json_size(record) + (1 if windows else 0)
            if windows_bytes + extra > GUI_MAX_WINDOWS_TOTAL_BYTES:
                break
            windows.append(record)
            windows_bytes += extra
            if len(windows) >= GUI_MAX_WINDOWS:
                break
        return {"windows": windows, "monitors": _monitors()}
    if command == "snapshot":
        return _snapshot(payload)
    if command == "semantic_action":
        return _semantic_action(payload)
    if command == "resolve_locator":
        return _resolve_locator(payload)
    if command == "raw":
        return _raw(payload)
    if command == "release_inputs":
        return _release_inputs(payload)
    raise ValueError(f"Unknown helper command: {command}")


def main() -> int:
    try:
        request = json.loads(sys.stdin.read() or "{}")
        response = {"ok": True, "data": _main(request)}
        code = 0
    except Exception as exc:
        detail = _truncate_text(
            f"{type(exc).__name__}: {exc}",
            GUI_MAX_ELEMENT_TEXT_BYTES * 4,
        )
        response = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": detail,
        }
        code = 2
    encoded = json.dumps(response, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > GUI_MAX_RESPONSE_BYTES:
        response = {
            "ok": False,
            "error_type": "ValueError",
            "error": "ValueError: AT-SPI helper response exceeds the safe size budget",
        }
        code = 2
        encoded = json.dumps(response, ensure_ascii=False)
    print(encoded)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
