"""Optional provider runtime and HTTPX streaming adapter."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import signal
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx

log = logging.getLogger(__name__)
HOST = Path(__file__).with_name("host.mjs")
MAX_FRAME = 2 * 1024 * 1024


def registry() -> dict[str, Path]:
    from .packages import entries
    result = entries()
    # Retain support for an optional local development manifest.
    location = os.environ.get("LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST")
    if location:
        raw = json.loads(Path(location).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or len(raw) > 64:
            raise ValueError("Invalid provider plugin manifest")
        for name, entry in raw.items():
            if not isinstance(name, str) or not name or not isinstance(entry, str):
                raise ValueError("Invalid provider plugin manifest")
            path = Path(entry)
            if not path.is_absolute() or not path.is_file():
                raise ValueError("Invalid plugin module path")
            result[name] = path.resolve()
    return result


# The subprocess is not a trusted source of text, including error codes.
_RUNTIME_ERRORS = {
    "send": "Provider plugin request failed",
    "stopped": "Provider plugin stopped",
    "frame": "Invalid provider plugin RPC frame",
    "auth": "Unexpected provider plugin credential update",
    "pipe": "Provider plugin pipe failed",
    "data": "Invalid provider plugin RPC data or credential update",
    "result": "Invalid provider plugin response",
    "missing": "Provider plugin is not installed",
    "bun": "Provider plugins require Bun",
    "start": "Could not start provider plugin runtime",
    "model": "Plugin model changed; retry",
    "head": "Invalid provider plugin response head",
}
_HOST_ERRORS = {
    "pat_rejected": "Provider rejected the personal access token",
    "pat_profile": "Provider account lookup failed",
    "pat_exchange": "Personal access token exchange failed",
    "operation": "Provider plugin operation failed",
    "loader": "Provider plugin authentication or loader hook failed",
    "request": "Provider plugin request preparation failed; check the endpoint and model catalog",
    "validation": "Provider plugin rejected the request during validation",
    "fetch": "Provider plugin fetch failed before response headers",
    "response": "Provider plugin returned an invalid response",
    "stream": "Provider plugin failed while reading the response body",
    "timeout": "Provider plugin request timed out",
    "network": "Provider plugin network connection failed",
}
_ERRORS = _RUNTIME_ERRORS | _HOST_ERRORS


class PluginError(ValueError):
    """Only controller-defined diagnostics may leave the runtime."""

    def __init__(self, code):
        self.code = code if isinstance(code, str) and code in _ERRORS else "operation"
        self.retryable = self.code in {"network", "timeout", "stream", "send", "pipe", "stopped"}
        super().__init__(_ERRORS[self.code])


class Process:
    def __init__(self, process, timeout):
        self.process = process
        self.timeout = timeout
        self.id = 0
        self.busy = False
        self.on_auth = None
        self.release_account_lock = lambda: None

    async def send(self, method, params):
        self.id += 1
        self.busy = True
        wire = json.dumps({"id": self.id, "method": method, "params": params}).encode() + b"\n"
        try:
            self.process.stdin.write(wire)
            await asyncio.wait_for(self.process.stdin.drain(), self.timeout)
        except (TimeoutError, OSError) as exc:
            raise PluginError("send") from exc

    async def receive(self):
        try:
            while True:
                data = await asyncio.wait_for(self.process.stdout.readline(), self.timeout)
                if not data:
                    raise PluginError("stopped")
                frame = json.loads(data)
                if not isinstance(frame, dict) or type(frame.get("id")) is not int or frame["id"] != self.id:
                    raise PluginError("frame")
                if "error" in frame:
                    error = frame["error"]
                    code = error.get("code") if isinstance(error, dict) else None
                    failure = PluginError(code if isinstance(code, str) and code in _HOST_ERRORS else "operation")
                    log.warning("Provider plugin RPC failed (code=%s)", failure.code)
                    raise failure
                if frame.get("event") == "auth":
                    if self.on_auth is None:
                        raise PluginError("auth")
                    self.on_auth(frame["auth"])
                    continue
                if "event" not in frame:
                    self.busy = False
                return frame
        except PluginError:
            raise
        except TimeoutError as exc:
            raise PluginError("timeout") from exc
        except OSError as exc:
            raise PluginError("pipe") from exc
        except (ValueError, KeyError) as exc:
            raise PluginError("data") from exc

    async def call(self, method, params):
        await self.send(method, params)
        result = await self.receive()
        if "result" not in result or "event" in result:
            raise PluginError("result")
        return result["result"]

    async def close(self):
        if self.process.stdin:
            self.process.stdin.close()
        if self.process.returncode is None and not self.busy:
            # Give V2's setup cleanup a chance on a normal unload, without
            # letting a plugin hold the controller open during cancellation.
            with suppress(TimeoutError):
                await asyncio.wait_for(self.process.wait(), 0.5)
        if self.process.returncode is None:
            if os.name == "posix" and getattr(self.process, "pid", None):
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
            with suppress(ProcessLookupError):
                self.process.kill()
        with suppress(TimeoutError):
            await asyncio.wait_for(self.process.wait(), 1.0)


# Cap concurrent subprocesses across model and configuration calls.
_slots = asyncio.Semaphore(16)


@asynccontextmanager
async def open_plugin(name, timeout=30):
    entry = registry().get(name)
    if entry is None:
        raise PluginError("missing")
    async with open_entry(entry, timeout, plugin_id=name) as value:
        yield value


@asynccontextmanager
async def open_entry(entry, timeout=30, *, plugin_id=None):
    from .packages import bun_path, root, runtime_env
    bun = bun_path()
    if not bun:
        raise PluginError("bun")
    env = runtime_env()
    async with _slots:
        try:
            proc = await asyncio.create_subprocess_exec(
                bun, str(HOST), cwd=str(entry.parent), env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=MAX_FRAME,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise PluginError("start") from exc
        host = Process(proc, timeout)
        try:
            storage = root() / "storage" / hashlib.sha256(
                (plugin_id or str(entry)).encode()).hexdigest()
            catalog = await host.call("init", {"entry": str(entry), "storage": str(storage)})
            missing = [provider["id"] for provider in catalog if provider.get("needsCatalog")]
            if missing:
                from ..model_metadata import plugin_provider_sources
                sources = await plugin_provider_sources(missing)
                if sources:
                    catalog = await host.call("seedCatalog", {"sources": sources})
            yield host, catalog
        finally:
            await host.close()


class PluginStream(httpx.AsyncByteStream):
    def __init__(self, host, context):
        self.host = host
        self.context = context
        self.closed = False

    async def __aiter__(self):
        try:
            while True:
                frame = await self.host.receive()
                if "result" in frame and "event" not in frame:
                    return
                if frame.get("event") != "chunk":
                    raise httpx.ReadError("Invalid provider plugin stream")
                yield base64.b64decode(frame["data"], validate=True)
        except PluginError as exc:
            if not exc.retryable:
                raise
            raise httpx.ReadError("Provider plugin stream failed") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise httpx.ReadError("Provider plugin stream failed") from exc
        finally:
            await self.aclose()

    async def aclose(self):
        if not self.closed:
            self.closed = True
            await self.context.__aexit__(None, None, None)


class PluginTransport(httpx.AsyncBaseTransport):
    def __init__(self, binding, protocol, timeout, disable_reasoning=False):
        self.binding = binding
        self.protocol = protocol
        self.timeout = timeout
        self.disable_reasoning = disable_reasoning

    async def handle_async_request(self, request):
        if self.binding.get("channel"):
            from .accounts import open_account
            context = open_account(self.binding["channel"], timeout=self.timeout, expected=self.binding)
            host, _, value, auth = await context.__aenter__()
            if value["provider_plugin"]["models"].get(self.binding["model"]) != self.binding["wire_model"]:
                await context.__aexit__(None, None, None)
                raise PluginError("model")
        else:
            context = open_plugin(self.binding["plugin"], self.timeout)
            host, _ = await context.__aenter__()
            auth = self.binding["auth"]
        try:
            await host.send("fetch", {
                "provider": self.binding["provider"], "auth": auth,
                "protocol": self.protocol, "wireModel": self.binding["wire_model"],
                "model": self.binding.get("model"), "sessionID": self.binding.get("session_id"),
                "url": str(request.url), "httpMethod": request.method,
                "headers": dict(request.headers), "body": (await request.aread()).decode("utf-8"),
                # Apply after options.body as well, so a loader cannot silently
                # re-enable reasoning for this explicit summary fallback.
                "disableReasoning": self.disable_reasoning,
            })
            head = await host.receive()
            host.release_account_lock()
            if (head.get("event") != "head" or type(head.get("status")) is not int
                    or not 100 <= head["status"] <= 599 or not isinstance(head.get("headers"), list)
                    or not all(isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) for v in pair)
                               for pair in head["headers"])):
                raise PluginError("head")
            # Fetch already decoded content-encoding; HTTPX must not decode it twice.
            headers = [(key, val) for key, val in head["headers"]
                       if key.lower() not in {"content-encoding", "content-length", "transfer-encoding"}]
            return httpx.Response(head["status"], headers=headers, stream=PluginStream(host, context))
        except BaseException:
            await context.__aexit__(None, None, None)
            raise


def client_options(config, *, disable_reasoning=False):
    if config.plugin:
        return {"transport": PluginTransport(
            {**config.plugin, "session_id": config.session_id},
            config.provider, config.timeout_s, disable_reasoning=disable_reasoning,
        )}
    from ..provider_network import network_client_options

    return network_client_options(config.network_mode, config.url, config.dns_override)
