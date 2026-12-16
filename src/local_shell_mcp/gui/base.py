from __future__ import annotations

import asyncio
import contextlib
import math
import os
import platform
import time
import uuid
from dataclasses import field
from pathlib import Path
from typing import Any, Protocol

from PIL import Image

from ..fs_ops import (
    acquire_temp_file_lease,
    relative_display,
    release_temp_file_lease,
    temp_dir,
)
from ..worker_compat import slotted_dataclass, to_thread
from .limits import (
    GUI_MAX_DEPTH as GUI_MAX_DEPTH,
)
from .limits import (
    GUI_MAX_ELEMENT_TEXT_BYTES as GUI_MAX_ELEMENT_TEXT_BYTES,
)
from .limits import (
    GUI_MAX_ELEMENT_VALUE_BYTES as GUI_MAX_ELEMENT_VALUE_BYTES,
)
from .limits import (
    GUI_MAX_ELEMENTS as GUI_MAX_ELEMENTS,
)
from .limits import (
    GUI_MAX_ELEMENTS_TOTAL_BYTES as GUI_MAX_ELEMENTS_TOTAL_BYTES,
)
from .limits import (
    GUI_MAX_WINDOW_ID_BYTES as GUI_MAX_WINDOW_ID_BYTES,
)
from .limits import (
    GUI_MAX_WINDOW_TEXT_BYTES as GUI_MAX_WINDOW_TEXT_BYTES,
)
from .limits import (
    GUI_MAX_WINDOWS as GUI_MAX_WINDOWS,
)
from .limits import (
    GUI_MAX_WINDOWS_TOTAL_BYTES as GUI_MAX_WINDOWS_TOTAL_BYTES,
)
from .limits import (
    bounded_element as _bounded_element_record,
)
from .limits import (
    bounded_records,
)
from .limits import (
    bounded_window as _bounded_window_record,
)
from .limits import (
    truncate_text as _truncate_gui_text,  # noqa: F401
)

GUI_STATE_TTL_S = 30.0
GUI_STATE_CACHE_LIMIT = 32
GUI_MAX_ACTIONS = 32
GUI_MAX_TOTAL_WAIT_S = 30.0
GUI_MAX_TEXT_BYTES = 4096
GUI_MAX_KEY_PARTS = 16
GUI_MAX_KEYS_BYTES = 256
GUI_MAX_CAPTURE_DIMENSION = 16_384
GUI_MAX_CAPTURE_PIXELS = 64_000_000

_COORDINATE_ACTIONS = {
    "click",
    "double_click",
    "right_click",
    "move",
    "scroll",
    "drag",
}
_HUMAN_ACTIONS = _COORDINATE_ACTIONS | {"type", "key"}
_SEMANTIC_ELEMENT_ACTIONS = {"invoke", "set_value", "select", "expand", "collapse"}
_GUI_ACTIONS = _HUMAN_ACTIONS | _SEMANTIC_ELEMENT_ACTIONS | {"focus", "wait"}


class GuiUnavailableError(RuntimeError):
    """Raised when desktop automation is unavailable in the current session."""


class GuiStaleStateError(RuntimeError):
    """Raised when an action references an expired or changed GUI state."""


def _assert_action_fresh(
    action: dict[str, Any],
    *,
    stale_hint: str = "refresh the GUI observation and try again",
) -> None:
    raw_deadline = action.get("_observation_deadline")
    if raw_deadline is None:
        return
    try:
        deadline = float(raw_deadline)
    except (TypeError, ValueError):
        raise GuiStaleStateError(
            f"GUI observation deadline is invalid; {stale_hint}"
        ) from None
    if time.monotonic() > deadline:
        raise GuiStaleStateError(
            f"GUI observation expired while preparing input; {stale_hint}"
        )


@slotted_dataclass
class GuiSnapshot:
    window: dict[str, Any]
    elements: list[dict[str, Any]]
    locators: dict[str, Any] = field(default_factory=dict)
    screenshot_path: str | None = None
    capabilities: dict[str, Any] = field(default_factory=dict)
    screenshot_image: Image.Image | None = None


