from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from PIL import Image

from ..worker_compat import remove_prefix, strict_zip, to_thread
from .base import (
    GUI_MAX_CAPTURE_DIMENSION,
    GUI_MAX_CAPTURE_PIXELS,
    GUI_MAX_WINDOW_TEXT_BYTES,
    GUI_MAX_WINDOWS,
    GuiSnapshot,
    GuiStaleStateError,
    GuiUnavailableError,
    _assert_action_fresh,
    _bounds_tuple,
    display_screenshot_path,
    quantize_scroll_amount,
)
from .linux_portal import PortalDesktop, portal_screenshot

_DESKTOP_ENV_KEYS = {
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
}

_HELPER_PYTHON: str | None = None


def _desktop_environment() -> dict[str, str]:
    env = dict(os.environ)
    if shutil.which("systemctl"):
        try:
            result = subprocess.run(
                ["systemctl", "--user", "show-environment"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            for key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
                env.pop(key, None)
            for line in result.stdout.splitlines():
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key in _DESKTOP_ENV_KEYS and value:
                    env[key] = value
    return env


def _session_type(env: dict[str, str]) -> str:
    explicit = env.get("XDG_SESSION_TYPE", "").lower()
    if explicit in {"wayland", "x11"}:
        return explicit
    if env.get("WAYLAND_DISPLAY"):
        return "wayland"
    if env.get("DISPLAY"):
        return "x11"
    return "unknown"


def _helper_path() -> Path:
    return Path(__file__).with_name("linux_atspi_helper.py")


def _helper_python(env: dict[str, str]) -> str:
    global _HELPER_PYTHON
    if _HELPER_PYTHON is not None:
        return _HELPER_PYTHON

    candidates = [sys.executable, "/usr/bin/python3"]
    found = shutil.which("python3")
    if found:
        candidates.append(found)
    checked = set()
    for candidate in candidates:
        if not candidate or candidate in checked or not Path(candidate).exists():
            continue
        checked.add(candidate)
        result = subprocess.run(
            [
                candidate,
                "-c",
                (
                    "import gi; gi.require_version('Atspi','2.0'); "
                    "from gi.repository import Atspi; print(Atspi.get_desktop_count())"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
        if result.returncode == 0:
            _HELPER_PYTHON = candidate
            return candidate
    raise GuiUnavailableError(
        "Linux GUI accessibility requires AT-SPI Python bindings. Install python3-gi "
        "and gir1.2-atspi-2.0 in the desktop session."
    )


class _SemanticActionUnavailableError(GuiUnavailableError):
    """Raised only when an AT-SPI element lacks a semantic click action."""


def _pressed_inputs_from_progress(raw: bytes) -> list[dict[str, Any]]:
    active: dict[tuple[str, int], dict[str, Any]] = {}
    for line in raw.splitlines()[:512]:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("kind") or "")
        state = str(event.get("state") or "")
        try:
            if kind == "mouse":
                identity = ("mouse", int(event["button"]))
                record = {
                    "kind": "mouse",
                    "button": int(event["button"]),
                    "x": int(event["x"]),
                    "y": int(event["y"]),
                }
            elif kind == "key":
                identity = ("key", int(event["symbol"]))
                record = {"kind": "key", "symbol": int(event["symbol"])}
            else:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if state in {"press", "move"}:
            active[identity] = record
        elif state == "release":
            active.pop(identity, None)
    return list(active.values())


def _run_helper(payload: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    argv = [_helper_python(env), str(_helper_path())]
    run_payload = dict(payload)
    progress_read = -1
    progress_write = -1
    run_kwargs: dict[str, Any] = {}
    if payload.get("command") == "raw":
        progress_read, progress_write = os.pipe()
        run_payload["_progress_fd"] = progress_write
        run_kwargs["pass_fds"] = (progress_write,)

    try:
        result = subprocess.run(
            argv,
            input=json.dumps(run_payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=env,
            **run_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        if progress_write >= 0:
            os.close(progress_write)
            progress_write = -1
        pressed: list[dict[str, Any]] = []
        if progress_read >= 0:
            with contextlib.suppress(OSError):
                pressed = _pressed_inputs_from_progress(os.read(progress_read, 64 * 1024))
        if pressed:
            cleanup = {
                "command": "release_inputs",
                "pressed": pressed,
            }
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    argv,
                    input=json.dumps(cleanup, ensure_ascii=False),
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                    env=env,
                )
        raise GuiUnavailableError("AT-SPI helper timed out") from exc
    finally:
        if progress_write >= 0:
            with contextlib.suppress(OSError):
                os.close(progress_write)
        if progress_read >= 0:
            with contextlib.suppress(OSError):
                os.close(progress_read)

    stdout = result.stdout.strip().splitlines()
    response = None
    if stdout:
        try:
            response = json.loads(stdout[-1])
        except json.JSONDecodeError:
            response = None
    if not isinstance(response, dict):
        detail = (result.stderr or result.stdout or "").strip()
        raise GuiUnavailableError(f"AT-SPI helper failed: {detail or result.returncode}")
    if not response.get("ok"):
        message = str(response.get("error") or "AT-SPI helper failed")
        error_type = str(response.get("error_type") or "")
        if error_type == "LookupError":
            raise GuiStaleStateError(message)
        if error_type == "ValueError" and (
            "no AT-SPI action interface" in message
            or "no AT-SPI actions" in message
            or "no preferred AT-SPI activation action" in message
        ):
            raise _SemanticActionUnavailableError(message)
        raise GuiUnavailableError(message)
    data = response.get("data")
    return data if isinstance(data, dict) else {}


def _window_center(bounds: dict[str, Any]) -> tuple[int, int]:
    return (
        int(bounds["x"]) + int(bounds["width"]) // 2,
        int(bounds["y"]) + int(bounds["height"]) // 2,
    )


def _is_kde_wayland(env: dict[str, str]) -> bool:
    desktop = str(env.get("XDG_CURRENT_DESKTOP") or "").upper()
    return _session_type(env) == "wayland" and "KDE" in desktop


def _kde_wayland_window_geometries_sync(
    env: dict[str, str],
) -> list[dict[str, Any]]:
    qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
    journalctl = shutil.which("journalctl")
    if not qdbus or not journalctl:
        return []

    marker = f"LSM_KWIN_GEOMETRY_{uuid.uuid4().hex}:"
    script_name = f"lsm-geometry-{uuid.uuid4().hex}"
    script = f"""var marker = {json.dumps(marker)};
var windows = [];
if ("stackingOrder" in workspace && workspace.stackingOrder) {{
    windows = workspace.stackingOrder;
}} else if (typeof workspace.clientList === "function") {{
    windows = workspace.clientList();
}}
var active = ("activeWindow" in workspace) ? workspace.activeWindow : workspace.activeClient;
for (var i = windows.length - 1; i >= 0; --i) {{
    var w = windows[i];
    if (!(w.normalWindow || w.dialog || w.utility)) {{
        continue;
    }}
    var g = w.clientGeometry;
    if (!g) {{
        continue;
    }}
    console.info(marker + JSON.stringify({{
        pid: Number(w.pid),
        title: String(w.caption || ""),
        internal_id: String(w.internalId || ""),
        app: String(w.desktopFileName || w.resourceClass || w.resourceName || ""),
        minimized: Boolean(w.minimized),
        active: w === active,
        x: Math.round(g.x),
        y: Math.round(g.y),
        width: Math.round(g.width),
        height: Math.round(g.height)
    }}));
}}
"""
    fd, raw_path = tempfile.mkstemp(prefix="lsm-kwin-geometry-", suffix=".js")
    path = Path(raw_path)
    try:
        fchmod = getattr(os, "fchmod", None)
        if callable(fchmod):
            fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(script)
        fd = -1
        load = subprocess.run(
            [
                qdbus,
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting.loadScript",
                str(path),
                script_name,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
        if load.returncode != 0:
            return []
        try:
            script_id = int(load.stdout.strip())
        except ValueError:
            return []
        if script_id < 0:
            return []
        started = subprocess.run(
            [
                qdbus,
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting.start",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
        if started.returncode != 0:
            return []
        time.sleep(0.08)
        logs = subprocess.run(
            [journalctl, "--user", "-n", "400", "--no-pager", "-o", "cat"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
        if logs.returncode != 0:
            return []
        records: list[dict[str, Any]] = []
        for line in logs.stdout.splitlines():
            if marker not in line:
                continue
            payload = line.split(marker, 1)[1].strip()
            try:
                item = json.loads(payload)
                pid = int(item.get("pid") or 0)
                bounds = {key: int(item.get(key) or 0) for key in ("x", "y", "width", "height")}
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if (
                pid <= 0
                or bounds["width"] <= 0
                or bounds["height"] <= 0
                or bounds["width"] > GUI_MAX_CAPTURE_DIMENSION
                or bounds["height"] > GUI_MAX_CAPTURE_DIMENSION
            ):
                continue
            records.append(
                {
                    "pid": pid,
                    "title": str(item.get("title") or "")[:GUI_MAX_WINDOW_TEXT_BYTES],
                    "internal_id": str(item.get("internal_id") or "")[:GUI_MAX_WINDOW_TEXT_BYTES],
                    "app": str(item.get("app") or "")[:GUI_MAX_WINDOW_TEXT_BYTES],
                    "minimized": bool(item.get("minimized")),
                    "active": bool(item.get("active")),
                    "bounds": bounds,
                }
            )
        return records[: GUI_MAX_WINDOWS * 4]
    except (OSError, subprocess.SubprocessError):
        return []
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [
                    qdbus,
                    "org.kde.KWin",
                    "/Scripting",
                    "org.kde.kwin.Scripting.unloadScript",
                    script_name,
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                env=env,
            )
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def _match_kde_wayland_geometry(
    window: dict[str, Any],
    geometries: list[dict[str, Any]],
) -> dict[str, int] | None:
    try:
        pid = int(window.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    bounds = window.get("bounds")
    old = _bounds_tuple(bounds)
    if pid <= 0 or old is None:
        return None
    old_x, old_y, old_width, old_height = old
    title = str(window.get("title") or "")

    candidates = [item for item in geometries if int(item.get("pid") or 0) == pid]
    if title:
        titled = [item for item in candidates if str(item.get("title") or "") == title]
        if titled:
            candidates = titled
    sized = []
    for item in candidates:
        current = _bounds_tuple(item.get("bounds"))
        if current is None:
            continue
        _x, _y, width, height = current
        if abs(width - old_width) <= 8 and abs(height - old_height) <= 8:
            sized.append(item)
    if not sized:
        return None
    candidates = sized
    if len(candidates) > 1:
        positioned = []
        for item in candidates:
            current = _bounds_tuple(item.get("bounds"))
            if current is None:
                continue
            x, y, _width, _height = current
            if abs(x - old_x) <= 24 and abs(y - old_y) <= 24:
                positioned.append(item)
        if len(positioned) == 1:
            candidates = positioned
    if len(candidates) != 1:
        return None
    matched = candidates[0].get("bounds")
    if not isinstance(matched, dict):
        return None
    return {key: int(matched[key]) for key in ("x", "y", "width", "height")}


def _kwin_public_id(internal_id: str) -> str | None:
    value = internal_id.strip().strip("{}")
    if (
        len(value) != 36
        or any(ch not in "0123456789abcdefABCDEF-" for ch in value)
        or value.count("-") != 4
    ):
        return None
    return f"kwin:{value.lower()}"


def _match_atspi_window_for_kwin(
    kwin: dict[str, Any],
    atspi_windows: list[dict[str, Any]],
    used_ids: set[str],
) -> dict[str, Any] | None:
    pid = int(kwin.get("pid") or 0)
    bounds = _bounds_tuple(kwin.get("bounds"))
    if pid <= 0 or bounds is None:
        return None
    width, height = bounds[2], bounds[3]
    candidates = [
        item
        for item in atspi_windows
        if str(item.get("id") or "") not in used_ids and int(item.get("pid") or 0) == pid
    ]
    title = str(kwin.get("title") or "")
    title_evidence = False
    if title:
        titled = [item for item in candidates if str(item.get("title") or "") == title]
        if titled:
            candidates = titled
            title_evidence = True
    sized = []
    for item in candidates:
        current = _bounds_tuple(item.get("bounds"))
        if current is not None and abs(current[2] - width) <= 8 and abs(current[3] - height) <= 8:
            sized.append(item)
    if len(sized) == 1:
        return sized[0]
    if not sized and title_evidence and len(candidates) == 1:
        return candidates[0]
    return None


def _kde_wayland_authoritative_data(
    data: dict[str, Any],
    env: dict[str, str],
    *,
    kwin_windows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not _is_kde_wayland(env):
        return data
    available = (
        kwin_windows if kwin_windows is not None else _kde_wayland_window_geometries_sync(env)
    )
    if not available:
        return data
    raw_windows = [dict(item) for item in data.get("windows", []) if isinstance(item, dict)]
    used_ids: set[str] = set()
    windows: list[dict[str, Any]] = []
    for kwin in available:
        match = _match_atspi_window_for_kwin(kwin, raw_windows, used_ids)
        fallback_id = _kwin_public_id(str(kwin.get("internal_id") or ""))
        if match is not None:
            record = dict(match)
            used_ids.add(str(match.get("id") or ""))
        elif fallback_id is not None:
            record = {"id": fallback_id}
        else:
            continue
        record.update(
            {
                "title": str(kwin.get("title") or "")[:GUI_MAX_WINDOW_TEXT_BYTES],
                "app": str(kwin.get("app") or record.get("app") or "")[:GUI_MAX_WINDOW_TEXT_BYTES],
                "pid": int(kwin.get("pid") or 0),
                "bounds": dict(kwin["bounds"]),
                "minimized": bool(kwin.get("minimized")),
                "active": bool(kwin.get("active")),
            }
        )
        windows.append(record)
        if len(windows) >= GUI_MAX_WINDOWS:
            break
    corrected = dict(data)
    corrected["windows"] = windows
    return corrected


def _correct_kde_wayland_data_geometry(
    data: dict[str, Any],
    env: dict[str, str],
    *,
    geometries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not _is_kde_wayland(env):
        return data
    available = geometries if geometries is not None else _kde_wayland_window_geometries_sync(env)
    if not available:
        return data

    corrected = dict(data)
    windows = data.get("windows")
    if isinstance(windows, list):
        corrected_windows = []
        for raw in windows:
            if not isinstance(raw, dict):
                continue
            window = dict(raw)
            matched = _match_kde_wayland_geometry(window, available)
            if matched is not None:
                window["bounds"] = matched
            corrected_windows.append(window)
        corrected["windows"] = corrected_windows

    raw_window = data.get("window")
    if isinstance(raw_window, dict):
        window = dict(raw_window)
        old_bounds = _bounds_tuple(window.get("bounds"))
        matched = _match_kde_wayland_geometry(window, available)
        if matched is not None and old_bounds is not None:
            old_x, old_y, _old_w, _old_h = old_bounds
            dx = int(matched["x"]) - old_x
            dy = int(matched["y"]) - old_y
            window["bounds"] = matched
            corrected["window"] = window
            elements = []
            for raw_element in data.get("elements", []):
                if not isinstance(raw_element, dict):
                    continue
                element = dict(raw_element)
                element_bounds = element.get("bounds")
                if isinstance(element_bounds, dict):
                    shifted = dict(element_bounds)
                    with contextlib.suppress(TypeError, ValueError):
                        shifted["x"] = int(shifted.get("x") or 0) + dx
                        shifted["y"] = int(shifted.get("y") or 0) + dy
                    element["bounds"] = shifted
                elements.append(element)
            corrected["elements"] = elements
    return corrected


def _focus_kde_wayland_window_sync(
    window: dict[str, Any],
    env: dict[str, str],
) -> None:
    qdbus = shutil.which("qdbus6") or shutil.which("qdbus")
    if not qdbus:
        raise GuiUnavailableError("KDE Wayland window activation requires qdbus6 or qdbus")

    bounds = window.get("bounds")
    normalized_bounds = _bounds_tuple(bounds)
    if normalized_bounds is None:
        raise GuiUnavailableError("KDE Wayland target window has invalid bounds")
    expected_x, expected_y, expected_width, expected_height = normalized_bounds
    expected_pid = int(window.get("pid") or 0)
    if expected_pid <= 0:
        raise GuiUnavailableError("KDE Wayland target window has no process identity")
    expected_title = str(window.get("title") or "")
    public_id = str(window.get("id") or "")
    expected_internal_id = (
        remove_prefix(public_id, "kwin:").lower()
        if public_id.startswith("kwin:")
        else ""
    )

    script_name = f"lsm-focus-{uuid.uuid4().hex}"
    script = f"""var expectedPid = {expected_pid};
var expectedTitle = {json.dumps(expected_title, ensure_ascii=True)};
var expectedInternalId = {json.dumps(expected_internal_id, ensure_ascii=True)};
var expected = {{
    x: {expected_x},
    y: {expected_y},
    width: {expected_width},
    height: {expected_height}
}};
function geometryMatches(g) {{
    if (!g) {{
        return false;
    }}
    return (
        Math.abs(g.x - expected.x) <= 16 &&
        Math.abs(g.y - expected.y) <= 16 &&
        Math.abs(g.width - expected.width) <= 64 &&
        Math.abs(g.height - expected.height) <= 64
    );
}}
var pidCandidates = [];
var windows = [];
if (typeof workspace.windowList === "function") {{
    windows = workspace.windowList();
}} else if (typeof workspace.clientList === "function") {{
    windows = workspace.clientList();
}}
var candidates = [];
if (expectedInternalId.length > 0) {{
    for (var i = 0; i < windows.length; ++i) {{
        var internalId = String(windows[i].internalId || "")
            .replace(/[{{}}]/g, "")
            .toLowerCase();
        if (internalId === expectedInternalId) {{
            candidates.push(windows[i]);
        }}
    }}
}} else {{
    for (var i = 0; i < windows.length; ++i) {{
        var w = windows[i];
        if (Number(w.pid) === expectedPid) {{
            pidCandidates.push(w);
        }}
    }}
    if (expectedTitle.length > 0) {{
        for (var j = 0; j < pidCandidates.length; ++j) {{
            if (String(pidCandidates[j].caption) === expectedTitle) {{
                candidates.push(pidCandidates[j]);
            }}
        }}
    }}
    if (candidates.length === 0) {{
        candidates = pidCandidates;
    }}
}}
if (candidates.length > 1) {{
    var geometryCandidates = [];
    for (var k = 0; k < candidates.length; ++k) {{
        var candidate = candidates[k];
        if (
            geometryMatches(candidate.clientGeometry) ||
            geometryMatches(candidate.frameGeometry)
        ) {{
            geometryCandidates.push(candidate);
        }}
    }}
    if (geometryCandidates.length === 1) {{
        candidates = geometryCandidates;
    }}
}}
if (candidates.length === 1) {{
    var selected = candidates[0];
    if (typeof workspace.raiseWindow === "function") {{
        workspace.raiseWindow(selected);
    }} else if (typeof workspace.raiseClient === "function") {{
        workspace.raiseClient(selected);
    }}
    if ("activeWindow" in workspace) {{
        workspace.activeWindow = selected;
    }} else {{
        workspace.activeClient = selected;
    }}
}}
"""
    fd, raw_path = tempfile.mkstemp(prefix="lsm-kwin-focus-", suffix=".js")
    path = Path(raw_path)
    try:
        fchmod = getattr(os, "fchmod", None)
        if callable(fchmod):
            fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(script)
        fd = -1

        load = subprocess.run(
            [
                qdbus,
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting.loadScript",
                str(path),
                script_name,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
        if load.returncode != 0:
            detail = (load.stderr or load.stdout or "").strip()
            raise GuiUnavailableError(
                f"KDE Wayland window activation could not load KWin script: "
                f"{detail or load.returncode}"
            )
        try:
            script_id = int(load.stdout.strip())
        except ValueError:
            script_id = -1
        if script_id < 0:
            raise GuiUnavailableError("KDE Wayland window activation script was rejected")

        started = subprocess.run(
            [
                qdbus,
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting.start",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
        if started.returncode != 0:
            detail = (started.stderr or started.stdout or "").strip()
            raise GuiUnavailableError(
                f"KDE Wayland window activation failed to start KWin script: "
                f"{detail or started.returncode}"
            )
    except subprocess.TimeoutExpired as exc:
        raise GuiUnavailableError("KDE Wayland window activation timed out") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [
                    qdbus,
                    "org.kde.KWin",
                    "/Scripting",
                    "org.kde.kwin.Scripting.unloadScript",
                    script_name,
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                env=env,
            )
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


async def _kde_wayland_refresh_capture(
    target: dict[str, Any],
    env: dict[str, str],
    portal: PortalDesktop,
) -> None:
    await to_thread(_focus_kde_wayland_window_sync, target, env)
    # Give KWin a compositor turn before forcing a ScreenCast buffer. The
    # embedded cursor nudge is immediately reversed, so the pointer finishes
    # exactly where it started while still generating a fresh video frame.
    await asyncio.sleep(0.08)
    await portal.nudge(1.0, 0.0)


def _monitor_for_window(
    bounds: dict[str, Any],
    monitors: list[dict[str, Any]],
) -> dict[str, Any] | None:
    cx, cy = _window_center(bounds)
    for monitor in monitors:
        if int(monitor["x"]) <= cx < int(monitor["x"]) + int(monitor["width"]) and int(
            monitor["y"]
        ) <= cy < int(monitor["y"]) + int(monitor["height"]):
            return monitor
    return None


def _intersecting_monitors(
    bounds: dict[str, Any],
    monitors: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    left = int(bounds["x"])
    top = int(bounds["y"])
    right = left + max(1, int(bounds["width"]))
    bottom = top + max(1, int(bounds["height"]))
    matches = []
    for monitor in monitors:
        mx = int(monitor["x"])
        my = int(monitor["y"])
        mr = mx + int(monitor["width"])
        mb = my + int(monitor["height"])
        if max(left, mx) < min(right, mr) and max(top, my) < min(bottom, mb):
            matches.append(monitor)
    return matches


async def _capture_kde_pipewire_window(
    path: Path,
    bounds: dict[str, Any],
    monitors: list[dict[str, Any]],
    portal: PortalDesktop,
    *,
    refresh_after_first_frame: Any | None = None,
) -> None:
    intersecting = _intersecting_monitors(bounds, monitors)
    if not intersecting:
        raise GuiUnavailableError("Could not map the target window to a ScreenCast monitor")
    portal.set_monitor_layout(monitors)
    if len(intersecting) == 1:
        monitor = intersecting[0]
        if refresh_after_first_frame is None:
            await portal.capture_monitor_frame(path, monitor)
        else:
            await portal.capture_monitor_frame(
                path,
                monitor,
                refresh_after_first_frame=refresh_after_first_frame,
            )
        await to_thread(
            _crop_desktop_capture,
            path,
            bounds,
            [monitor],
        )
        return

    width = max(1, int(bounds["width"]))
    height = max(1, int(bounds["height"]))
    if (
        width > GUI_MAX_CAPTURE_DIMENSION
        or height > GUI_MAX_CAPTURE_DIMENSION
        or width * height > GUI_MAX_CAPTURE_PIXELS
    ):
        raise GuiUnavailableError("Target window exceeds GUI screenshot safety limits")

    x = int(bounds["x"])
    y = int(bounds["y"])
    part_paths: list[Path] = []
    try:
        canvas = Image.new("RGB", (width, height))
        coverage = Image.new("1", (width, height), 0)
        for index, monitor in enumerate(intersecting):
            part = path.with_name(f".{path.name}.monitor-{index}-{uuid.uuid4().hex}.png")
            part_paths.append(part)
            if refresh_after_first_frame is None:
                await portal.capture_monitor_frame(part, monitor)
            else:
                await portal.capture_monitor_frame(
                    part,
                    monitor,
                    refresh_after_first_frame=refresh_after_first_frame,
                )
            _validate_capture_image_header(part)
            mx = int(monitor["x"])
            my = int(monitor["y"])
            mw = int(monitor["width"])
            mh = int(monitor["height"])
            ix0 = max(x, mx)
            iy0 = max(y, my)
            ix1 = min(x + width, mx + mw)
            iy1 = min(y + height, my + mh)
            with Image.open(part) as opened:
                opened.load()
                frame = opened.convert("RGB")
                if frame.size != (mw, mh):
                    frame = frame.resize((mw, mh), Image.Resampling.LANCZOS)
                region = frame.crop((ix0 - mx, iy0 - my, ix1 - mx, iy1 - my))
            destination = (ix0 - x, iy0 - y)
            canvas.paste(region, destination)
            coverage.paste(
                1,
                (
                    destination[0],
                    destination[1],
                    destination[0] + region.width,
                    destination[1] + region.height,
                ),
            )
        if coverage.getextrema() != (1, 1):
            raise GuiUnavailableError(
                "Target window is not fully covered by the granted ScreenCast monitors"
            )
        canvas.save(path, format="PNG")
    finally:
        for part in part_paths:
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)


def _scaled_axis_offset(
    coordinate: int,
    origin: int,
    *,
    axis: str,
    cross_coordinate: int,
    monitors: list[dict[str, Any]],
) -> int:
    size_key = "width" if axis == "x" else "height"
    cross_axis = "y" if axis == "x" else "x"
    cross_size = "height" if axis == "x" else "width"
    start, end = sorted((origin, coordinate))
    boundaries = {start, end}
    relevant = []
    for monitor in monitors:
        cross_start = int(monitor[cross_axis])
        cross_end = cross_start + int(monitor[cross_size])
        if not cross_start <= cross_coordinate < cross_end:
            continue
        axis_start = int(monitor[axis])
        axis_end = axis_start + int(monitor[size_key])
        if axis_end <= start or axis_start >= end:
            continue
        relevant.append(monitor)
        boundaries.add(max(start, axis_start))
        boundaries.add(min(end, axis_end))

    total = 0.0
    ordered = sorted(boundaries)
    for left, right in zip(ordered, ordered[1:]):  # noqa: B905 - intentionally unequal lengths
        midpoint = (left + right) / 2
        scale = 1.0
        for monitor in relevant:
            monitor_start = int(monitor[axis])
            monitor_end = monitor_start + int(monitor[size_key])
            if monitor_start <= midpoint < monitor_end:
                scale = float(monitor.get("scale", 1) or 1)
                break
        total += (right - left) * scale
    offset = int(round(total))
    return -offset if coordinate < origin else offset


def _desktop_crop_box(
    bounds: dict[str, Any],
    monitors: list[dict[str, Any]],
    image_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    x = int(bounds["x"])
    y = int(bounds["y"])
    width = max(1, int(bounds["width"]))
    height = max(1, int(bounds["height"]))
    if not monitors:
        raise GuiUnavailableError(
            "Monitor geometry is unavailable; cannot crop a full-desktop capture safely"
        )

    origin_x = min(int(item["x"]) for item in monitors)
    origin_y = min(int(item["y"]) for item in monitors)
    logical_right = max(int(item["x"]) + int(item["width"]) for item in monitors)
    logical_bottom = max(int(item["y"]) + int(item["height"]) for item in monitors)
    logical_size = (logical_right - origin_x, logical_bottom - origin_y)
    if image_size == logical_size:
        left = x - origin_x
        top = y - origin_y
        right = left + width
        bottom = top + height
        if 0 <= left < right <= image_size[0] and 0 <= top < bottom <= image_size[1]:
            return left, top, right, bottom
        raise GuiUnavailableError(
            "Captured desktop geometry does not match the monitor layout; "
            "cannot crop the target window safely"
        )

    if _monitor_for_window(bounds, monitors) is None:
        raise GuiUnavailableError("Could not map the target window to a captured monitor")

    # GDK exposes integer scale factors even when the compositor captures a
    # uniformly fractionally-scaled desktop (for example 1.5x). When all
    # outputs report the same scale and the captured desktop has a consistent
    # x/y ratio, prefer the observed capture ratio over the rounded metadata.
    reported_scales = {float(item.get("scale", 1) or 1) for item in monitors}
    ratio_x = image_size[0] / logical_size[0] if logical_size[0] > 0 else 0.0
    ratio_y = image_size[1] / logical_size[1] if logical_size[1] > 0 else 0.0
    if len(reported_scales) == 1 and ratio_x > 0 and ratio_y > 0 and abs(ratio_x - ratio_y) <= 0.02:
        ratio = (ratio_x + ratio_y) / 2.0
        left = int(round((x - origin_x) * ratio))
        top = int(round((y - origin_y) * ratio))
        right = int(round((x + width - origin_x) * ratio))
        bottom = int(round((y + height - origin_y) * ratio))
        if 0 <= left < right <= image_size[0] and 0 <= top < bottom <= image_size[1]:
            return left, top, right, bottom

    center_x, center_y = _window_center(bounds)
    left = _scaled_axis_offset(
        x,
        origin_x,
        axis="x",
        cross_coordinate=center_y,
        monitors=monitors,
    )
    top = _scaled_axis_offset(
        y,
        origin_y,
        axis="y",
        cross_coordinate=center_x,
        monitors=monitors,
    )
    right = _scaled_axis_offset(
        x + width,
        origin_x,
        axis="x",
        cross_coordinate=center_y,
        monitors=monitors,
    )
    bottom = _scaled_axis_offset(
        y + height,
        origin_y,
        axis="y",
        cross_coordinate=center_x,
        monitors=monitors,
    )
    if left < 0 or top < 0 or right > image_size[0] or bottom > image_size[1]:
        raise GuiUnavailableError(
            "Captured desktop geometry does not match the monitor layout; "
            "cannot crop the target window safely"
        )
    return left, top, right, bottom


def _crop_desktop_capture(
    path: Path,
    bounds: dict[str, Any],
    monitors: list[dict[str, Any]],
) -> None:
    _validate_capture_image_header(path)
    with Image.open(path) as image:
        image.load()
        if image.size == (int(bounds["width"]), int(bounds["height"])) and monitors:
            origin_x = min(int(item["x"]) for item in monitors)
            origin_y = min(int(item["y"]) for item in monitors)
            right = max(int(item["x"]) + int(item["width"]) for item in monitors)
            bottom = max(int(item["y"]) + int(item["height"]) for item in monitors)
            if (
                int(bounds["x"]) == origin_x
                and int(bounds["y"]) == origin_y
                and int(bounds["width"]) == right - origin_x
                and int(bounds["height"]) == bottom - origin_y
            ):
                return
        cropped = image.crop(_desktop_crop_box(bounds, monitors, image.size))
        cropped.save(path, format="PNG")


def _validate_capture_image_header(path: Path) -> None:
    try:
        with Image.open(path) as image:
            width, height = image.size
    except Exception as exc:
        raise GuiUnavailableError("Captured Wayland image is invalid") from exc
    if (
        width <= 0
        or height <= 0
        or width > GUI_MAX_CAPTURE_DIMENSION
        or height > GUI_MAX_CAPTURE_DIMENSION
        or width * height > GUI_MAX_CAPTURE_PIXELS
    ):
        raise GuiUnavailableError("Captured Wayland image exceeds GUI screenshot safety limits")


async def _capture_wayland(
    path: Path,
    bounds: dict[str, Any],
    monitors: list[dict[str, Any]],
    env: dict[str, str],
    *,
    portal: PortalDesktop | None = None,
    refresh_after_first_frame: Any | None = None,
) -> str:
    desktop = str(env.get("XDG_CURRENT_DESKTOP") or "").upper()
    kde = "KDE" in desktop
    screenshot_error: Exception | None = None
    pipewire_error: Exception | None = None

    # On KDE Wayland, a newly attached ScreenCast consumer can receive an old
    # cached compositor frame. The non-interactive Screenshot portal is a
    # one-shot capture of the current desktop, so prefer it for window
    # snapshots and crop by KWin's authoritative geometry.
    if kde:
        try:
            await portal_screenshot(path, env)
            if path.is_file():
                await to_thread(
                    _crop_desktop_capture,
                    path,
                    bounds,
                    monitors,
                )
                return "xdg-desktop-portal"
            raise GuiUnavailableError("Wayland screenshot portal did not return an image")
        except Exception as exc:
            screenshot_error = exc
            path.unlink(missing_ok=True)

    if kde and portal is not None:
        try:
            await _capture_kde_pipewire_window(
                path,
                bounds,
                monitors,
                portal,
                refresh_after_first_frame=refresh_after_first_frame,
            )
            return "xdg-desktop-portal-pipewire"
        except GuiUnavailableError as exc:
            pipewire_error = exc
            path.unlink(missing_ok=True)

    grim = shutil.which("grim")
    if grim:
        geometry = (
            f"{int(bounds['x'])},{int(bounds['y'])} {int(bounds['width'])}x{int(bounds['height'])}"
        )
        result = await to_thread(
            subprocess.run,
            [grim, "-g", geometry, str(path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
        if result.returncode == 0 and path.is_file():
            await to_thread(_validate_capture_image_header, path)
            return "grim-region"

    full_capture_commands: list[tuple[str, list[str]]] = []
    spectacle = shutil.which("spectacle")
    if spectacle:
        full_capture_commands.append(
            ("spectacle", [spectacle, "-b", "-n", "-f", "-o", str(path)])
        )
    gnome_screenshot = shutil.which("gnome-screenshot")
    if gnome_screenshot:
        full_capture_commands.append(
            ("gnome-screenshot", [gnome_screenshot, "-f", str(path)])
        )

    for name, command in full_capture_commands:
        path.unlink(missing_ok=True)
        result = await to_thread(
            subprocess.run,
            command,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
            umask=0o077,
        )
        if result.returncode == 0 and path.is_file():
            await to_thread(_crop_desktop_capture, path, bounds, monitors)
            return name

    if kde:
        details = []
        if screenshot_error is not None:
            details.append(f"Screenshot portal: {screenshot_error}")
        if pipewire_error is not None:
            details.append(f"PipeWire: {pipewire_error}")
        suffix = f": {'; '.join(details)}" if details else ""
        raise GuiUnavailableError(f"KDE Wayland screenshot capture failed{suffix}")

    await portal_screenshot(path, env)
    if not path.is_file():
        raise GuiUnavailableError("Wayland screenshot portal did not return an image")
    await to_thread(_crop_desktop_capture, path, bounds, monitors)
    return "xdg-desktop-portal"


def _x11_text_property(window: Any, connection: Any, name: str) -> str:
    try:
        atom = connection.intern_atom(name, only_if_exists=True)
        if not atom:
            return ""
        max_longs = max(1, (GUI_MAX_WINDOW_TEXT_BYTES + 3) // 4)
        prop = window.get_property(atom, 0, 0, max_longs, False)
        if prop is None:
            return ""
        value = prop.value
        if isinstance(value, bytes):
            raw = value[:GUI_MAX_WINDOW_TEXT_BYTES]
        else:
            try:
                raw = bytes(value)[:GUI_MAX_WINDOW_TEXT_BYTES]
            except (TypeError, ValueError):
                return str(value or "")[:GUI_MAX_WINDOW_TEXT_BYTES]
        return raw.decode("utf-8", errors="replace").rstrip("\0")
    except Exception:
        return ""


def _x11_window_geometry(window: Any, root: Any) -> dict[str, int]:
    geometry = window.get_geometry()
    translated = window.translate_coords(root, 0, 0)
    return {
        "x": int(translated.x),
        "y": int(translated.y),
        "width": int(geometry.width),
        "height": int(geometry.height),
    }


def _x11_match_window(connection: Any, record: dict[str, Any]) -> Any:
    from Xlib import Xatom

    root = connection.screen().root
    pid_atom = connection.intern_atom("_NET_WM_PID", only_if_exists=True)
    ids: list[int] = []
    for prop_name in ("_NET_CLIENT_LIST_STACKING", "_NET_CLIENT_LIST"):
        atom = connection.intern_atom(prop_name, only_if_exists=True)
        if not atom:
            continue
        prop = root.get_property(
            atom,
            Xatom.WINDOW,
            0,
            GUI_MAX_WINDOWS,
            False,
        )
        if prop is not None:
            ids = [int(value) for value in prop.value[:GUI_MAX_WINDOWS]]
            if ids:
                break
    if not ids:
        raise GuiUnavailableError("X11 window manager did not expose a client window list")

    expected_pid = int(record.get("pid") or 0)
    expected_title = str(record.get("title") or "")
    expected_bounds = record.get("bounds") if isinstance(record.get("bounds"), dict) else {}
    candidates: list[tuple[tuple[int, int], Any]] = []
    for xid in ids:
        try:
            window = connection.create_resource_object("window", xid)
            if pid_atom:
                pid_prop = window.get_property(
                    pid_atom,
                    Xatom.CARDINAL,
                    0,
                    1,
                    False,
                )
                pid = int(pid_prop.value[0]) if pid_prop is not None and len(pid_prop.value) else 0
            else:
                pid = 0
            if expected_pid and pid != expected_pid:
                continue
            geometry = _x11_window_geometry(window, root)
            title = _x11_text_property(
                window,
                connection,
                "_NET_WM_NAME",
            ) or _x11_text_property(window, connection, "WM_NAME")
            geometry_deltas = [
                abs(int(geometry.get(key, 0)) - int(expected_bounds.get(key, 0)))
                for key in ("x", "y", "width", "height")
            ]
            geometry_delta = sum(geometry_deltas)
            geometry_match = bool(expected_bounds) and all(delta <= 3 for delta in geometry_deltas)
            title_match = bool(expected_title) and title == expected_title
            if not geometry_match:
                continue
            candidates.append(
                (
                    (
                        0 if title_match else 1,
                        geometry_delta,
                    ),
                    window,
                )
            )
        except Exception:
            continue

    if not candidates:
        raise GuiUnavailableError("Could not map the AT-SPI target to an X11 client window")
    candidates.sort(key=lambda item: item[0])
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        raise GuiUnavailableError("X11 target window identity is ambiguous")
    return candidates[0][1]


def _x11_visual_masks(connection: Any, visual_id: int) -> tuple[int, int, int]:
    for screen in connection.display.info.roots:
        for depth in screen.allowed_depths:
            for visual in depth.visuals:
                if int(visual.visual_id) == int(visual_id):
                    return (
                        int(visual.red_mask),
                        int(visual.green_mask),
                        int(visual.blue_mask),
                    )
    raise GuiUnavailableError("X11 target visual metadata is unavailable")


def _x11_pixmap_to_image(
    connection: Any,
    image_reply: Any,
    *,
    width: int,
    height: int,
    visual_id: int,
) -> Image.Image:
    from Xlib import X

    format_info = next(
        (
            item
            for item in connection.display.info.pixmap_formats
            if int(item.depth) == int(image_reply.depth)
        ),
        None,
    )
    if format_info is None:
        raise GuiUnavailableError("X11 pixmap format is unavailable")
    bits_per_pixel = int(format_info.bits_per_pixel)
    if bits_per_pixel not in {24, 32}:
        raise GuiUnavailableError(
            f"Unsupported X11 pixmap depth layout: {bits_per_pixel} bits per pixel"
        )
    bytes_per_pixel = bits_per_pixel // 8
    masks = _x11_visual_masks(connection, visual_id)
    positions: list[int] = []
    for mask in masks:
        if mask <= 0:
            raise GuiUnavailableError("X11 target visual has invalid RGB masks")
        shift = (mask & -mask).bit_length() - 1
        if mask != 0xFF << shift or shift % 8:
            raise GuiUnavailableError("Unsupported X11 target visual RGB mask layout")
        byte_index = shift // 8
        if int(connection.display.info.image_byte_order) == int(X.MSBFirst):
            byte_index = bytes_per_pixel - 1 - byte_index
        if byte_index < 0 or byte_index >= bytes_per_pixel:
            raise GuiUnavailableError("X11 target visual RGB masks exceed pixel width")
        positions.append(byte_index)

    if len(set(positions)) != 3:
        raise GuiUnavailableError("X11 target visual RGB masks overlap")
    raw_layout = ["X"] * bytes_per_pixel
    for index, channel in strict_zip(positions, "RGB"):
        raw_layout[index] = channel
    raw_mode = "".join(raw_layout)
    if raw_mode not in {"RGB", "BGR", "RGBX", "BGRX", "XRGB", "XBGR"}:
        raise GuiUnavailableError(f"Unsupported X11 pixel byte layout: {raw_mode}")
    pad = int(format_info.scanline_pad)
    stride = ((width * bits_per_pixel + pad - 1) // pad) * (pad // 8)
    return Image.frombytes(
        "RGB",
        (width, height),
        bytes(image_reply.data),
        "raw",
        raw_mode,
        stride,
        1,
    )


def _capture_x11_window_sync(
    path: Path | None,
    record: dict[str, Any],
    env: dict[str, str],
) -> Image.Image | None:
    try:
        from Xlib import X, display
    except ImportError as exc:  # pragma: no cover - Linux dependency guard
        raise GuiUnavailableError("X11 window capture requires python-xlib") from exc

    connection = display.Display(env.get("DISPLAY"))
    pixmap = None
    try:
        if not connection.has_extension("Composite"):
            raise GuiUnavailableError(
                "X11 Composite extension is required for safe per-window capture"
            )
        screen_number = int(connection.get_default_screen())
        compositor_atom = connection.intern_atom(
            f"_NET_WM_CM_S{screen_number}",
            only_if_exists=True,
        )
        compositor = connection.get_selection_owner(compositor_atom) if compositor_atom else None
        if compositor is None or not int(getattr(compositor, "id", 0) or 0):
            raise GuiUnavailableError(
                "An X11 compositing manager is required for safe per-window capture"
            )

        window = _x11_match_window(connection, record)
        geometry = window.get_geometry()
        width = int(geometry.width)
        height = int(geometry.height)
        if width <= 0 or height <= 0:
            raise GuiUnavailableError("X11 target window has invalid capture bounds")
        if (
            width > GUI_MAX_CAPTURE_DIMENSION
            or height > GUI_MAX_CAPTURE_DIMENSION
            or width * height > GUI_MAX_CAPTURE_PIXELS
        ):
            raise GuiUnavailableError(
                f"X11 capture dimensions exceed the safe budget: {width}x{height}"
            )
        visual_id = int(window.get_attributes().visual)
        pixmap = window.composite_name_window_pixmap()
        image_reply = pixmap.get_image(
            0,
            0,
            width,
            height,
            X.ZPixmap,
            0xFFFFFFFF,
        )
        image = _x11_pixmap_to_image(
            connection,
            image_reply,
            width=width,
            height=height,
            visual_id=visual_id,
        )
        current_window = _x11_match_window(connection, record)
        if int(getattr(current_window, "id", 0) or 0) != int(getattr(window, "id", 0) or 0):
            raise GuiUnavailableError("X11 target window identity changed during capture")
        current_bounds = _x11_window_geometry(
            current_window,
            connection.screen().root,
        )
        expected_bounds = record.get("bounds")
        if not isinstance(expected_bounds, dict) or any(
            abs(int(current_bounds.get(key, 0)) - int(expected_bounds.get(key, 0))) > 3
            for key in ("x", "y", "width", "height")
        ):
            raise GuiUnavailableError("X11 target window moved or resized during capture")
        if path is None:
            return image
        image.save(path, "PNG")
        return None
    except GuiUnavailableError:
        raise
    except Exception as exc:
        raise GuiUnavailableError(
            f"XComposite window capture failed: {type(exc).__name__}: {exc}"
        ) from exc
    finally:
        if pixmap is not None:
            with contextlib.suppress(Exception):
                pixmap.free()
        connection.close()


async def _capture_x11(
    path: Path,
    record: dict[str, Any],
    env: dict[str, str],
) -> str:
    await to_thread(_capture_x11_window_sync, path, record, env)
    return "x11-composite"


class LinuxGuiBackend:
    name = "linux-atspi"
    semantic_click_first = True
    _ENV_REFRESH_S = 30.0

    def __init__(self) -> None:
        self._env: dict[str, str] | None = None
        self._env_refreshed_at = 0.0
        self._portal: PortalDesktop | None = None
        self._env_lock = asyncio.Lock()

    async def _ensure_env(self) -> dict[str, str]:
        now = time.monotonic()
        if self._env is not None and self._env_refreshed_at == 0.0:
            self._env_refreshed_at = now
            return self._env
        if self._env is not None and now - self._env_refreshed_at < self._ENV_REFRESH_S:
            return self._env
        async with self._env_lock:
            now = time.monotonic()
            if self._env is None or now - self._env_refreshed_at >= self._ENV_REFRESH_S:
                refreshed = await to_thread(_desktop_environment)
                if self._env is not None and refreshed != self._env:
                    portal = self._portal
                    self._portal = None
                    if portal is not None:
                        await portal.close()
                self._env = refreshed
                self._env_refreshed_at = now
            return self._env

    def _helper(
        self,
        payload: dict[str, Any],
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        selected_env = env if env is not None else self._env
        if selected_env is None:
            raise GuiUnavailableError("Linux desktop environment has not been initialized")
        return _run_helper(payload, selected_env)

    def _list_data(self, env: dict[str, str] | None = None) -> dict[str, Any]:
        selected_env = env if env is not None else self._env
        data = self._helper({"command": "list"}, selected_env)
        if selected_env is not None and _is_kde_wayland(selected_env):
            return _kde_wayland_authoritative_data(data, selected_env)
        return data

    def _listed_window(
        self,
        window_id: str,
        env: dict[str, str],
    ) -> dict[str, Any] | None:
        data = self._list_data(env)
        for item in data.get("windows", []):
            if isinstance(item, dict) and str(item.get("id") or "") == window_id:
                return dict(item)
        return None

    async def list_windows(self) -> dict[str, Any]:
        env = await self._ensure_env()
        session_type = _session_type(env)
        if session_type == "unknown":
            raise GuiUnavailableError(
                "No graphical Linux session was found; DISPLAY/WAYLAND_DISPLAY are unavailable"
            )
        data = await to_thread(self._list_data, env)
        return {
            "backend": self.name,
            "platform": "linux",
            "session_type": session_type,
            "windows": data.get("windows", []),
            "monitors": data.get("monitors", []),
            "capabilities": {
                "accessibility": "AT-SPI",
                "window_capture": True,
                "coordinate_input": True,
                "semantic_actions": True,
                "wayland_input": "xdg-desktop-portal" if session_type == "wayland" else None,
                "capture_requires_focus": session_type == "wayland",
            },
        }

    async def snapshot_memory(self, window_id: str) -> GuiSnapshot | None:
        if _session_type(await self._ensure_env()) != "x11":
            return None
        return await self.snapshot(window_id, screenshot_path=None, include_elements=False,
                                   max_elements=1, max_depth=1, capture_in_memory=True)

    async def snapshot(
        self,
        window_id: str,
        *,
        screenshot_path: Path | None,
        include_elements: bool,
        max_elements: int,
        max_depth: int,
        capture_in_memory: bool = False,
    ) -> GuiSnapshot:
        env = await self._ensure_env()
        if _is_kde_wayland(env) and window_id.startswith("kwin:"):
            record = await to_thread(self._listed_window, window_id, env)
            if record is None:
                raise GuiStaleStateError(
                    "KDE Wayland target window is no longer available; call gui_state again"
                )
            data = {"window": record, "elements": [], "locators": {}}
        else:
            data = await to_thread(
                self._helper,
                {
                    "command": "snapshot",
                    "window_id": window_id,
                    "include_elements": include_elements,
                    "max_elements": max_elements,
                    "max_depth": max_depth,
                },
                env,
            )
            if _is_kde_wayland(env):
                data = await to_thread(
                    _correct_kde_wayland_data_geometry,
                    data,
                    env,
                )
        if _is_kde_wayland(env):
            authoritative = await to_thread(self._listed_window, window_id, env)
            if authoritative is not None:
                data = {**data, "window": authoritative}
        record = data["window"]
        locators: dict[str, Any] = {}
        paths = data.get("locators", {})
        for element in data.get("elements", []):
            element_id = str(element["id"])
            if element_id not in paths:
                continue
            raw_locator = paths[element_id]
            if isinstance(raw_locator, dict):
                semantic_locator = {
                    "path": list(raw_locator.get("path", [])),
                    "accessible_id": str(raw_locator.get("accessible_id") or ""),
                    "fingerprint": str(raw_locator.get("fingerprint") or ""),
                }
                identity = str(raw_locator.get("identity") or "")
                if identity:
                    semantic_locator["identity"] = identity
            else:
                semantic_locator = {"path": list(raw_locator), "fingerprint": ""}
            locators[element_id] = {
                "semantic": semantic_locator,
                "bounds": element.get("bounds", {}),
            }

        screenshot_display = None
        screenshot_image = None
        capture_backend = None
        session_type = _session_type(env)
        if screenshot_path is not None or capture_in_memory:
            list_data = await to_thread(self._list_data, env)
            monitors = list_data.get("monitors", [])
            if session_type == "wayland":
                refresh_after_first_frame = None
                if _is_kde_wayland(env):
                    await self._focus_window(record, env)

                    async def refresh_after_first_frame() -> None:
                        assert self._portal is not None
                        await _kde_wayland_refresh_capture(
                            record,
                            env,
                            self._portal,
                        )
                else:
                    await self._focus_window(record, env)
                if _is_kde_wayland(env) and window_id.startswith("kwin:"):
                    refreshed = {
                        "window": await to_thread(self._listed_window, window_id, env)
                    }
                else:
                    refreshed = await to_thread(
                        self._helper,
                        {
                            "command": "snapshot",
                            "window_id": window_id,
                            "include_elements": False,
                            "max_elements": 1,
                            "max_depth": 1,
                        },
                        env,
                    )
                    if _is_kde_wayland(env):
                        refreshed = await to_thread(
                            _correct_kde_wayland_data_geometry,
                            refreshed,
                            env,
                        )
                refreshed_record = refreshed.get("window")
                if not isinstance(refreshed_record, dict) or _bounds_tuple(
                    refreshed_record.get("bounds")
                ) != _bounds_tuple(record.get("bounds")):
                    raise GuiStaleStateError(
                        "Target window moved or resized while preparing the Wayland capture; "
                        "call gui_state again"
                    )
                if self._portal is None:
                    self._portal = PortalDesktop(env)
                self._portal.set_monitor_layout(monitors)
                if refresh_after_first_frame is None:
                    capture_backend = await _capture_wayland(
                        screenshot_path,
                        record["bounds"],
                        monitors,
                        env,
                        portal=self._portal,
                    )
                else:
                    capture_backend = await _capture_wayland(
                        screenshot_path,
                        record["bounds"],
                        monitors,
                        env,
                        portal=self._portal,
                        refresh_after_first_frame=refresh_after_first_frame,
                    )
                if _is_kde_wayland(env) and window_id.startswith("kwin:"):
                    post_capture = {
                        "window": await to_thread(self._listed_window, window_id, env)
                    }
                else:
                    post_capture = await to_thread(
                        self._helper,
                        {
                            "command": "snapshot",
                            "window_id": window_id,
                            "include_elements": False,
                            "max_elements": 1,
                            "max_depth": 1,
                        },
                        env,
                    )
                    if _is_kde_wayland(env):
                        post_capture = await to_thread(
                            _correct_kde_wayland_data_geometry,
                            post_capture,
                            env,
                        )
                post_capture_record = post_capture.get("window")
                if not isinstance(post_capture_record, dict) or _bounds_tuple(
                    post_capture_record.get("bounds")
                ) != _bounds_tuple(record.get("bounds")):
                    raise GuiStaleStateError(
                        "Target window moved or resized during the Wayland capture; "
                        "call gui_state again"
                    )
            elif session_type == "x11":
                if capture_in_memory:
                    screenshot_image = await to_thread(_capture_x11_window_sync, None, record, env)
                    capture_backend = "x11-composite"
                else:
                    capture_backend = await _capture_x11(screenshot_path, record, env)
                post_capture = await to_thread(
                    self._helper,
                    {
                        "command": "snapshot",
                        "window_id": window_id,
                        "include_elements": False,
                        "max_elements": 1,
                        "max_depth": 1,
                    },
                    env,
                )
                post_capture_record = post_capture.get("window")
                if (
                    not isinstance(post_capture_record, dict)
                    or str(post_capture_record.get("id") or "") != str(record.get("id") or "")
                    or _bounds_tuple(post_capture_record.get("bounds"))
                    != _bounds_tuple(record.get("bounds"))
                ):
                    raise GuiStaleStateError(
                        "Target window identity or geometry changed during the X11 capture; "
                        "call gui_state again"
                    )
            else:
                raise GuiUnavailableError(
                    "No graphical Linux session was found; DISPLAY/WAYLAND_DISPLAY are unavailable"
                )
            if screenshot_path is not None:
                screenshot_display = display_screenshot_path(screenshot_path)

        return GuiSnapshot(
            window=record,
            elements=data.get("elements", []),
            locators=locators,
            screenshot_path=screenshot_display,
            screenshot_image=screenshot_image,
            capabilities={
                "accessibility": "AT-SPI",
                "window_capture": screenshot_path is not None or capture_in_memory,
                "capture_backend": capture_backend,
                "coordinate_space": "window-relative",
                "coordinate_input": True,
                "semantic_actions": True,
                "session_type": session_type,
            },
        )

    async def _focus_window(
        self,
        window: dict[str, Any],
        env: dict[str, str],
        *,
        deadline: Any | None = None,
    ) -> None:
        focus_action: dict[str, Any] = {"type": "focus"}
        if deadline is not None:
            focus_action["_observation_deadline"] = deadline
        if _is_kde_wayland(env) and str(window.get("id") or "").startswith("kwin:"):
            _assert_action_fresh(focus_action, stale_hint="call gui_state again")
            await to_thread(_focus_kde_wayland_window_sync, window, env)
            verify_deadline = time.monotonic() + 1.5
            if deadline is not None:
                try:
                    verify_deadline = min(verify_deadline, float(deadline))
                except (TypeError, ValueError):
                    _assert_action_fresh(
                        focus_action,
                        stale_hint="call gui_state again",
                    )
            while True:
                _assert_action_fresh(focus_action, stale_hint="call gui_state again")
                listed = await to_thread(
                    self._listed_window,
                    str(window.get("id") or ""),
                    env,
                )
                if listed is not None and bool(listed.get("active")):
                    return
                remaining = verify_deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.05, remaining))
            raise GuiUnavailableError(
                "KDE Wayland window activation did not make the KWin target active"
            )
        payload = {
            "command": "semantic_action",
            "window_id": window["id"],
            "locator": [],
            "action": focus_action,
        }
        try:
            await to_thread(self._helper, payload, env)
        except GuiUnavailableError as exc:
            if "AT-SPI target cannot be focused" not in str(exc) or not _is_kde_wayland(env):
                raise
        else:
            if not _is_kde_wayland(env):
                return

        # AT-SPI ACTIVE is not a reliable compositor-level focus signal on
        # KDE Wayland. A window may report ACTIVE while KWin routes pointer
        # input to another top-level window, so always activate the selected
        # window through KWin before coordinate/raw input.
        _assert_action_fresh(focus_action, stale_hint="call gui_state again")
        await to_thread(_focus_kde_wayland_window_sync, window, env)
        verify_deadline = time.monotonic() + 1.5
        if deadline is not None:
            try:
                verify_deadline = min(verify_deadline, float(deadline))
            except (TypeError, ValueError):
                _assert_action_fresh(
                    focus_action,
                    stale_hint="call gui_state again",
                )
        last_error: GuiUnavailableError | None = None
        while True:
            _assert_action_fresh(focus_action, stale_hint="call gui_state again")
            try:
                await to_thread(self._helper, payload, env)
                return
            except GuiUnavailableError as exc:
                last_error = exc
            remaining = verify_deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.05, remaining))
        raise GuiUnavailableError(
            "KDE Wayland window activation did not make the AT-SPI target focusable"
        ) from last_error

    async def focus_window(self, window: dict[str, Any]) -> None:
        env = await self._ensure_env()
        await self._focus_window(window, env)

    async def perform_action(
        self,
        window: dict[str, Any],
        locator: Any | None,
        action: dict[str, Any],
    ) -> dict[str, Any]:
        kind = action["type"]
        if kind == "wait":
            seconds = max(0.0, min(float(action.get("seconds", 1.0)), 30.0))
            await asyncio.sleep(seconds)
            return {"waited_s": seconds}

        env = await self._ensure_env()
        deadline = action.get("_observation_deadline")

        if kind == "focus":
            await self._focus_window(window, env, deadline=deadline)
            if locator is None:
                return {"semantic": True, "method": "window"}
            return await to_thread(
                self._helper,
                {
                    "command": "semantic_action",
                    "window_id": window["id"],
                    "locator": locator["semantic"],
                    "action": action,
                },
                env,
            )

        if kind in {"type", "key"}:
            await self._focus_window(window, env, deadline=deadline)
            _assert_action_fresh(
                action,
                stale_hint="refresh the observation and try again",
            )

        if kind in {"set_value", "select", "expand", "collapse"}:
            if locator is None:
                raise ValueError(f"{kind} requires element_id")
            return await to_thread(
                self._helper,
                {
                    "command": "semantic_action",
                    "window_id": window["id"],
                    "locator": locator["semantic"],
                    "action": action,
                },
                env,
            )

        if kind in {"click", "invoke"} and locator is not None:
            try:
                return await to_thread(
                    self._helper,
                    {
                        "command": "semantic_action",
                        "window_id": window["id"],
                        "locator": locator["semantic"],
                        "action": {**action, "type": "click", "_auto_semantic": kind == "click"},
                    },
                    env,
                )
            except _SemanticActionUnavailableError:
                if kind == "invoke":
                    raise
                # The pointer fallback below prepares focus before dispatch.

        if locator is not None and kind in {
            "click",
            "double_click",
            "right_click",
            "move",
            "scroll",
            "drag",
        }:
            resolved = await to_thread(
                self._helper,
                {
                    "command": "resolve_locator",
                    "window_id": window["id"],
                    "locator": locator["semantic"],
                },
                env,
            )
            bounds = resolved.get("bounds")
            if not isinstance(bounds, dict):
                raise GuiStaleStateError("AT-SPI target element no longer has usable bounds")
            locator = {**locator, "bounds": bounds}

        if kind in {"type", "key"} and locator is not None:
            await to_thread(
                self._helper,
                {
                    "command": "semantic_action",
                    "window_id": window["id"],
                    "locator": locator["semantic"],
                    "action": {
                        "type": "focus",
                        "_observation_deadline": deadline,
                    },
                },
                env,
            )

        if kind in {
            "click",
            "double_click",
            "right_click",
            "move",
            "scroll",
            "drag",
        } and not action.get("_focus_prepared"):
            await self._focus_window(window, env, deadline=deadline)
            if kind == "click" and locator is not None:
                # A semantic-first click fell back to physical input. Enable
                # the Wayland post-focus geometry and identity checks as well.
                action = {**action, "_focus_prepared": True}

        _assert_action_fresh(action)
        session_type = _session_type(env)
        if session_type == "wayland":
            return await self._perform_wayland(window, locator, action, env)
        if session_type == "x11":
            return await self._perform_x11(window, locator, action, env)
        raise GuiUnavailableError("No active X11 or Wayland desktop session is available")

    def _screen_point(
        self,
        window: dict[str, Any],
        action: dict[str, Any],
        locator: Any | None,
    ) -> tuple[int, int]:
        if locator is not None and action.get("x") is None and action.get("y") is None:
            bounds = locator["bounds"]
            width = int(bounds.get("width", 0))
            height = int(bounds.get("height", 0))
            if width <= 0 or height <= 0:
                raise ValueError("Target element has no usable screen bounds")
            x = int(bounds.get("x", 0)) + width // 2
            y = int(bounds.get("y", 0)) + height // 2
            window_bounds = window["bounds"]
            left = int(window_bounds["x"])
            top = int(window_bounds["y"])
            right = left + int(window_bounds["width"])
            bottom = top + int(window_bounds["height"])
            if not (left <= x < right and top <= y < bottom):
                raise ValueError("Target element center is outside the selected window")
            return x, y
        if action.get("x") is None or action.get("y") is None:
            raise ValueError("Coordinate action requires x and y, or an element_id")
        bounds = window["bounds"]
        return int(bounds["x"]) + int(action["x"]), int(bounds["y"]) + int(action["y"])

    async def _perform_x11(
        self,
        window: dict[str, Any],
        locator: Any | None,
        action: dict[str, Any],
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if env is None:
            env = await self._ensure_env()
        kind = action["type"]
        deadline = action.get("_observation_deadline")

        if kind == "type":
            text = str(action.get("text", ""))
            _assert_action_fresh(action)
            result = await to_thread(
                self._helper,
                {
                    "command": "raw",
                    "kind": "text",
                    "window_id": window["id"],
                    "locator": locator["semantic"] if locator is not None else None,
                    "text": text,
                    "_observation_deadline": deadline,
                },
                env,
            )
            return {**result, "characters": len(text)}

        if kind == "key":
            _assert_action_fresh(action)
            return await to_thread(
                self._helper,
                {
                    "command": "raw",
                    "kind": "key_chord",
                    "window_id": window["id"],
                    "locator": locator["semantic"] if locator is not None else None,
                    "keys": action.get("keys"),
                    "_observation_deadline": deadline,
                },
                env,
            )

        if kind in {"click", "double_click", "right_click", "move", "scroll"}:
            x, y = self._screen_point(window, action, locator)
            if kind == "move":
                events = [{"x": x, "y": y, "event": "abs"}]
            elif kind == "scroll":
                default_y = action.get("amount", -3) if "delta_x" not in action else 0
                amount_y = quantize_scroll_amount(action.get("delta_y", default_y))
                amount_x = quantize_scroll_amount(action.get("delta_x", 0))
                events: list[dict[str, Any]] = []
                for amount, negative_button, positive_button in (
                    (amount_y, 5, 4),
                    (amount_x, 7, 6),
                ):
                    if not amount:
                        continue
                    button = negative_button if amount < 0 else positive_button
                    events.extend(
                        {"x": x, "y": y, "event": f"b{button}c"} for _ in range(abs(amount))
                    )
            else:
                button = 3 if kind == "right_click" else 1
                count = 2 if kind == "double_click" else 1
                events = [{"x": x, "y": y, "event": f"b{button}c"} for _ in range(count)]
            if events:
                _assert_action_fresh(action)
                await to_thread(
                    self._helper,
                    {
                        "command": "raw",
                        "kind": "bound_pointer",
                        "window_id": window["id"],
                        "window_bounds": window["bounds"],
                        "locator": locator["semantic"] if locator is not None else None,
                        "events": events,
                        "_observation_deadline": deadline,
                    },
                    env,
                )
            return {"screen_x": x, "screen_y": y}

        if kind == "drag":
            x, y = self._screen_point(window, {"x": action.get("x"), "y": action.get("y")}, locator)
            to_x, to_y = self._screen_point(
                window, {"x": action.get("to_x"), "y": action.get("to_y")}, None
            )
            _assert_action_fresh(action)
            await to_thread(
                self._helper,
                {
                    "command": "raw",
                    "kind": "bound_pointer",
                    "window_id": window["id"],
                    "window_bounds": window["bounds"],
                    "locator": locator["semantic"] if locator is not None else None,
                    "events": [
                        {"x": x, "y": y, "event": "b1p"},
                        {"x": to_x, "y": to_y, "event": "abs"},
                        {"x": to_x, "y": to_y, "event": "b1r"},
                    ],
                    "_observation_deadline": deadline,
                },
                env,
            )
            return {"from": {"x": x, "y": y}, "to": {"x": to_x, "y": to_y}}

        raise ValueError(f"Unsupported GUI action type on X11: {kind}")

    async def _perform_wayland(
        self,
        window: dict[str, Any],
        locator: Any | None,
        action: dict[str, Any],
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if env is None:
            env = await self._ensure_env()
        if env != self._env:
            raise GuiStaleStateError(
                "Linux desktop session changed while preparing input; "
                "refresh the observation and try again"
            )
        if self._portal is None:
            self._portal = PortalDesktop(env)
        portal = self._portal
        if action["type"] in {
            "click",
            "double_click",
            "right_click",
            "move",
            "scroll",
            "drag",
        }:
            set_monitor_layout = getattr(portal, "set_monitor_layout", None)
            if callable(set_monitor_layout):
                list_data = await to_thread(self._list_data, env)
                set_monitor_layout(list_data.get("monitors", []))
        kind = action["type"]
        deadline = action.get("_observation_deadline")
        session = await portal.ensure_session()

        def assert_observation_fresh() -> None:
            if env != self._env:
                raise GuiStaleStateError(
                    "Linux desktop session changed while preparing input; "
                    "refresh the observation and try again"
                )
            _assert_action_fresh(
                action,
                stale_hint="refresh the observation and try again",
            )

        assert_observation_fresh()

        wayland_offset = (0, 0)
        if action.get("_focus_prepared"):
            await self._focus_window(window, env, deadline=deadline)
            if _is_kde_wayland(env) and str(window.get("id") or "").startswith("kwin:"):
                refreshed_window = await to_thread(
                    self._listed_window, str(window["id"]), env
                )
                raw_refreshed_window = refreshed_window
                refreshed = {"window": refreshed_window}
            else:
                refreshed = await to_thread(
                    self._helper,
                    {
                        "command": "snapshot",
                        "window_id": window["id"],
                        "include_elements": False,
                        "max_elements": 1,
                        "max_depth": 1,
                    },
                    env,
                )
                raw_refreshed_window = refreshed.get("window")
                if _is_kde_wayland(env):
                    refreshed = await to_thread(
                        _correct_kde_wayland_data_geometry,
                        refreshed,
                        env,
                    )
                refreshed_window = refreshed.get("window")
            if (
                not isinstance(raw_refreshed_window, dict)
                or not isinstance(refreshed_window, dict)
                or _bounds_tuple(refreshed_window.get("bounds"))
                != _bounds_tuple(window.get("bounds"))
            ):
                raise GuiStaleStateError(
                    "Target window moved or resized while preparing Wayland input; "
                    "refresh the displayed frame and try again"
                )
            raw_bounds = _bounds_tuple(raw_refreshed_window.get("bounds"))
            corrected_bounds = _bounds_tuple(refreshed_window.get("bounds"))
            if raw_bounds is not None and corrected_bounds is not None:
                wayland_offset = (
                    corrected_bounds[0] - raw_bounds[0],
                    corrected_bounds[1] - raw_bounds[1],
                )
            assert_observation_fresh()

        if locator is not None and kind in {
            "click",
            "double_click",
            "right_click",
            "move",
            "scroll",
            "drag",
        }:
            resolved = await to_thread(
                self._helper,
                {
                    "command": "resolve_locator",
                    "window_id": window["id"],
                    "locator": locator["semantic"],
                },
                env,
            )
            bounds = resolved.get("bounds") if isinstance(resolved, dict) else None
            normalized_bounds = _bounds_tuple(bounds)
            if normalized_bounds is None:
                raise GuiStaleStateError(
                    "Target element is no longer available after preparing Wayland input; "
                    "refresh the observation and try again"
                )
            resolved_bounds = dict(bounds)
            if _is_kde_wayland(env):
                resolved_bounds["x"] = normalized_bounds[0] + wayland_offset[0]
                resolved_bounds["y"] = normalized_bounds[1] + wayland_offset[1]
            locator = {**locator, "bounds": resolved_bounds}
            assert_observation_fresh()

        if kind in {"type", "key"} and locator is not None:
            await to_thread(
                self._helper,
                {
                    "command": "semantic_action",
                    "window_id": window["id"],
                    "locator": locator["semantic"],
                    "action": {
                        "type": "focus",
                        "_observation_deadline": deadline,
                    },
                },
                env,
            )
            assert_observation_fresh()
        elif not action.get("_focus_prepared"):
            await self._focus_window(window, env, deadline=deadline)
            assert_observation_fresh()

        if kind == "type":
            text = str(action.get("text", ""))
            assert_observation_fresh()
            await portal.type_text(text, session=session)
            return {"characters": len(text), "method": "xdg-desktop-portal"}

        if kind == "key":
            assert_observation_fresh()
            await portal.key_chord(action.get("keys"), session=session)
            return {"keys": action.get("keys"), "method": "xdg-desktop-portal"}

        if kind in {"click", "double_click", "right_click", "move", "scroll"}:
            x, y = self._screen_point(window, action, locator)
            assert_observation_fresh()
            if kind == "move":
                await portal.move(x, y, session=session)
            elif kind == "scroll":
                default_y = action.get("amount", -3) if "delta_x" not in action else 0
                amount_y = quantize_scroll_amount(action.get("delta_y", default_y))
                amount_x = quantize_scroll_amount(action.get("delta_x", 0))
                if amount_x or amount_y:
                    await portal.scroll(
                        x,
                        y,
                        float(amount_x),
                        float(amount_y),
                        session=session,
                    )
            else:
                await portal.click(
                    x,
                    y,
                    button=3 if kind == "right_click" else 1,
                    count=2 if kind == "double_click" else 1,
                    session=session,
                )
            return {
                "screen_x": x,
                "screen_y": y,
                "method": "xdg-desktop-portal",
            }

        if kind == "drag":
            x, y = self._screen_point(window, {"x": action.get("x"), "y": action.get("y")}, locator)
            to_x, to_y = self._screen_point(
                window, {"x": action.get("to_x"), "y": action.get("to_y")}, None
            )
            assert_observation_fresh()
            await portal.drag(x, y, to_x, to_y, session=session)
            return {
                "from": {"x": x, "y": y},
                "to": {"x": to_x, "y": to_y},
                "method": "xdg-desktop-portal",
            }

        raise ValueError(f"Unsupported GUI action type on Wayland: {kind}")
