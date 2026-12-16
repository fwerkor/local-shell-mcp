from __future__ import annotations

import asyncio
import contextlib
import ctypes
import hashlib
import json
import struct
import subprocess
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

from PIL import Image

from ..process_utils import managed_process_kwargs
from ..worker_compat import shutdown_executor
from .base import (
    GUI_MAX_CAPTURE_DIMENSION,
    GUI_MAX_CAPTURE_PIXELS,
    GUI_MAX_ELEMENT_TEXT_BYTES,
    GUI_MAX_ELEMENTS,
    GUI_MAX_ELEMENTS_TOTAL_BYTES,
    GUI_MAX_WINDOW_TEXT_BYTES,
    GUI_MAX_WINDOWS,
    GUI_MAX_WINDOWS_TOTAL_BYTES,
    GuiSnapshot,
    GuiUnavailableError,
    _assert_action_fresh,
    _truncate_gui_text,
    display_screenshot_path,
    quantize_scroll_amount,
)


def _automation():  # noqa: ANN202
    try:
        import uiautomation as auto
    except ImportError as exc:  # pragma: no cover - Windows dependency guard
        raise GuiUnavailableError(
            "Windows GUI automation requires the uiautomation package"
        ) from exc
    return auto


_UIA_THREAD_STATE = threading.local()
_UIA_OPERATION_TIMEOUT_S = 30.0


def _initialize_uia_thread() -> None:
    auto = _automation()
    initializer_factory = getattr(auto, "UIAutomationInitializerInThread", None)
    if not callable(initializer_factory):
        return
    initializer = initializer_factory()
    initializer.__enter__()
    _UIA_THREAD_STATE.initializer = initializer


def _rect_dict(rect: Any) -> dict[str, int]:
    if rect is None:
        return {"x": 0, "y": 0, "width": 0, "height": 0}
    try:
        left = int(rect.left)
        top = int(rect.top)
        right = int(rect.right)
        bottom = int(rect.bottom)
    except (AttributeError, TypeError, ValueError):
        return {"x": 0, "y": 0, "width": 0, "height": 0}
    return {
        "x": left,
        "y": top,
        "width": max(0, right - left),
        "height": max(0, bottom - top),
    }


def _horizontal_wheel(amount: int) -> None:
    if not amount:
        return
    user32 = ctypes.windll.user32
    mouseeventf_hwheel = 0x1000
    wheel_delta = 120
    user32.mouse_event(
        mouseeventf_hwheel,
        0,
        0,
        ctypes.c_int(int(amount) * wheel_delta),
        0,
    )


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _native_window_bounds(hwnd: int) -> dict[str, int]:
    windll = getattr(ctypes, "windll", None)
    if windll is None:  # pragma: no cover - Windows-only runtime guard.
        raise GuiUnavailableError("Win32 window geometry is unavailable on this platform")
    user32 = windll.user32
    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WinRect)]
    user32.GetWindowRect.restype = ctypes.c_int
    rect = _WinRect()
    if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
        raise GuiUnavailableError("Win32 could not read the target window bounds")
    return {
        "x": int(rect.left),
        "y": int(rect.top),
        "width": int(rect.right - rect.left),
        "height": int(rect.bottom - rect.top),
    }


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BitmapInfoHeader),
        ("bmiColors", ctypes.c_uint32 * 1),
    ]


_WINDOW_CAPTURE_TIMEOUT_S = 15.0