class GuiBackend(Protocol):
    name: str

    async def list_windows(self) -> dict[str, Any]: ...

    async def snapshot(
        self,
        window_id: str,
        *,
        screenshot_path: Path | None,
        include_elements: bool,
        max_elements: int,
        max_depth: int,
    ) -> GuiSnapshot: ...

    async def perform_action(
        self,
        window: dict[str, Any],
        locator: Any | None,
        action: dict[str, Any],
    ) -> dict[str, Any]: ...

    async def focus_window(self, window: dict[str, Any]) -> None: ...


@slotted_dataclass
class _StateRecord:
    state_id: str
    window: dict[str, Any]
    locators: dict[str, Any]
    created_at: float


def _backend_for_platform() -> GuiBackend:
    system = platform.system()
    if system == "Windows":
        from .windows import WindowsGuiBackend

        return WindowsGuiBackend()
    if system == "Darwin":
        from .macos import MacOSGuiBackend

        return MacOSGuiBackend()
    if system == "Linux":
        from .linux import LinuxGuiBackend

        return LinuxGuiBackend()
    raise GuiUnavailableError(f"GUI automation is unsupported on {system or platform.platform()}")


def _bounded_elements(
    elements: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str]]:
    bounded = bounded_records(elements[:GUI_MAX_ELEMENTS], _bounded_element_record, GUI_MAX_ELEMENTS_TOTAL_BYTES)
    return bounded, {record["id"] for record in bounded if isinstance(record.get("id"), str)}


def _bounded_window_records(windows: Any) -> list[dict[str, Any]]:
    if not isinstance(windows, list):
        return []
    return bounded_records(windows[:GUI_MAX_WINDOWS], _bounded_window_record, GUI_MAX_WINDOWS_TOTAL_BYTES)


def _normalize_capture_image(image: Image.Image, window: dict[str, Any]) -> Image.Image:
    bounds = window.get("bounds")
    if not isinstance(bounds, dict):
        return image
    try:
        width = int(bounds["width"])
        height = int(bounds["height"])
    except (KeyError, TypeError, ValueError):
        return image
    if width <= 0 or height <= 0:
        return image
    if width > GUI_MAX_CAPTURE_DIMENSION or height > GUI_MAX_CAPTURE_DIMENSION or width * height > GUI_MAX_CAPTURE_PIXELS:
        raise GuiUnavailableError(f"GUI window dimensions exceed the safe screenshot budget: {width}x{height}")
    image_width, image_height = image.size
    if (image_width <= 0 or image_height <= 0 or image_width > GUI_MAX_CAPTURE_DIMENSION
            or image_height > GUI_MAX_CAPTURE_DIMENSION or image_width * image_height > GUI_MAX_CAPTURE_PIXELS):
        raise GuiUnavailableError("Captured GUI image exceeds the safe screenshot budget")
    image.load()
    return image if image.size == (width, height) else image.resize((width, height), Image.Resampling.LANCZOS)


def _normalize_screenshot_coordinates(path: Path, window: dict[str, Any]) -> None:
    with Image.open(path) as image:
        normalized = _normalize_capture_image(image, window)
        if normalized is not image:
            with normalized:
                normalized.save(path, format="PNG")


def _read_stream_screenshot(path: Path, window: dict[str, Any]) -> Image.Image:
    with Image.open(path) as image:
        normalized = _normalize_capture_image(image, window)
        if normalized is image:
            return image.convert("RGB")
        with normalized:
            return normalized.convert("RGB")


