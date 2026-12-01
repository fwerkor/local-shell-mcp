"""Low-bandwidth human desktop transport, independent of tool/audit RPCs."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

from .fs_ops import release_temp_file_lease, temp_dir, workspace_root
from .worker_compat import file_digest, to_thread

MAX_FRAME_BYTES = 128 * 1024
FRAME_INTERVAL_S = 0.9
FRAME_WIDTH = 1280
FRAME_HEIGHT = 800
FRAME_QUALITY = 46
STREAM_IDLE_S = 120.0
RETAINED_OBSERVATIONS = 3
MAX_WORKER_ACTION_RESPONSE_BYTES = 512 * 1024
MAX_WORKER_UPLOAD_BYTES = 512 * 1024
BINARY_FRAME_CONTENT_TYPE = "application/vnd.lsm.desktop-frame.v1"
MAX_FRAME_HEADER_BYTES = 64 * 1024


@dataclass(frozen=True)
class FrameProfile:
    width: int
    height: int
    quality: int
    max_bytes: int
    interval: float


# A small ladder allows rapid downgrade and cautious recovery. All levels
# stay within the existing wire-size limit and screenshot policy.
FRAME_PROFILES = (
    FrameProfile(480, 300, 30, 12 * 1024, 0.9),
    FrameProfile(800, 500, 38, 32 * 1024, 0.55),
    FrameProfile(1280, 800, 46, 64 * 1024, 0.35),
    FrameProfile(1600, 1000, 56, 96 * 1024, 0.22),
    FrameProfile(1920, 1080, 66, MAX_FRAME_BYTES, 0.15),
)
ADAPTIVE_OBSERVATIONS = 12
FRAME_ACK_TIMEOUT_S = 10.0


@dataclass
class AdaptivePacer:
    level: int = 2
    healthy: int = 0
    unchanged: int = 0
    delivery_s: float = 0.0

    @property
    def profile(self) -> FrameProfile:
        return FRAME_PROFILES[self.level]

    def congested(self) -> None:
        self.level = max(0, self.level - 1)
        self.healthy = 0

    def sample(self, size: int, elapsed: float) -> None:
        if size <= 0 or elapsed <= 0:
            return
        # Observed delivery time includes transport, queueing and decoding.
        # React immediately to slower service and recover gradually.
        self.delivery_s = max(elapsed, 0.75 * self.delivery_s + 0.25 * elapsed)
        if elapsed > max(0.25, self.profile.interval * 0.85):
            self.congested()
        elif elapsed < self.profile.interval * 0.45:
            self.healthy += 1
            if self.healthy >= 5:
                self.level = min(len(FRAME_PROFILES) - 1, self.level + 1)
                self.healthy = 0
        else:
            self.healthy = 0

    @property
    def network_interval(self) -> float:
        return max(self.profile.interval, min(4.0, self.delivery_s * 1.15))

    def interval(self, changed: bool, interactive: bool = False) -> float:
        self.unchanged = 0 if changed or interactive else min(8, self.unchanged + 1)
        # Idle capture is cheap and bounded; input/refresh restores normal pacing.
        return max(self.network_interval, min(0.9, 0.15 * self.unchanged))


def _encode_image(image: Any, profile: FrameProfile | None, *, restart_rows: bool = False) -> bytes:
    from PIL import Image
    image.thumbnail((profile.width, profile.height) if profile else (FRAME_WIDTH, FRAME_HEIGHT), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    for _ in range(5):
        for quality in ((profile.quality, min(32, profile.quality), 22) if profile else (FRAME_QUALITY, 32, 22)):
            output.seek(0)
            output.truncate(0)
            image.save(output, "JPEG", quality=quality, optimize=not restart_rows,
                       **({"restart_marker_rows": 1} if restart_rows else {}))
            if output.tell() <= (profile.max_bytes if profile else MAX_FRAME_BYTES):
                return output.getvalue()
        image.thumbnail((max(240, image.width * 3 // 4), max(160, image.height * 3 // 4)))
    raise ValueError("Desktop frame could not fit the transfer budget")


def compress_frame(path: Path, profile: FrameProfile | None = None, *, restart_rows: bool = False) -> bytes:
    from PIL import Image
    with Image.open(path) as opened, opened.convert("RGB") as image:
        return _encode_image(image, profile, restart_rows=restart_rows)


@dataclass
class FrameEncoder:
    """Cache one encoded frame per viewer, with no cross-session sharing."""

    restart_rows: bool = False
    _key: tuple[bytes, FrameProfile, bool] | None = None
    _image: bytes = b""

    def encode(self, path: Path, profile: FrameProfile) -> bytes:
        with path.open("rb") as source:
            digest = file_digest(source, "blake2s").digest()
        key = (digest, profile, self.restart_rows)
        if key == self._key:
            return self._image
        image = (compress_frame(path, profile, restart_rows=True) if self.restart_rows
                 else compress_frame(path, profile))
        self._key = key
        self._image = image
        return image


    def encode_image(self, image: Any, profile: FrameProfile) -> bytes:
        from PIL import Image
        with image.convert("RGB") as rgb:
            rgb.thumbnail((profile.width, profile.height), Image.Resampling.LANCZOS)
            digest = hashlib.blake2s(str(rgb.size).encode() + rgb.tobytes()).digest()
            key = (digest, profile, self.restart_rows)
            if key != self._key:
                self._image = _encode_image(rgb, profile, restart_rows=self.restart_rows)
                self._key = key
            return self._image


# JPEG restart markers delimit independently encoded MCU rows. Keep the
# header and marker bytes in each segment so reconstruction is byte-exact.
MAX_JPEG_SEGMENTS = 256
_RESTART_MARKER = re.compile(rb"(?=\xff[\xd0-\xd7])")


def _jpeg_segments(image: bytes) -> list[bytes]:
    return _RESTART_MARKER.split(image, maxsplit=MAX_JPEG_SEGMENTS)


def jpeg_delta(previous: bytes, current: bytes, *, binary: bool = False) -> dict[str, Any] | None:
    if not previous or len(current) > MAX_FRAME_BYTES:
        return None
    old, new = _jpeg_segments(previous), _jpeg_segments(current)
    if len(old) != len(new) or not 1 < len(new) <= MAX_JPEG_SEGMENTS:
        return None
    changes = [[i, part if binary else base64.b64encode(part).decode("ascii")]
               for i, part in enumerate(new) if part != old[i]]
    delta = {"base": hashlib.blake2s(previous).hexdigest(),
             "digest": hashlib.blake2s(current).hexdigest(), "changes": changes}
    if binary:
        cost = sum(len(part) + 20 for _, part in changes) + 160
        budget = len(current)
    else:
        cost = len(json.dumps(delta, separators=(",", ":")))
        budget = len(current) * 4 / 3
    if cost >= budget * 0.8:
        return None
    return delta


def restore_jpeg_delta(previous: bytes, delta: Any) -> bytes:
    if not isinstance(delta, dict) or not previous or delta.get("base") != hashlib.blake2s(previous).hexdigest():
        raise ValueError("Desktop delta base mismatch")
    parts = _jpeg_segments(previous)
    changes = delta.get("changes")
    if not 1 < len(parts) <= MAX_JPEG_SEGMENTS or not isinstance(changes, list) or len(changes) > len(parts):
        raise ValueError("Invalid desktop delta segments")
    last = -1
    total = len(previous)
    encoded_total = 0
    for change in changes:
        if not isinstance(change, list) or len(change) != 2:
            raise ValueError("Invalid desktop delta segment")
        index, encoded = change
        if type(index) is not int or not last < index < len(parts) or not isinstance(encoded, (str, bytes)) or len(encoded) > MAX_FRAME_BYTES * 2:
            raise ValueError("Invalid desktop delta segment")
        encoded_total += len(encoded)
        if encoded_total > MAX_FRAME_BYTES * 2:
            raise ValueError("Desktop delta exceeds encoded budget")
        try:
            part = encoded if isinstance(encoded, bytes) else base64.b64decode(encoded, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise ValueError("Invalid desktop delta encoding") from exc
        total += len(part) - len(parts[index])
        if total > MAX_FRAME_BYTES:
            raise ValueError("Desktop delta exceeds frame budget")
        parts[index] = part
        last = index
    image = b"".join(parts)
    if not image.startswith(b"\xff\xd8\xff") or hashlib.blake2s(image).hexdigest() != delta.get("digest"):
        raise ValueError("Invalid reconstructed desktop frame")
    return image


def encode_worker_packet(payload: dict[str, Any]) -> tuple[str, bytes]:
    """Use bounded metadata followed by raw image bytes; retain JSON for old peers."""
    raw = payload.get("image")
    delta = payload.get("image_delta")
    if not isinstance(raw, bytes) and not (isinstance(delta, dict) and any(
        isinstance(part, bytes) for _, part in delta["changes"]
    )):
        return "application/json", json.dumps(payload, separators=(",", ":")).encode()
    header = dict(payload)
    chunks = []
    if isinstance(raw, bytes):
        header["image"] = len(raw)
        chunks.append(raw)
    else:
        header["image_delta"] = {**delta, "changes": [[index, len(part)] for index, part in delta["changes"]]}
        chunks.extend(part for _, part in delta["changes"])
    metadata = json.dumps(header, separators=(",", ":")).encode()
    if len(metadata) > MAX_FRAME_HEADER_BYTES or sum(map(len, chunks)) > MAX_FRAME_BYTES:
        raise ValueError("Desktop packet exceeds transfer budget")
    return BINARY_FRAME_CONTENT_TYPE, b"".join([len(metadata).to_bytes(4, "big"), metadata, *chunks])


def decode_worker_packet(packet: bytes) -> dict[str, Any]:
    if len(packet) < 4 or len(packet) > MAX_WORKER_UPLOAD_BYTES:
        raise ValueError("Invalid desktop packet size")
    length = int.from_bytes(packet[:4], "big")
    if not 0 < length <= MAX_FRAME_HEADER_BYTES or length + 4 > len(packet):
        raise ValueError("Invalid desktop packet metadata")
    header = json.loads(packet[4:4 + length])
    if not isinstance(header, dict):
        raise ValueError("Invalid desktop packet metadata")
    offset = 4 + length
    if len(packet) - offset > MAX_FRAME_BYTES:
        raise ValueError("Desktop packet exceeds transfer budget")

    def take(size: Any) -> bytes:
        nonlocal offset
        if type(size) is not int or size < 0 or offset + size > len(packet):
            raise ValueError("Invalid desktop packet segment size")
        part = packet[offset:offset + size]
        offset += size
        return part

    if "image" in header and "image_delta" not in header:
        header["image"] = take(header["image"])
    elif "image_delta" in header and "image" not in header:
        delta = header["image_delta"]
        if not isinstance(delta, dict) or not isinstance(delta.get("changes"), list) or len(delta["changes"]) > MAX_JPEG_SEGMENTS:
            raise ValueError("Invalid desktop packet delta")
        changes = []
        for change in delta["changes"]:
            if not isinstance(change, list) or len(change) != 2:
                raise ValueError("Invalid desktop packet delta segment")
            changes.append([change[0], take(change[1])])
        delta["changes"] = changes
    else:
        raise ValueError("Missing or ambiguous desktop packet image")
    if offset != len(packet):
        raise ValueError("Trailing desktop packet bytes")
    return header


@dataclass
class DeltaEncodingPolicy:
    """Temporarily prefer compact full JPEGs when deltas stop paying off."""

    misses: int = 0
    cooldown: int = 0

    @property
    def restart_rows(self) -> bool:
        return self.cooldown == 0

    def changed_frame(self, *, attempted: bool, beneficial: bool) -> None:
        if self.cooldown:
            self.cooldown -= 1
        elif attempted:
            self.misses = 0 if beneficial else self.misses + 1
            if self.misses >= 3:
                self.cooldown = 8
                self.misses = 0


@dataclass
class BrowserFrameEncoder:
    """Encode a lossless rectangle against the previous delivered JPEG frame.

    Only used on the acknowledged browser leg. A new connection starts with a
    full frame. The worker protocol remains unchanged.
    """

    previous: Any = None
    previous_id: int | None = None

    def encode(self, image: bytes, frame_id: int) -> tuple[dict[str, Any], bytes]:
        from PIL import Image, ImageChops

        try:
            with Image.open(io.BytesIO(image)) as opened:
                if opened.format != "JPEG" or opened.width > 1920 or opened.height > 1080:
                    self.previous = None
                    self.previous_id = None
                    return {}, image
                current = opened.convert("RGB")
        except (OSError, ValueError):
            self.previous = None
            self.previous_id = None
            return {}, image
        previous, base_id = self.previous, self.previous_id
        self.previous, self.previous_id = current, frame_id
        if previous is None or base_id is None or previous.size != current.size:
            return {}, image
        box = ImageChops.difference(previous, current).getbbox()
        if box is None:
            return {}, image
        left, top, right, bottom = box
        width, height = right - left, bottom - top
        if width * height > current.width * current.height * 0.35:
            return {}, image
        output = io.BytesIO()
        current.crop(box).save(output, "PNG", compress_level=1)
        patch = output.getvalue()
        if len(patch) + 128 >= len(image) * 0.8:
            return {}, image
        return {"patch": {"base_id": base_id, "x": left, "y": top,
                          "width": width, "height": height}}, patch


async def capture_frame(
    manager: Any, window_id: str, profile: FrameProfile | None = None,
    encoder: FrameEncoder | None = None,
) -> tuple[dict[str, Any], bytes]:
    stream_capture = getattr(manager, "frame_for_stream", None)
    data = await stream_capture(window_id) if callable(stream_capture) else await manager.frame(window_id)
    started = time.monotonic()
    captured = data.pop("screenshot_image", None)
    if captured is not None:
        try:
            def encode_memory() -> bytes:
                if profile is not None and encoder is not None:
                    return encoder.encode_image(captured, profile)
                with captured.convert("RGB") as rgb:
                    return _encode_image(rgb, profile)
            task = asyncio.create_task(to_thread(encode_memory))
            try:
                image = await asyncio.shield(task)
            except BaseException:
                with contextlib.suppress(BaseException):
                    await asyncio.shield(task)
                raise
            data["observation_ttl_s"] = max(0.0, float(data["observation_ttl_s"]) - (time.monotonic() - started))
            return data, image
        except BaseException:
            with contextlib.suppress(Exception):
                await manager.discard_frame_observation(window_id, data["observation_id"])
            raise
        finally:
            captured.close()
    path = Path(str(data["screenshot_path"])).expanduser()
    if not path.is_absolute():
        path = workspace_root() / path
    root = temp_dir().resolve()
    if path.parent.resolve() != root or path.resolve().parent != root or not path.name.startswith("gui-frame-") or not path.name.endswith(".png"):
        await manager.discard_frame_observation(window_id, data["observation_id"])
        raise ValueError("Desktop frame is not an internal GUI screenshot")
    try:
        if profile is not None and encoder is not None:
            image = await to_thread(encoder.encode, path, profile)
        elif profile is not None:
            image = await to_thread(compress_frame, path, profile)
        else:
            image = await to_thread(compress_frame, path)
        data["observation_ttl_s"] = max(
            0.0, float(data["observation_ttl_s"]) - (time.monotonic() - started)
        )
        return data, image
    except BaseException:
        with contextlib.suppress(Exception):
            await manager.discard_frame_observation(window_id, data["observation_id"])
        raise
    finally:
        path.unlink(missing_ok=True)
        release_temp_file_lease(path)


def frame_metadata(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "frame",
        "bounds": data["window"]["bounds"],
        "observation_id": data["observation_id"],
        "ttl_s": data["observation_ttl_s"],
        "coordinate_input": data.get("capabilities", {}).get("coordinate_input") is True,
    }


@dataclass
class DesktopStream:
    machine: str
    window_id: str
    key: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    secret: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    frames: asyncio.Queue[tuple[dict[str, Any], bytes]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=1)
    )
    actions: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=8)
    )
    acknowledgements: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=32)
    )
    pending_live_actions: dict[int, str] = field(default_factory=dict)
    last_contact: float | None = None
    force_frame: bool = False
    adaptive: bool = False
    pacer: AdaptivePacer = field(default_factory=AdaptivePacer)
    last_worker_image: bytes = b""

    def enqueue_frame(self, metadata: dict[str, Any], image: bytes) -> None:
        if metadata.get("type") == "frame":
            metadata = {**metadata, "_queued_at": time.monotonic()}
        if self.frames.full():
            _, queued_image = self.frames.get_nowait()
            if self.adaptive and image and queued_image:
                self.pacer.congested()
            if not image and metadata.get("type") == "frame":
                image = queued_image
        self.frames.put_nowait((metadata, image))
        self.last_contact = time.monotonic()

    def drain_actions(self) -> list[dict[str, Any]]:
        result = []
        while not self.actions.empty():
            result.append(self.actions.get_nowait())
        return result


STREAMS: dict[str, DesktopStream] = {}


def worker_frame(stream_id: str, secret: str, machine: str, body: dict[str, Any]) -> dict[str, Any]:
    stream = STREAMS.get(stream_id)
    if (stream is None or stream.machine != machine
            or not hmac.compare_digest(stream.secret, secret)):
        raise PermissionError("Unknown desktop stream")
    if stream.last_contact is not None and time.monotonic() - stream.last_contact > STREAM_IDLE_S:
        STREAMS.pop(stream_id, None)
        raise PermissionError("Desktop stream expired")
    raw = body.get("image")
    delta = body.get("image_delta")
    if delta is not None and (raw is not None or not stream.adaptive):
        raise ValueError("Unexpected desktop delta")
    metadata = body.get("frame")
    if metadata is not None:
        if not isinstance(metadata, dict) or metadata.get("type") != "frame":
            raise ValueError("Invalid desktop frame metadata")
        if not isinstance(metadata.get("observation_id"), str) or not isinstance(metadata.get("bounds"), dict):
            raise ValueError("Incomplete desktop observation")
    errors = body.get("errors")
    acks = body.get("acks", [])
    if not isinstance(acks, list) or len(acks) > 8:
        raise ValueError("Invalid desktop acknowledgements")
    for ack in acks:
        if (not isinstance(ack, dict)
                or not isinstance(ack.get("request_id"), int)
                or isinstance(ack["request_id"], bool)
                or not isinstance(ack.get("ok"), bool)):
            raise ValueError("Invalid desktop acknowledgement")
    if stream.acknowledgements.qsize() + len(acks) > stream.acknowledgements.maxsize:
        raise ValueError("Desktop acknowledgement queue is full")
    if isinstance(metadata, dict) and isinstance(errors, list):
        for error in errors[:1]:
            if isinstance(error, str):
                metadata = {**metadata, "warning": error[:240]}
    if raw is not None:
        if not isinstance(raw, (str, bytes)) or len(raw) > MAX_FRAME_BYTES * 2:
            raise ValueError("Invalid desktop frame")
        try:
            image = raw if isinstance(raw, bytes) else base64.b64decode(raw, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise ValueError("Invalid desktop image encoding") from exc
        if len(image) > MAX_FRAME_BYTES or not image.startswith(b"\xff\xd8\xff"):
            raise ValueError("Invalid JPEG frame")
        stream.last_worker_image = image
        stream.enqueue_frame(metadata, image)
    elif delta is not None:
        if metadata is None:
            raise ValueError("Missing desktop delta metadata")
        image = restore_jpeg_delta(stream.last_worker_image, delta)
        stream.last_worker_image = image
        stream.enqueue_frame(metadata, image)
    elif metadata is not None:
        stream.enqueue_frame(metadata, b"")
    if metadata is None and isinstance(errors, list):
        for error in errors[:1]:
            if isinstance(error, str):
                stream.enqueue_frame({"type": "error", "message": error[:240]}, b"")
    stream.last_contact = time.monotonic()
    for ack in acks:
        stream.acknowledgements.put_nowait({
            "type": "action-ack",
            "request_id": ack["request_id"],
            "ok": ack["ok"],
            **({"message": str(ack["message"])[:240]} if not ack["ok"] and "message" in ack else {}),
            **({"refresh": True} if ack.get("refresh") is True else {}),
        })
    refresh = stream.force_frame
    stream.force_frame = False
    result = {"actions": stream.drain_actions(), "refresh": refresh}
    if stream.adaptive:
        result["profile_level"] = stream.pacer.level
        result["interval_s"] = stream.pacer.network_interval
        result["jpeg_delta"] = True
        result["binary_frame"] = True
    return result


_WORKER_STREAM_TASKS: dict[str, asyncio.Task[None]] = {}
_WORKER_SERVER = ""
_WORKER_HEADERS: dict[str, str] = {}


def configure_worker_stream(server: str, headers: dict[str, str]) -> None:
    global _WORKER_SERVER, _WORKER_HEADERS
    _WORKER_SERVER = server.rstrip("/")
    _WORKER_HEADERS = dict(headers)


async def _post_frame(url: str, payload: dict[str, Any], secret: str, client: httpx.AsyncClient) -> dict[str, Any]:
    content_type, encoded = encode_worker_packet(payload)
    async with client.stream(
        "POST", url, content=encoded,
        headers={**_WORKER_HEADERS, "Content-Type": content_type, "X-LSM-Desktop-Secret": secret},
    ) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > MAX_WORKER_ACTION_RESPONSE_BYTES:
                raise ValueError("Desktop controller response is too large")
            body.extend(chunk)
        value = json.loads(body)
        if not isinstance(value, dict):
            raise ValueError("Invalid desktop controller response")
        return value


async def _worker_stream_loop(stream_id: str, secret: str, window_id: str) -> None:
    import httpx

    from .gui import get_gui_manager

    manager = None
    url = f"{_WORKER_SERVER}/remote/gui/stream/{stream_id}"
    previous_image = b""
    previous_bytes = b""
    delta_enabled = False
    binary_enabled = False
    delta_policy = DeltaEncodingPolicy()
    previous_profile: FrameProfile | None = None
    previous_restart = False
    observations: list[str] = []
    force_frame = True
    pending_errors: list[str] = []
    pending_acks: list[dict[str, Any]] = []
    adaptive = False
    pacer = AdaptivePacer()
    controller_level = len(FRAME_PROFILES) - 1
    controller_interval = 0.0
    encoder = FrameEncoder()
    client = httpx.AsyncClient(timeout=30, follow_redirects=False,
                               limits=httpx.Limits(max_connections=1, max_keepalive_connections=1, keepalive_expiry=30))

    def feedback(result: dict[str, Any], size: int, elapsed: float) -> None:
        nonlocal adaptive, controller_level, controller_interval, delta_enabled, binary_enabled
        level = result.get("profile_level")
        if type(level) is int and 0 <= level < len(FRAME_PROFILES):
            adaptive = True
            delta_enabled = result.get("jpeg_delta") is True
            binary_enabled = result.get("binary_frame") is True
            controller_level = level
            interval = result.get("interval_s")
            controller_interval = (max(FRAME_PROFILES[level].interval, min(4.0, interval))
                                   if type(interval) in (int, float) and 0 < interval <= 4.0
                                   else FRAME_PROFILES[level].interval)
            if size:
                pacer.sample(size, elapsed)

    try:
        manager = get_gui_manager()
        capabilities = (await manager.list_windows()).get("capabilities", {})
        focus_sensitive = capabilities.get("capture_requires_focus") is True
        while True:
            started = time.monotonic()
            if focus_sensitive and not force_frame:
                payload = {}
                if pending_errors:
                    payload["errors"] = pending_errors
                if pending_acks:
                    payload["acks"] = pending_acks
                result = await _post_frame(url, payload, secret, client)
                feedback(result, 0, 0)
                pending_errors = []
                pending_acks = []
                for entry in result.get("actions", []):
                    if not isinstance(entry, dict):
                        continue
                    try:
                        await manager.human_act(window_id, entry["observation_id"], entry["bounds"], [entry["action"]])
                        force_frame = True
                    except Exception as exc:
                        if isinstance(entry.get("request_id"), int):
                            pending_acks.append({"request_id": entry["request_id"], "ok": False, "refresh": True, "message": str(exc)[:240]})
                        else:
                            pending_errors.append(str(exc)[:240])
                    else:
                        if isinstance(entry.get("request_id"), int):
                            pending_acks.append({"request_id": entry["request_id"], "ok": True})
                force_frame = force_frame or bool(result.get("refresh"))
                await asyncio.sleep(max(0.05, (min(0.35, pacer.profile.interval) if adaptive else FRAME_INTERVAL_S) - (time.monotonic() - started)))
                continue
            if len(observations) >= (ADAPTIVE_OBSERVATIONS if adaptive else RETAINED_OBSERVATIONS):
                await manager.discard_frame_observation(window_id, observations.pop(0))
            profile = FRAME_PROFILES[min(pacer.level, controller_level)] if adaptive else None
            encoder.restart_rows = delta_enabled and delta_policy.restart_rows
            data, image = await capture_frame(manager, window_id, profile, encoder) if profile else await capture_frame(manager, window_id)
            observation = data["observation_id"]
            changed = force_frame or hashlib.blake2s(image).digest() != previous_image
            payload: dict[str, Any] = {"frame": frame_metadata(data)}
            if pending_errors:
                payload["errors"] = pending_errors
                pending_errors = []
            if pending_acks:
                payload["acks"] = pending_acks
                pending_acks = []
            wire_size = 0
            if changed:
                attempted = (delta_enabled and not force_frame and encoder.restart_rows
                             and previous_restart and previous_profile == profile)
                delta = jpeg_delta(previous_bytes, image, binary=binary_enabled) if attempted else None
                if delta_enabled:
                    delta_policy.changed_frame(attempted=attempted, beneficial=delta is not None)
                if delta is not None:
                    payload["image_delta"] = delta
                    wire_size = len(encode_worker_packet(payload)[1])
                else:
                    payload["image"] = image if binary_enabled else base64.b64encode(image).decode("ascii")
                    wire_size = len(payload["image"])
                previous_bytes = image
                previous_profile = profile
                previous_restart = encoder.restart_rows
                previous_image = hashlib.blake2s(image).digest()
            try:
                sent_at = time.monotonic()
                result = await _post_frame(url, payload, secret, client)
                feedback(result, wire_size, time.monotonic() - sent_at)
                force_frame = bool(result.get("refresh"))
                for entry in result.get("actions", []):
                    if not isinstance(entry, dict):
                        continue
                    # The browser action carries the exact captured observation and geometry.
                    try:
                        await manager.human_act(window_id, entry["observation_id"], entry["bounds"], [entry["action"]])
                    except Exception as exc:
                        if isinstance(entry.get("request_id"), int):
                            pending_acks.append({"request_id": entry["request_id"], "ok": False, "refresh": True, "message": str(exc)[:240]})
                        else:
                            pending_errors.append(str(exc)[:240])
                    else:
                        if focus_sensitive:
                            force_frame = True
                        if isinstance(entry.get("request_id"), int):
                            pending_acks.append({"request_id": entry["request_id"], "ok": True})
            finally:
                observations.append(observation)
            interval = max(controller_interval, pacer.interval(changed, bool(result.get("actions")) or force_frame)) if adaptive else FRAME_INTERVAL_S
            await asyncio.sleep(max(0.05, interval - (time.monotonic() - started)))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        with contextlib.suppress(Exception):
            await _post_frame(url, {"errors": [str(exc)[:240]]}, secret, client)
    finally:
        await client.aclose()
        if manager is not None:
            for observation_id in observations:
                with contextlib.suppress(Exception):
                    await manager.discard_frame_observation(window_id, observation_id)
        if _WORKER_STREAM_TASKS.get(stream_id) is asyncio.current_task():
            _WORKER_STREAM_TASKS.pop(stream_id, None)


def start_worker_stream(stream_id: str, secret: str, window_id: str) -> None:
    if not _WORKER_SERVER or not _WORKER_HEADERS or not stream_id or not secret or not window_id:
        raise ValueError("Desktop worker stream is not configured")
    previous = _WORKER_STREAM_TASKS.pop(stream_id, None)
    if previous:
        previous.cancel()
    _WORKER_STREAM_TASKS[stream_id] = asyncio.create_task(
        _worker_stream_loop(stream_id, secret, window_id), name=f"desktop-stream-{stream_id}"
    )


def stop_worker_stream(stream_id: str) -> None:
    task = _WORKER_STREAM_TASKS.pop(stream_id, None)
    if task:
        task.cancel()