def _extended_frame_bounds(hwnd: int) -> tuple[int, int, int, int]:
    # WGC captures the visible DWM frame, not the invisible resize borders
    # included in GetWindowRect. Keep screenshot coordinates aligned with UIA.
    get_attribute = ctypes.windll.dwmapi.DwmGetWindowAttribute
    get_attribute.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
    get_attribute.restype = ctypes.c_long
    rect = _WinRect()
    if get_attribute(ctypes.c_void_p(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
        raise GuiUnavailableError("DWM frame geometry unavailable")
    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)


def _capture_window_wgc(hwnd: int, window_rect: _WinRect) -> Image.Image | None:
    """Try Windows Graphics Capture by exact HWND, never by title or monitor.

    Runs inside the existing time-bounded native capture subprocess. Any
    unsupported platform, geometry mismatch or capture error uses PrintWindow.
    """
    try:
        from windows_capture import WindowsCapture

        outer = (window_rect.left, window_rect.top, window_rect.right, window_rect.bottom)
        frame_rect = _extended_frame_bounds(hwnd)
        left, top, right, bottom = frame_rect
        x, y = left - outer[0], top - outer[1]
        width, height = right - left, bottom - top
        outer_width, outer_height = outer[2] - outer[0], outer[3] - outer[1]
        if not (0 < width <= outer_width and 0 < height <= outer_height
                and 0 <= x <= outer_width - width and 0 <= y <= outer_height - height):
            return None
        ready = threading.Event()
        frames: list[Image.Image] = []
        capture = WindowsCapture(cursor_capture=False, window_hwnd=hwnd)

        @capture.event
        def on_frame_arrived(frame, control):
            try:
                if not ready.is_set() and (frame.width, frame.height) == (width, height):
                    data = frame.frame_buffer.tobytes()
                    if len(data) == width * height * 4:
                        frames.append(Image.frombytes("RGB", (width, height), data, "raw", "BGRX"))
            finally:
                control.stop()
                ready.set()

        @capture.event
        def on_closed():
            ready.set()

        control = capture.start_free_threaded()
        try:
            ready.wait(3.0)
        finally:
            # The outer subprocess deadline still bounds native driver hangs.
            if not control.is_finished():
                control.stop()
            control.wait()
        if not frames:
            return None
        with frames[0] as frame:
            if _extended_frame_bounds(hwnd) != frame_rect:
                return None
            if _native_window_bounds(hwnd) != {"x": outer[0], "y": outer[1], "width": outer_width, "height": outer_height}:
                return None
            image = Image.new("RGB", (outer_width, outer_height))
            image.paste(frame, (x, y))
            return image
    except Exception:  # optional backend; preserve the existing PrintWindow path
        return None


def _capture_window_image_native(hwnd: int, destination: Path | None) -> Image.Image | None:
    windll = getattr(ctypes, "windll", None)
    if windll is None:  # pragma: no cover - Windows-only runtime guard.
        raise GuiUnavailableError("Win32 window capture is unavailable on this platform")
    user32 = windll.user32
    gdi32 = windll.gdi32

    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WinRect)]
    user32.GetWindowRect.restype = ctypes.c_int
    user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.IsIconic.restype = ctypes.c_int
    user32.GetWindowDC.argtypes = [ctypes.c_void_p]
    user32.GetWindowDC.restype = ctypes.c_void_p
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
    user32.PrintWindow.restype = ctypes.c_int
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
    ]
    gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.POINTER(_BitmapInfo),
        ctypes.c_uint,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteObject.restype = ctypes.c_int
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.restype = ctypes.c_int

    rect = _WinRect()
    if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
        raise GuiUnavailableError("Win32 could not read the target window bounds")
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        raise GuiUnavailableError("Win32 target window has invalid capture bounds")
    if (
        width > GUI_MAX_CAPTURE_DIMENSION
        or height > GUI_MAX_CAPTURE_DIMENSION
        or width * height > GUI_MAX_CAPTURE_PIXELS
    ):
        raise GuiUnavailableError(
            f"Windows capture dimensions exceed the safe budget: {width}x{height}"
        )
    if user32.IsIconic(ctypes.c_void_p(hwnd)):
        raise GuiUnavailableError("Cannot capture a minimized Windows window safely")

    modern_image = _capture_window_wgc(hwnd, rect)
    if modern_image is not None:
        if destination is None:
            return modern_image
        with modern_image:
            modern_image.save(destination, format="PNG")
        return None

    window_dc = user32.GetWindowDC(ctypes.c_void_p(hwnd))
    if not window_dc:
        raise GuiUnavailableError("Win32 could not acquire the target window DC")
    memory_dc = gdi32.CreateCompatibleDC(window_dc)
    bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height) if memory_dc else None
    old_object = gdi32.SelectObject(memory_dc, bitmap) if bitmap else None
    bitmap_selected = bool(old_object)
    try:
        if not memory_dc or not bitmap or not old_object:
            raise GuiUnavailableError("Win32 could not allocate an off-screen window capture")
        rendered = bool(user32.PrintWindow(ctypes.c_void_p(hwnd), memory_dc, 0x00000002))
        if not rendered:
            rendered = bool(user32.PrintWindow(ctypes.c_void_p(hwnd), memory_dc, 0))
        if not rendered:
            raise GuiUnavailableError(
                "Win32 PrintWindow could not capture the selected window independently"
            )

        byte_count = width * height * 4
        pixels = ctypes.create_string_buffer(byte_count)
        info = _BitmapInfo()
        info.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = 0
        info.bmiHeader.biSizeImage = byte_count
        restored = gdi32.SelectObject(memory_dc, old_object)
        if not restored:
            raise GuiUnavailableError(
                "Win32 could not unselect the capture bitmap before reading pixels"
            )
        bitmap_selected = False
        copied = gdi32.GetDIBits(
            memory_dc,
            bitmap,
            0,
            height,
            pixels,
            ctypes.byref(info),
            0,
        )
        if copied != height:
            raise GuiUnavailableError("Win32 could not read the captured window bitmap")
        image = Image.frombytes(
            "RGB",
            (width, height),
            bytes(pixels),
            "raw",
            "BGRX",
            width * 4,
            1,
        )
        if destination is None:
            return image
        try:
            image.save(destination, format="PNG")
        finally:
            image.close()
        return None
    finally:
        if old_object and bitmap_selected:
            gdi32.SelectObject(memory_dc, old_object)
        if bitmap:
            gdi32.DeleteObject(bitmap)
        if memory_dc:
            gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(ctypes.c_void_p(hwnd), window_dc)