def _bounds_tuple(value: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(value, dict):
        return None
    try:
        return (
            int(value["x"]),
            int(value["y"]),
            int(value["width"]),
            int(value["height"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _prepare_gui_screenshot_path(prefix: str) -> Path:
    directory = temp_dir()
    try:
        directory.chmod(0o700)
    except OSError as exc:
        if os.name != "nt":
            raise GuiUnavailableError(
                "Could not secure the GUI screenshot directory"
            ) from exc
    path = directory / f"{prefix}-{uuid.uuid4().hex}.png"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(path, flags, 0o600)
    os.close(fd)
    try:
        path.chmod(0o600)
    except OSError as exc:
        if os.name != "nt":
            path.unlink(missing_ok=True)
            raise GuiUnavailableError("Could not secure the GUI screenshot file") from exc
    try:
        acquire_temp_file_lease(path)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _secure_gui_screenshot_file(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError as exc:
        if os.name != "nt":
            raise GuiUnavailableError("Could not secure the GUI screenshot file") from exc


def _window_relative_elements(
    elements: list[dict[str, Any]],
    window: dict[str, Any],
) -> list[dict[str, Any]]:
    window_bounds = _bounds_tuple(window.get("bounds"))
    if window_bounds is None:
        return [dict(element) for element in elements]
    window_x, window_y, _width, _height = window_bounds
    normalized = []
    for element in elements:
        item = dict(element)
        bounds = _bounds_tuple(element.get("bounds"))
        if bounds is not None:
            x, y, width, height = bounds
            item["bounds"] = {
                "x": x - window_x,
                "y": y - window_y,
                "width": width,
                "height": height,
            }
        normalized.append(item)
    return normalized


def _validate_window_relative_point(
    window: dict[str, Any],
    x: Any,
    y: Any,
    *,
    label: str,
) -> None:
    bounds = _bounds_tuple(window.get("bounds"))
    if bounds is None:
        raise ValueError("Target window has invalid bounds")
    _window_x, _window_y, width, height = bounds
    try:
        px = int(x)
        py = int(y)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} requires integer x and y coordinates") from exc
    if px < 0 or py < 0 or px >= width or py >= height:
        raise ValueError(
            f"{label} ({px}, {py}) is outside the selected window "
            f"({width}x{height})"
        )


def _validate_coordinate_action(
    window: dict[str, Any],
    action: dict[str, Any],
    *,
    has_locator: bool,
) -> None:
    kind = str(action["type"])
    has_x = action.get("x") is not None
    has_y = action.get("y") is not None
    if has_x != has_y:
        raise ValueError(f"{kind} requires both x and y when either coordinate is provided")
    if has_x:
        _validate_window_relative_point(
            window,
            action["x"],
            action["y"],
            label=f"{kind} point",
        )
    elif not has_locator:
        raise ValueError(f"{kind} requires x and y, or an element_id")

    if kind == "drag":
        if action.get("to_x") is None or action.get("to_y") is None:
            raise ValueError("drag requires to_x and to_y")
        _validate_window_relative_point(
            window,
            action["to_x"],
            action["to_y"],
            label="drag destination",
        )


def quantize_scroll_amount(value: Any, *, limit: int = 100) -> int:
    amount = float(value)
    if amount == 0:
        return 0
    magnitude = max(1, min(math.ceil(abs(amount)), limit))
    return -magnitude if amount < 0 else magnitude


async def _await_native_operation(awaitable: Any) -> Any:
    task = asyncio.create_task(awaitable)
    try:
        return await asyncio.shield(task)
    except BaseException:
        with contextlib.suppress(BaseException):
            await asyncio.shield(task)
        raise


def _cleanup_gui_screenshot(path: Path) -> None:
    path.unlink(missing_ok=True)
    release_temp_file_lease(path)


class GuiManager:
    """Own short-lived observed states and dispatch actions to the native backend."""

    def __init__(self, backend: GuiBackend | None = None) -> None:
        self._backend = backend or _backend_for_platform()
        self._states: dict[str, _StateRecord] = {}
        self._frame_observations: dict[str, _StateRecord] = {}
        self._lock = asyncio.Lock()
        self._execution_lock = asyncio.Lock()

    @property
    def backend_name(self) -> str:
        return self._backend.name

    async def list_windows(self) -> dict[str, Any]:
        result = await self._backend.list_windows()
        result.setdefault("backend", self._backend.name)
        result["windows"] = _bounded_window_records(result.get("windows"))
        return result

    async def snapshot(
        self,
        window_id: str,
        *,
        screenshot: bool = True,
        include_elements: bool = True,
        max_elements: int = 300,
        max_depth: int = 12,
    ) -> dict[str, Any]:
        max_elements = max(1, min(int(max_elements), GUI_MAX_ELEMENTS))
        max_depth = max(1, min(int(max_depth), GUI_MAX_DEPTH))
        screenshot_path: Path | None = None
        if screenshot:
            screenshot_path = _prepare_gui_screenshot_path("gui")

        async def capture_snapshot() -> GuiSnapshot:
            return await _await_native_operation(
                self._backend.snapshot(
                    str(window_id),
                    screenshot_path=screenshot_path,
                    include_elements=include_elements,
                    max_elements=max_elements,
                    max_depth=max_depth,
                )
            )

        async def publish_snapshot(
            snapshot: GuiSnapshot,
            captured_at: float,
        ) -> dict[str, Any]:
            if screenshot_path is not None:
                if snapshot.screenshot_path is None:
                    _cleanup_gui_screenshot(screenshot_path)
                elif (
                    not screenshot_path.is_file()
                    or screenshot_path.stat().st_size <= 0
                ):
                    raise GuiUnavailableError(
                        "GUI backend did not produce the requested screenshot"
                    )
                else:
                    _secure_gui_screenshot_file(screenshot_path)
                    normalize = asyncio.create_task(
                        to_thread(
                            _normalize_screenshot_coordinates,
                            screenshot_path,
                            snapshot.window,
                        )
                    )
                    try:
                        await asyncio.shield(normalize)
                    except BaseException:
                        with contextlib.suppress(BaseException):
                            await asyncio.shield(normalize)
                        raise

            # Include locator availability in the same bounded row budget as
            # the observation. It says only whether an ID can be resolved.
            observed_elements = [
                {**element, "actionable": isinstance(element.get("id"), str)
                 and element["id"] in snapshot.locators}
                for element in snapshot.elements[:GUI_MAX_ELEMENTS]
                if isinstance(element, dict)
            ]
            bounded_elements, kept_ids = _bounded_elements(observed_elements)
            bounded_locators = {
                element_id: locator
                for element_id, locator in snapshot.locators.items()
                if element_id in kept_ids
            }
            bounded_window = _bounded_window_record(snapshot.window)
            if bounded_window is None:
                raise GuiUnavailableError("GUI backend returned unsafe window metadata")

            state_id = uuid.uuid4().hex
            now = time.monotonic()
            remaining_ttl = max(0.0, GUI_STATE_TTL_S - (now - captured_at))
            if remaining_ttl <= 0:
                raise GuiStaleStateError(
                    "GUI observation expired while preparing the captured state; "
                    "capture a fresh state and try again"
                )
            async with self._lock:
                self._prune_locked(now)
                if len(self._states) >= GUI_STATE_CACHE_LIMIT:
                    raise GuiUnavailableError(
                        "Too many active GUI states; "
                        "retry after an existing state expires or is consumed"
                    )
                self._states[state_id] = _StateRecord(
                    state_id=state_id,
                    window=dict(snapshot.window),
                    locators=bounded_locators,
                    created_at=captured_at,
                )

            return {
                "backend": self._backend.name,
                "state_id": state_id,
                "state_ttl_s": remaining_ttl,
                "window": bounded_window,
                "elements": _window_relative_elements(bounded_elements, bounded_window),
                "capabilities": snapshot.capabilities,
                "screenshot_path": snapshot.screenshot_path,
            }

        try:
            async with self._execution_lock:
                snapshot = await capture_snapshot()
                captured_at = time.monotonic()
                return await publish_snapshot(snapshot, captured_at)
        except BaseException:
            if screenshot_path is not None:
                _cleanup_gui_screenshot(screenshot_path)
            raise


    async def frame(self, window_id: str) -> dict[str, Any]:
        return await self._frame(window_id, in_memory=False)

    async def frame_for_stream(self, window_id: str) -> dict[str, Any]:
        """Internal frame capture; image objects never cross the GUI RPC boundary."""
        return await self._frame(window_id, in_memory=True)

    async def _frame(self, window_id: str, *, in_memory: bool) -> dict[str, Any]:
        screenshot_path: Path | None = None
        image: Image.Image | None = None
        keep_image = False
        keep_file = False
        try:
            async with self._execution_lock:
                snapshot = None
                memory_capture = getattr(self._backend, "snapshot_memory", None)
                if in_memory and callable(memory_capture):
                    snapshot = await _await_native_operation(memory_capture(str(window_id)))
                if snapshot is None:
                    screenshot_path = _prepare_gui_screenshot_path("gui-frame")
                    snapshot = await _await_native_operation(
                        self._backend.snapshot(str(window_id), screenshot_path=screenshot_path,
                                               include_elements=False, max_elements=1, max_depth=1)
                    )
                captured_at = time.monotonic()
                if in_memory and snapshot.screenshot_image is not None:
                    image = snapshot.screenshot_image
                    normalized = await _await_native_operation(to_thread(_normalize_capture_image, image, snapshot.window))
                    if normalized is not image:
                        image.close()
                        image = normalized
                else:
                    if (screenshot_path is None or snapshot.screenshot_path is None
                            or not screenshot_path.is_file() or screenshot_path.stat().st_size <= 0):
                        raise GuiUnavailableError("GUI backend did not produce the requested screenshot")
                    _secure_gui_screenshot_file(screenshot_path)
                    if in_memory:
                        image = await _await_native_operation(to_thread(_read_stream_screenshot, screenshot_path, snapshot.window))
                    else:
                        await _await_native_operation(to_thread(_normalize_screenshot_coordinates, screenshot_path, snapshot.window))
                bounded_window = _bounded_window_record(snapshot.window)
                if bounded_window is None:
                    raise GuiUnavailableError("GUI backend returned unsafe window metadata")
                observation_id = uuid.uuid4().hex
                now = time.monotonic()
                remaining_ttl = max(0.0, GUI_STATE_TTL_S - (now - captured_at))
                if remaining_ttl <= 0:
                    raise GuiStaleStateError(
                        "GUI frame expired while preparing the captured image; "
                        "capture a fresh frame and try again"
                    )
                async with self._lock:
                    self._prune_locked(now)
                    if len(self._frame_observations) >= GUI_STATE_CACHE_LIMIT:
                        raise GuiUnavailableError(
                            "Too many active GUI frame observations; "
                            "retry after an existing observation expires"
                        )
                    self._frame_observations[observation_id] = _StateRecord(
                        state_id=observation_id,
                        window=dict(snapshot.window),
                        locators={},
                        created_at=captured_at,
                    )
                keep_file = not in_memory
                keep_image = in_memory
                return {
                    "backend": self._backend.name,
                    "window": bounded_window,
                    "capabilities": snapshot.capabilities,
                    "observation_id": observation_id,
                    "observation_ttl_s": remaining_ttl,
                    **({"screenshot_image": image} if in_memory else {"screenshot_path": snapshot.screenshot_path}),
                }
        finally:
            if screenshot_path is not None and not keep_file:
                _cleanup_gui_screenshot(screenshot_path)
            if image is not None and not keep_image:
                image.close()


    async def act(
        self,
        window_id: str,
        state_id: str,
        actions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self._validate_action_batch(actions)

        results: list[dict[str, Any]] = []
        async with self._execution_lock:
            async with self._lock:
                self._prune_locked(time.monotonic())
                record = self._states.pop(state_id, None)
            if record is None:
                raise GuiStaleStateError(
                    "GUI state is stale, unknown, or already consumed; call gui_state again"
                )
            if str(record.window.get("id")) != str(window_id):
                raise GuiStaleStateError(
                    "GUI state belongs to a different window; call gui_state again"
                )

            normalized: list[tuple[dict[str, Any], Any | None]] = []
            for index, raw_action in enumerate(actions):
                action = dict(raw_action)
                kind = str(action.get("type") or "").strip().lower()
                if not kind:
                    raise ValueError(f"actions[{index}].type is required")
                action["type"] = kind
                target = action.get("element_id")
                locator = None
                if target is not None:
                    locator = record.locators.get(str(target))
                    if locator is None:
                        raise ValueError(f"Unknown element_id {target!r} for state {state_id}")
                if kind in _COORDINATE_ACTIONS:
                    _validate_coordinate_action(
                        record.window,
                        action,
                        has_locator=locator is not None,
                    )
                normalized.append((action, locator))

            for index, (action, locator) in enumerate(normalized):
                if time.monotonic() - record.created_at > GUI_STATE_TTL_S:
                    raise GuiStaleStateError(
                        "GUI state expired during action batch; call gui_state again"
                    )
                action["_observation_deadline"] = (
                    record.created_at + GUI_STATE_TTL_S
                )
                if action["type"] in _COORDINATE_ACTIONS:
                    await self._assert_window_geometry_unchanged(record.window)
                    # Native backends can try the accessibility action before
                    # focusing. They must prepare focus and revalidate geometry
                    # themselves if a physical pointer fallback is necessary.
                    semantic_first = (
                        action["type"] == "click"
                        and locator is not None
                        and getattr(self._backend, "semantic_click_first", False)
                    )
                    if not semantic_first:
                        await _await_native_operation(
                            self._backend.focus_window(record.window)
                        )
                        await self._assert_window_geometry_unchanged(record.window)
                        action["_focus_prepared"] = True
                _assert_action_fresh(action, stale_hint="call gui_state again")
                result = await _await_native_operation(
                    self._backend.perform_action(record.window, locator, action)
                )
                results.append({"index": index, "type": action["type"], **(result or {})})

        return {
            "backend": self._backend.name,
            "state_id": state_id,
            "window_id": str(window_id),
            "state_consumed": True,
            "actions": results,
        }

    async def human_act(
        self,
        window_id: str,
        observation_id: str,
        observed_bounds: dict[str, Any],
        actions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        expected_bounds = _bounds_tuple(observed_bounds)
        if expected_bounds is None:
            raise ValueError("Observed window bounds are invalid")
        self._validate_action_batch(actions)

        normalized: list[dict[str, Any]] = []
        for index, raw_action in enumerate(actions):
            action = dict(raw_action)
            kind = str(action.get("type") or "").strip().lower()
            if not kind:
                raise ValueError(f"actions[{index}].type is required")
            if kind not in _HUMAN_ACTIONS:
                raise ValueError(f"Unsupported human GUI action type: {kind}")
            if action.get("element_id") is not None:
                raise ValueError("Human GUI actions do not accept element_id")
            action["type"] = kind
            if kind in _COORDINATE_ACTIONS:
                _validate_coordinate_action(
                    {"bounds": dict(observed_bounds)},
                    action,
                    has_locator=False,
                )
            normalized.append(action)

        results: list[dict[str, Any]] = []
        async with self._execution_lock:
            async with self._lock:
                self._prune_locked(time.monotonic())
                observation = self._frame_observations.get(str(observation_id))
            if observation is None:
                raise GuiStaleStateError(
                    "Displayed GUI frame is stale or unknown; refresh the frame and try again"
                )
            if str(observation.window.get("id")) != str(window_id):
                raise GuiStaleStateError(
                    "Displayed GUI frame belongs to a different window; refresh it and try again"
                )
            if _bounds_tuple(observation.window.get("bounds")) != expected_bounds:
                raise GuiStaleStateError(
                    "Displayed GUI frame bounds do not match the action; refresh it and try again"
                )
            observed_window = observation.window
            for index, action in enumerate(normalized):
                if time.monotonic() - observation.created_at > GUI_STATE_TTL_S:
                    raise GuiStaleStateError(
                        "Displayed GUI frame expired during input; refresh it and try again"
                    )
                action["_observation_deadline"] = (
                    observation.created_at + GUI_STATE_TTL_S
                )
                await self._assert_window_geometry_unchanged(
                    observed_window,
                    stale_hint="refresh the displayed frame and try again",
                )
                if action["type"] in _COORDINATE_ACTIONS:
                    await _await_native_operation(
                        self._backend.focus_window(observed_window)
                    )
                    await self._assert_window_geometry_unchanged(
                        observed_window,
                        stale_hint="refresh the displayed frame and try again",
                    )
                    _validate_coordinate_action(
                        observed_window,
                        action,
                        has_locator=False,
                    )
                    action["_focus_prepared"] = True
                if action["type"] in {"type", "key"}:
                    await _await_native_operation(
                        self._backend.focus_window(observed_window)
                    )
                _assert_action_fresh(
                    action,
                    stale_hint="refresh the displayed frame and try again",
                )
                result = await _await_native_operation(
                    self._backend.perform_action(observed_window, None, action)
                )
                results.append({"index": index, "type": action["type"], **(result or {})})

        return {
            "backend": self._backend.name,
            "window_id": str(window_id),
            "human_control": True,
            "actions": results,
        }

    @staticmethod
    def _validate_action_batch(actions: list[dict[str, Any]]) -> None:
        if not actions:
            raise ValueError("actions must contain at least one GUI action")
        if len(actions) > GUI_MAX_ACTIONS:
            raise ValueError(f"actions may contain at most {GUI_MAX_ACTIONS} GUI actions")
        total_wait = 0.0
        for index, raw_action in enumerate(actions):
            kind = str(raw_action.get("type") or "").strip().lower()
            if not kind:
                raise ValueError(f"actions[{index}].type is required")
            if kind not in _GUI_ACTIONS:
                raise ValueError(f"Unsupported GUI action type: {kind}")

            target = raw_action.get("element_id")
            if target is not None and not str(target).strip():
                raise ValueError(f"actions[{index}].element_id must not be empty")
            if kind in _COORDINATE_ACTIONS:
                has_x = raw_action.get("x") is not None
                has_y = raw_action.get("y") is not None
                if has_x != has_y:
                    raise ValueError(
                        f"{kind} requires both x and y when either coordinate is provided"
                    )
                if target is None and not has_x:
                    raise ValueError(
                        f"actions[{index}] requires x and y, or an element_id"
                    )
                if kind == "drag" and (
                    raw_action.get("to_x") is None or raw_action.get("to_y") is None
                ):
                    raise ValueError(f"actions[{index}] drag requires to_x and to_y")
            if kind == "type" and raw_action.get("text") is None:
                raise ValueError(f"actions[{index}].text is required for type")
            if kind == "key" and raw_action.get("keys") is None:
                raise ValueError(f"actions[{index}].keys is required for key")
            if kind in _SEMANTIC_ELEMENT_ACTIONS and target is None:
                raise ValueError(f"actions[{index}].element_id is required for {kind}")
            if kind in _SEMANTIC_ELEMENT_ACTIONS - {"set_value"} and any(
                raw_action.get(k) is not None for k in ("x", "y", "to_x", "to_y")
            ):
                raise ValueError(f"{kind} is a semantic-only action and does not accept coordinates")

            text = raw_action.get("text")
            if text is not None and len(str(text).encode("utf-8")) > GUI_MAX_TEXT_BYTES:
                raise ValueError(
                    f"actions[{index}].text may not exceed {GUI_MAX_TEXT_BYTES} UTF-8 bytes"
                )
            keys = raw_action.get("keys")
            if keys is not None:
                if isinstance(keys, str):
                    key_parts = [
                        part.strip()
                        for part in keys.replace("+", " ").split()
                        if part.strip()
                    ]
                    key_bytes = len(keys.encode("utf-8"))
                elif isinstance(keys, list):
                    key_parts = [str(part).strip() for part in keys if str(part).strip()]
                    key_bytes = sum(len(part.encode("utf-8")) for part in key_parts)
                else:
                    raise ValueError(
                        f"actions[{index}].keys must be a string or list"
                    )
                if not key_parts:
                    raise ValueError(
                        f"actions[{index}].keys must contain at least one key"
                    )
                if len(key_parts) > GUI_MAX_KEY_PARTS:
                    raise ValueError(
                        f"actions[{index}].keys may contain at most {GUI_MAX_KEY_PARTS} parts"
                    )
                if key_bytes > GUI_MAX_KEYS_BYTES:
                    raise ValueError(
                        f"actions[{index}].keys may not exceed {GUI_MAX_KEYS_BYTES} UTF-8 bytes"
                    )
            if kind != "wait":
                continue
            try:
                seconds = float(raw_action.get("seconds", 1.0))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"actions[{index}].seconds must be numeric") from exc
            total_wait += max(0.0, min(seconds, 30.0))
        if total_wait > GUI_MAX_TOTAL_WAIT_S:
            raise ValueError(
                f"Total GUI wait time may not exceed {GUI_MAX_TOTAL_WAIT_S:g} seconds"
            )

    async def _current_window(
        self,
        window_id: str,
        stale_hint: str = "call gui_state again",
    ) -> dict[str, Any]:
        current = await self._backend.list_windows()
        wanted = str(window_id)
        match = next(
            (item for item in current.get("windows", []) if str(item.get("id")) == wanted),
            None,
        )
        if match is None:
            raise GuiStaleStateError(
                f"Target window is no longer available; {stale_hint}"
            )
        return match

    async def refresh_state(self, window_id: str, state_id: str) -> dict[str, Any]:
        now = time.monotonic()
        async with self._lock:
            self._prune_locked(now)
            record = self._states.get(state_id)
            if record is None:
                raise GuiStaleStateError(
                    "GUI state is stale, unknown, or already consumed; call gui_state again"
                )
            if str(record.window.get("id")) != str(window_id):
                raise GuiStaleStateError(
                    "GUI state belongs to a different window; call gui_state again"
                )
            remaining_ttl = max(0.0, GUI_STATE_TTL_S - (now - record.created_at))
        return {"state_id": state_id, "state_ttl_s": remaining_ttl}

    async def discard_state(self, window_id: str, state_id: str) -> dict[str, Any]:
        async with self._lock:
            record = self._states.get(str(state_id))
            if record is None:
                return {"state_id": str(state_id), "discarded": False}
            if str(record.window.get("id")) != str(window_id):
                raise GuiStaleStateError(
                    "GUI state belongs to a different window; call gui_state again"
                )
            self._states.pop(str(state_id), None)
        return {"state_id": str(state_id), "discarded": True}

    async def refresh_frame_observation(
        self,
        window_id: str,
        observation_id: str,
    ) -> dict[str, Any]:
        now = time.monotonic()
        async with self._lock:
            self._prune_locked(now)
            record = self._frame_observations.get(str(observation_id))
            if record is None:
                raise GuiStaleStateError(
                    "Displayed GUI frame is stale or unknown; refresh the frame and try again"
                )
            if str(record.window.get("id")) != str(window_id):
                raise GuiStaleStateError(
                    "Displayed GUI frame belongs to a different window; refresh it and try again"
                )
            remaining_ttl = max(0.0, GUI_STATE_TTL_S - (now - record.created_at))
        return {
            "observation_id": str(observation_id),
            "observation_ttl_s": remaining_ttl,
        }

    async def discard_frame_observation(
        self,
        window_id: str,
        observation_id: str,
    ) -> dict[str, Any]:
        async with self._lock:
            record = self._frame_observations.get(str(observation_id))
            if record is None:
                return {
                    "observation_id": str(observation_id),
                    "discarded": False,
                }
            if str(record.window.get("id")) != str(window_id):
                raise GuiStaleStateError(
                    "Displayed GUI frame belongs to a different window; "
                    "refresh it and try again"
                )
            self._frame_observations.pop(str(observation_id), None)
        return {
            "observation_id": str(observation_id),
            "discarded": True,
        }

    async def _assert_window_geometry_unchanged(
        self,
        observed: dict[str, Any],
        *,
        stale_hint: str = "call gui_state again",
    ) -> None:
        match = await self._current_window(str(observed.get("id")), stale_hint)
        old_bounds = _bounds_tuple(observed.get("bounds"))
        new_bounds = _bounds_tuple(match.get("bounds"))
        if old_bounds is not None and new_bounds is not None and old_bounds != new_bounds:
            raise GuiStaleStateError(f"Target window moved or resized; {stale_hint}")

    def _prune_locked(self, now: float) -> None:
        expired = [
            state_id
            for state_id, record in self._states.items()
            if now - record.created_at > GUI_STATE_TTL_S
        ]
        for state_id in expired:
            self._states.pop(state_id, None)
        expired_observations = [
            observation_id
            for observation_id, record in self._frame_observations.items()
            if now - record.created_at > GUI_STATE_TTL_S
        ]
        for observation_id in expired_observations:
            self._frame_observations.pop(observation_id, None)


_manager: GuiManager | None = None


def get_gui_manager() -> GuiManager:
    global _manager
    if _manager is None:
        _manager = GuiManager()
    return _manager


def reset_gui_manager() -> None:
    global _manager
    _manager = None


def display_screenshot_path(path: Path) -> str:
    return relative_display(path)