def _write_capture_rgb(hwnd: int) -> None:
    image = _capture_window_image_native(hwnd, None)
    if image is None:
        raise GuiUnavailableError("Win32 capture did not return pixels")
    try:
        sys.stdout.buffer.write(struct.pack("!II", *image.size))
        sys.stdout.buffer.write(image.tobytes())
        sys.stdout.buffer.flush()
    finally:
        image.close()


def _capture_window_image(hwnd: int, destination: Path | None) -> Image.Image | None:
    target = str(destination) if destination is not None else "--stdout-rgb"
    argv = [sys.executable]
    if not getattr(sys, "frozen", False):
        argv += ["-m", "local_shell_mcp.remote_worker"]
    argv += ["_gui-capture-window", str(int(hwnd)), target]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=destination is not None,
            check=False,
            timeout=_WINDOW_CAPTURE_TIMEOUT_S,
            **managed_process_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        if destination is not None:
            destination.unlink(missing_ok=True)
        raise GuiUnavailableError(
            f"Win32 window capture exceeded {_WINDOW_CAPTURE_TIMEOUT_S:g}s and was terminated"
        ) from exc
    if completed.returncode != 0:
        if destination is not None:
            destination.unlink(missing_ok=True)
        detail = completed.stderr.strip()
        if isinstance(detail, bytes):
            detail = detail[:1024].decode("utf-8", errors="replace")
        elif not detail and destination is not None:
            detail = completed.stdout.strip()
        raise GuiUnavailableError(
            f"Win32 window capture helper failed: {detail or completed.returncode}"
        )
    if destination is not None:
        return None
    raw = completed.stdout
    if not isinstance(raw, bytes) or len(raw) < 8:
        raise GuiUnavailableError("Win32 capture helper returned incomplete pixels")
    width, height = struct.unpack_from("!II", raw)
    if (not 0 < width <= GUI_MAX_CAPTURE_DIMENSION or not 0 < height <= GUI_MAX_CAPTURE_DIMENSION
            or width * height > GUI_MAX_CAPTURE_PIXELS or len(raw) != 8 + width * height * 3):
        raise GuiUnavailableError("Win32 capture helper returned invalid pixel dimensions or length")
    return Image.frombytes("RGB", (width, height), raw[8:])


def _safe_property(control: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(control, name)
    except Exception:  # noqa: BLE001 - UIA providers can fail individual properties.
        return default


def _control_runtime_id(control: Any) -> str:
    try:
        value = control.GetRuntimeId()
    except Exception:  # noqa: BLE001 - third-party UIA providers can reject runtime IDs.
        value = None
    if isinstance(value, (list, tuple)):
        max_parts = max(1, GUI_MAX_ELEMENT_TEXT_BYTES // 2)
        if len(value) > max_parts:
            raise ValueError("UIA runtime ID exceeds the safe identity budget")
        rendered: list[str] = []
        used_bytes = 0
        for part in value:
            item = str(int(part))
            used_bytes += len(item.encode("utf-8")) + (1 if rendered else 0)
            if used_bytes > GUI_MAX_ELEMENT_TEXT_BYTES:
                raise ValueError("UIA runtime ID exceeds the safe identity budget")
            rendered.append(item)
        return ",".join(rendered)
    rendered = str(value or "")
    if len(rendered.encode("utf-8")) > GUI_MAX_ELEMENT_TEXT_BYTES:
        raise ValueError("UIA runtime ID exceeds the safe identity budget")
    return rendered


def _window_fingerprint(control: Any) -> str:
    fields = [
        str(int(_safe_property(control, "NativeWindowHandle", 0) or 0)),
        str(int(_safe_property(control, "ProcessId", 0) or 0)),
        _truncate_gui_text(
            _safe_property(control, "ClassName", ""),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        ),
        _truncate_gui_text(
            _safe_property(control, "AutomationId", ""),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        ),
        _truncate_gui_text(_control_runtime_id(control), GUI_MAX_ELEMENT_TEXT_BYTES),
    ]
    return hashlib.sha256("\0".join(fields).encode("utf-8")).hexdigest()[:16]


def _same_uia_control(observed: Any, current: Any) -> bool:
    if observed is None or current is None:
        return False
    auto = _automation()
    compare = getattr(auto, "ControlsAreSame", None)
    if not callable(compare):
        return False
    try:
        return bool(compare(observed, current))
    except Exception:  # noqa: BLE001 - fail closed if UIA identity comparison is unavailable.
        return False


def _iter_root_children(root: Any) -> Iterator[Any]:
    control = root.GetFirstChildControl()
    scanned = 0
    while control is not None and scanned < GUI_MAX_WINDOWS * 4:
        scanned += 1
        yield control
        try:
            control = control.GetNextSiblingControl()
        except Exception:  # noqa: BLE001 - broken provider sibling traversal.
            break


def _iter_control_children(control: Any, limit: int) -> Iterator[tuple[int, Any]]:
    if limit <= 0:
        return
    try:
        child = control.GetFirstChildControl()
    except Exception:  # noqa: BLE001 - broken provider child traversal.
        return
    index = 0
    while child is not None and index < limit:
        yield index, child
        index += 1
        try:
            child = child.GetNextSiblingControl()
        except Exception:  # noqa: BLE001 - broken provider sibling traversal.
            break


def _element_fingerprint(control: Any) -> str:
    bounds = _rect_dict(_safe_property(control, "BoundingRectangle"))
    fields = [
        _truncate_gui_text(_control_runtime_id(control), GUI_MAX_ELEMENT_TEXT_BYTES),
        str(int(_safe_property(control, "ProcessId", 0) or 0)),
        _truncate_gui_text(
            _safe_property(control, "ControlTypeName", ""),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        ),
        _truncate_gui_text(
            _safe_property(control, "Name", ""),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        ),
        _truncate_gui_text(
            _safe_property(control, "AutomationId", ""),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        ),
        _truncate_gui_text(
            _safe_property(control, "ClassName", ""),
            GUI_MAX_ELEMENT_TEXT_BYTES,
        ),
        str(bounds["x"]),
        str(bounds["y"]),
        str(bounds["width"]),
        str(bounds["height"]),
    ]
    return hashlib.sha256("\0".join(fields).encode("utf-8")).hexdigest()[:16]


def _is_iconic_window(handle: int) -> bool:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    user32 = windll.user32
    user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.IsIconic.restype = ctypes.c_int
    return bool(user32.IsIconic(ctypes.c_void_p(handle)))


def _window_record(control: Any) -> dict[str, Any] | None:
    handle = int(_safe_property(control, "NativeWindowHandle", 0) or 0)
    bounds = _rect_dict(_safe_property(control, "BoundingRectangle"))
    if (
        not handle
        or bool(_safe_property(control, "IsOffscreen", False))
        or _is_iconic_window(handle)
        or bounds["width"] <= 0
        or bounds["height"] <= 0
    ):
        return None
    return {
        "id": f"hwnd:{handle}:{_window_fingerprint(control)}",
        "title": _truncate_gui_text(
            _safe_property(control, "Name", ""),
            GUI_MAX_WINDOW_TEXT_BYTES,
        ),
        "app": _truncate_gui_text(
            _safe_property(control, "ClassName", ""),
            GUI_MAX_WINDOW_TEXT_BYTES,
        ),
        "pid": int(_safe_property(control, "ProcessId", 0) or 0),
        "bounds": bounds,
        "_uia_control": control,
    }


def _key_sequence(keys: Any) -> str:
    if isinstance(keys, str):
        parts = [part.strip() for part in keys.replace("+", " ").split() if part.strip()]
    elif isinstance(keys, list):
        parts = [str(part).strip() for part in keys if str(part).strip()]
    else:
        raise ValueError("key action requires keys as a string or list")
    if not parts:
        raise ValueError("key action requires at least one key")

    names = {
        "CONTROL": "Ctrl",
        "CTRL": "Ctrl",
        "ALT": "Alt",
        "OPTION": "Alt",
        "SHIFT": "Shift",
        "WIN": "Win",
        "META": "Win",
        "CMD": "Win",
        "COMMAND": "Win",
        "ENTER": "Enter",
        "RETURN": "Enter",
        "TAB": "Tab",
        "ESC": "Esc",
        "ESCAPE": "Esc",
        "BACKSPACE": "Back",
        "DELETE": "Delete",
        "SPACE": "Space",
        "UP": "Up",
        "DOWN": "Down",
        "LEFT": "Left",
        "RIGHT": "Right",
        "HOME": "Home",
        "END": "End",
        "PAGEUP": "PageUp",
        "PAGEDOWN": "PageDown",
    }
    rendered: list[str] = []
    for part in parts:
        upper = part.upper()
        special = names.get(upper)
        if special:
            rendered.append(f"{{{special}}}")
        elif len(part) == 1:
            rendered.append(part)
        elif upper.startswith("F") and upper[1:].isdigit():
            rendered.append(f"{{{upper}}}")
        else:
            raise ValueError(f"Unsupported Windows key name: {part}")
    return "".join(rendered)


class WindowsGuiBackend:
    name = "windows-uia"
    semantic_click_first = True

    def __init__(self) -> None:
        self._executor = self._new_executor()
        self._executor_lock = asyncio.Lock()

    @staticmethod
    def _new_executor() -> ThreadPoolExecutor:
        return ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="lsm-windows-uia",
            initializer=_initialize_uia_thread,
        )

    async def _run_uia(self, func: Any, /, *args: Any, **kwargs: Any) -> Any:
        async with self._executor_lock:
            loop = asyncio.get_running_loop()
            executor = self._executor
            future = loop.run_in_executor(
                executor,
                partial(func, *args, **kwargs),
            )

            async def wait_for_native_call() -> Any:
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(future),
                        timeout=_UIA_OPERATION_TIMEOUT_S,
                    )
                except (asyncio.TimeoutError, TimeoutError) as exc:  # noqa: UP041
                    if self._executor is executor:
                        self._executor = self._new_executor()
                    shutdown_executor(executor)
                    raise GuiUnavailableError(
                        "Windows UI Automation provider timed out; "
                        "the native UIA worker was reset"
                    ) from exc

            waiter = asyncio.create_task(wait_for_native_call())
            try:
                return await asyncio.shield(waiter)
            except BaseException:
                with contextlib.suppress(BaseException):
                    await asyncio.shield(waiter)
                raise

    def _find_window(
        self,
        window_id: str,
        observed_window: dict[str, Any] | None = None,
    ) -> Any:
        parts = window_id.split(":")
        if len(parts) != 3 or parts[0] != "hwnd" or not parts[2]:
            raise ValueError(f"Invalid Windows window id: {window_id}")
        wanted = int(parts[1])
        expected_fingerprint = parts[2]
        root = _automation().GetRootControl()
        for control in _iter_root_children(root):
            if int(_safe_property(control, "NativeWindowHandle", 0) or 0) != wanted:
                continue
            if _window_fingerprint(control) != expected_fingerprint:
                raise LookupError(f"Window identity changed since observation: {window_id}")
            if observed_window is not None and "_uia_control" in observed_window:
                observed_control = observed_window.get("_uia_control")
                if not _same_uia_control(observed_control, control):
                    raise LookupError(
                        f"Window UIA identity changed since observation: {window_id}"
                    )
            return control
        raise LookupError(f"Window is no longer available: {window_id}")

    @staticmethod
    def _assert_observed_window_bounds(
        observed_window: dict[str, Any],
    ) -> None:
        parts = str(observed_window.get("id") or "").split(":")
        if len(parts) != 3 or parts[0] != "hwnd":
            raise LookupError("Windows window identity is invalid; call gui_state again")
        try:
            current_bounds = _native_window_bounds(int(parts[1]))
        except (TypeError, ValueError) as exc:
            raise LookupError(
                "Windows window identity is invalid; call gui_state again"
            ) from exc
        if current_bounds != observed_window.get("bounds"):
            raise LookupError(
                "Window moved or resized immediately before pointer input; "
                "call gui_state again"
            )

    def _resolve_element_locator(
        self,
        window_id: str,
        locator: dict[str, Any],
        observed_window: dict[str, Any] | None = None,
    ) -> Any:
        path = locator.get("path")
        expected_fingerprint = str(locator.get("fingerprint") or "")
        observed_control = locator.get("_uia_control")
        if (
            not isinstance(path, list)
            or not expected_fingerprint
            or observed_control is None
        ):
            raise LookupError("Windows UIA locator is invalid or incomplete")
        control = self._find_window(window_id, observed_window)
        for raw_index in path:
            try:
                index = int(raw_index)
                if index < 0 or index >= GUI_MAX_ELEMENTS:
                    raise ValueError
                child = next(
                    (
                        candidate
                        for candidate_index, candidate in _iter_control_children(
                            control,
                            index + 1,
                        )
                        if candidate_index == index
                    ),
                    None,
                )
                if child is None:
                    raise IndexError
                control = child
            except (IndexError, TypeError, ValueError) as exc:
                raise LookupError(
                    "Target UIA element is no longer available; call gui_state again"
                ) from exc
            except Exception as exc:  # noqa: BLE001 - provider-specific tree failure.
                raise LookupError(
                    "Target UIA element could not be re-resolved; call gui_state again"
                ) from exc
        if _element_fingerprint(control) != expected_fingerprint:
            raise LookupError(
                "Target UIA element changed since observation; call gui_state again"
            )
        if not _same_uia_control(observed_control, control):
            raise LookupError(
                "Target UIA element identity changed since observation; call gui_state again"
            )
        return control

    def _list_windows_sync(self) -> dict[str, Any]:
        auto = _automation()
        windows = []
        used_bytes = 2
        root = auto.GetRootControl()
        for control in _iter_root_children(root):
            try:
                record = _window_record(control)
            except Exception:  # noqa: BLE001 - skip broken third-party UIA providers.
                record = None
            if record is not None:
                public_record = {
                    key: record[key]
                    for key in ("id", "title", "app", "pid", "bounds")
                    if key in record
                }
                extra = len(
                    json.dumps(
                        public_record,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        default=str,
                    ).encode("utf-8")
                ) + (1 if windows else 0)
                if used_bytes + extra > GUI_MAX_WINDOWS_TOTAL_BYTES:
                    break
                windows.append(record)
                used_bytes += extra
                if len(windows) >= GUI_MAX_WINDOWS:
                    break
        return {
            "backend": self.name,
            "platform": "windows",
            "windows": windows,
            "capabilities": {
                "accessibility": "UI Automation",
                "window_capture": True,
                "coordinate_input": True,
                "semantic_actions": True,
            },
        }

    async def list_windows(self) -> dict[str, Any]:
        return await self._run_uia(self._list_windows_sync)

    def _snapshot_sync(
        self,
        window_id: str,
        *,
        screenshot_path: Path | None,
        include_elements: bool,
        max_elements: int,
        max_depth: int,
        capture_in_memory: bool = False,
    ) -> GuiSnapshot:
        window = self._find_window(window_id)
        record = _window_record(window)
        if record is None:
            raise LookupError(f"Window has no usable screen bounds: {window_id}")

        elements: list[dict[str, Any]] = []
        locators: dict[str, Any] = {}
        if include_elements:
            queue: list[tuple[Any, int, list[int]]] = [(window, 0, [])]
            used_bytes = 2
            while queue and len(elements) < max_elements:
                control, depth, path = queue.pop(0)
                element_id = f"e{len(elements) + 1}"
                bounds = _rect_dict(_safe_property(control, "BoundingRectangle"))
                element = {
                    "id": element_id,
                    "role": _truncate_gui_text(
                        _safe_property(control, "ControlTypeName", ""),
                        GUI_MAX_ELEMENT_TEXT_BYTES,
                    ),
                    "name": _truncate_gui_text(
                        _safe_property(control, "Name", ""),
                        GUI_MAX_ELEMENT_TEXT_BYTES,
                    ),
                    "automation_id": _truncate_gui_text(
                        _safe_property(control, "AutomationId", ""),
                        GUI_MAX_ELEMENT_TEXT_BYTES,
                    ),
                    "bounds": bounds,
                    "enabled": bool(_safe_property(control, "IsEnabled", True)),
                    "offscreen": bool(_safe_property(control, "IsOffscreen", False)),
                    "depth": depth,
                }
                encoded = json.dumps(
                    element,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
                extra = len(encoded) + (1 if elements else 0)
                if used_bytes + extra > GUI_MAX_ELEMENTS_TOTAL_BYTES:
                    break
                elements.append(element)
                used_bytes += extra
                try:
                    fingerprint = _element_fingerprint(control)
                except (TypeError, ValueError):
                    fingerprint = ""
                if fingerprint:
                    locators[element_id] = {
                        "path": list(path),
                        "fingerprint": fingerprint,
                        "_uia_control": control,
                    }
                remaining = max_elements - len(elements) - len(queue)
                if depth >= max_depth or remaining <= 0:
                    continue
                queue.extend(
                    (child, depth + 1, [*path, index])
                    for index, child in _iter_control_children(control, remaining)
                )

        screenshot_display: str | None = None
        screenshot_image: Image.Image | None = None
        if screenshot_path is not None or capture_in_memory:
            handle = int(_safe_property(window, "NativeWindowHandle", 0) or 0)
            if not handle:
                raise GuiUnavailableError("Windows target has no native HWND for safe capture")
            screenshot_image = _capture_window_image(handle, screenshot_path)
            try:
                current = self._find_window(window_id, record)
                current_record = _window_record(current)
                if current_record is None:
                    raise LookupError(
                        f"Window is no longer safely capturable after capture: {window_id}"
                    )
                if current_record.get("bounds") != record.get("bounds"):
                    raise LookupError(f"Window moved or resized during capture: {window_id}")
                if capture_in_memory:
                    if screenshot_image is None:
                        raise GuiUnavailableError("Win32 window capture did not return pixels")
                elif screenshot_path is not None:
                    if not screenshot_path.is_file():
                        raise GuiUnavailableError("Win32 window capture did not produce an image")
                    screenshot_display = display_screenshot_path(screenshot_path)
            except BaseException:
                if screenshot_image is not None:
                    screenshot_image.close()
                raise

        return GuiSnapshot(
            window=record,
            elements=elements,
            locators=locators,
            screenshot_path=screenshot_display,
            screenshot_image=screenshot_image,
            capabilities={
                "accessibility": "UI Automation",
                "window_capture": screenshot_path is not None or capture_in_memory,
                "coordinate_space": "window-relative",
                "coordinate_input": True,
                "semantic_actions": True,
            },
        )

    async def snapshot_memory(self, window_id: str) -> GuiSnapshot:
        return await self._run_uia(self._snapshot_sync, window_id, screenshot_path=None,
                                   include_elements=False, max_elements=1, max_depth=1,
                                   capture_in_memory=True)

    async def snapshot(
        self,
        window_id: str,
        *,
        screenshot_path: Path | None,
        include_elements: bool,
        max_elements: int,
        max_depth: int,
    ) -> GuiSnapshot:
        return await self._run_uia(
            self._snapshot_sync,
            window_id,
            screenshot_path=screenshot_path,
            include_elements=include_elements,
            max_elements=max_elements,
            max_depth=max_depth,
        )

    async def focus_window(self, window: dict[str, Any]) -> None:
        def focus() -> None:
            target = self._find_window(str(window["id"]), window)
            target.SetFocus()

        await self._run_uia(focus)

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
        return await self._run_uia(self._perform_action_sync, window, locator, action)

    def _perform_action_sync(
        self,
        window: dict[str, Any],
        locator: Any | None,
        action: dict[str, Any],
    ) -> dict[str, Any]:
        auto = _automation()
        kind = action["type"]
        if locator is not None:
            if not isinstance(locator, dict):
                raise LookupError("Windows UIA locator is invalid; call gui_state again")
            locator = self._resolve_element_locator(str(window["id"]), locator, window)

        _assert_action_fresh(action)
        if kind == "focus":
            target = locator or self._find_window(str(window["id"]), window)
            _assert_action_fresh(action)
            target.SetFocus()
            return {"semantic": True}

        if kind in {"select", "expand", "collapse"}:
            if locator is None:
                raise ValueError(f"{kind} requires element_id")
            getter, method = {
                "select": ("GetSelectionItemPattern", "Select"),
                "expand": ("GetExpandCollapsePattern", "Expand"),
                "collapse": ("GetExpandCollapsePattern", "Collapse"),
            }[kind]
            get_pattern = getattr(locator, getter, None)
            pattern = get_pattern() if callable(get_pattern) else None
            operation = getattr(pattern, method, None)
            if not callable(operation):
                raise GuiUnavailableError(f"Target element does not support semantic {kind}")
            _assert_action_fresh(action)
            operation()
            return {"semantic": True, "method": method}

        if kind == "set_value":
            if locator is None:
                raise ValueError("set_value requires element_id")
            value = str(action.get("text", ""))
            pattern = locator.GetValuePattern()
            if pattern is None:
                raise ValueError("Target element does not support the UIA Value pattern")
            _assert_action_fresh(action)
            pattern.SetValue(value)
            return {"semantic": True}

        if kind in {"click", "invoke", "double_click", "right_click"} and locator is not None:
            if kind in {"click", "invoke"}:
                pattern = locator.GetInvokePattern()
                if pattern is not None:
                    _assert_action_fresh(action)
                    pattern.Invoke()
                    return {"semantic": True, "method": "invoke"}
                if kind == "invoke":
                    raise GuiUnavailableError("Target element does not support semantic invoke; no pointer input was sent")
                # Expand/collapse is a toggle when the user clicks a disclosure
                # control. Do not guess when the provider reports a leaf or
                # an unknown state.
                getter = getattr(locator, "GetExpandCollapsePattern", None)
                expansion = getter() if callable(getter) else None
                state = getattr(expansion, "ExpandCollapseState", None)
                method = {0: "Expand", 1: "Collapse", 2: "Expand"}.get(state)
                operation = getattr(expansion, method, None) if method else None
                if callable(operation):
                    _assert_action_fresh(action)
                    operation()
                    return {"semantic": True, "method": method}
                getter = getattr(locator, "GetSelectionItemPattern", None)
                selection = getter() if callable(getter) else None
                operation = getattr(selection, "Select", None)
                if callable(operation):
                    _assert_action_fresh(action)
                    operation()
                    return {"semantic": True, "method": "Select"}
            target_window = self._find_window(str(window["id"]), window)
            target_window.SetFocus()
            self._assert_observed_window_bounds(window)
            self._screen_point(window, {}, locator)
            _assert_action_fresh(action)
            if kind == "click":
                locator.Click(waitTime=0)
            elif kind == "double_click":
                locator.DoubleClick(waitTime=0)
            else:
                locator.RightClick(waitTime=0)
            return {"semantic": True, "method": "control"}

        target_window = self._find_window(str(window["id"]), window)
        if (
            kind in {"click", "double_click", "right_click", "move", "scroll", "drag"}
            or not action.get("_focus_prepared")
        ):
            target_window.SetFocus()
        if kind in {"click", "double_click", "right_click", "move", "scroll", "drag"}:
            self._assert_observed_window_bounds(window)

        if kind == "type":
            text = str(action.get("text", ""))
            if locator is not None:
                locator.SetFocus()
            _assert_action_fresh(action)
            auto.SendKeys(text, interval=0.0, waitTime=0, charMode=True)
            return {"characters": len(text)}

        if kind == "key":
            if locator is not None:
                locator.SetFocus()
            sequence = _key_sequence(action.get("keys"))
            _assert_action_fresh(action)
            auto.SendKeys(sequence, interval=0.0, waitTime=0, charMode=False)
            return {"keys": action.get("keys")}

        if kind in {"click", "double_click", "right_click", "move", "scroll"}:
            x, y = self._screen_point(window, action, locator)
            _assert_action_fresh(action)
            if kind == "click":
                auto.Click(x, y, waitTime=0)
            elif kind == "double_click":
                auto.Click(x, y, waitTime=0)
                auto.Click(x, y, waitTime=0)
            elif kind == "right_click":
                auto.RightClick(x, y, waitTime=0)
            elif kind == "move":
                auto.MoveTo(x, y, moveSpeed=0, waitTime=0)
            else:
                auto.MoveTo(x, y, moveSpeed=0, waitTime=0)
                default_y = action.get("amount", -3) if "delta_x" not in action else 0
                amount_y = quantize_scroll_amount(action.get("delta_y", default_y))
                amount_x = quantize_scroll_amount(action.get("delta_x", 0))
                if amount_y < 0:
                    auto.WheelDown(abs(amount_y), interval=0.0, waitTime=0)
                elif amount_y > 0:
                    auto.WheelUp(amount_y, interval=0.0, waitTime=0)
                if amount_x:
                    _horizontal_wheel(-amount_x)
            return {"screen_x": x, "screen_y": y}

        if kind == "drag":
            start_x, start_y = self._screen_point(
                window,
                {"x": action.get("x"), "y": action.get("y")},
                locator,
            )
            end_x, end_y = self._screen_point(
                window,
                {"x": action.get("to_x"), "y": action.get("to_y")},
                None,
            )
            _assert_action_fresh(action)
            auto.DragDrop(start_x, start_y, end_x, end_y, moveSpeed=0, waitTime=0)
            return {
                "from": {"x": start_x, "y": start_y},
                "to": {"x": end_x, "y": end_y},
            }

        raise ValueError(f"Unsupported GUI action type on Windows: {kind}")

    @staticmethod
    def _screen_point(
        window: dict[str, Any],
        action: dict[str, Any],
        locator: Any | None,
    ) -> tuple[int, int]:
        if locator is not None and action.get("x") is None and action.get("y") is None:
            bounds = _rect_dict(_safe_property(locator, "BoundingRectangle"))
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
