"""Bounded, cancellable sign-in flows driven by a provider plugin."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass

from .runtime import PluginError, open_plugin

_TTL = 600
_MAX_FLOWS = 8
_MAX_COMPLETED = 64
logger = logging.getLogger(__name__)


@dataclass
class Flow:
    expires: float
    ready: asyncio.Future
    code: asyncio.Future
    task: asyncio.Task | None = None
    descriptor: dict | None = None
    state: str = "pending"
    name: str | None = None
    error: str | None = None


_flows: dict[str, Flow] = {}


def _prune():
    now = time.monotonic()
    for identity, flow in list(_flows.items()):
        if flow.expires <= now:
            if flow.task:
                flow.task.cancel()
            del _flows[identity]


async def start(plugin, params, save):
    _prune()
    if sum(flow.state == "pending" for flow in _flows.values()) >= _MAX_FLOWS:
        raise ValueError("Too many pending plugin sign-ins")
    # Bound terminal status retention while allowing a lost poll response to be retried.
    completed = [key for key, item in _flows.items() if item.state != "pending"]
    for key in completed[:max(0, len(completed) - _MAX_COMPLETED + 1)]:
        _flows.pop(key, None)
    loop = asyncio.get_running_loop()
    flow = Flow(time.monotonic() + _TTL, loop.create_future(), loop.create_future())
    identity = uuid.uuid4().hex
    _flows[identity] = flow

    async def run():
        stage = "start"
        try:
            async with asyncio.timeout(_TTL), open_plugin(plugin) as (host, _):
                descriptor = await host.call("authorize", params)
                flow.descriptor = descriptor
                if not flow.ready.done():
                    flow.ready.set_result(descriptor)
                host.timeout = _TTL
                stage = "callback"
                code = await flow.code if descriptor["method"] == "code" else None
                # Do not retain the submitted callback URL in a completed flow.
                flow.code = loop.create_future()
                flow.code.set_result(None)
                auth = await host.call("callback", {"code": code})
                # A credential rotation during initial discovery must be stored
                # along with the final catalog, not discarded.
                latest = auth

                def update(value):
                    nonlocal latest
                    latest = value
                host.on_auth = update
                host.timeout = 30
                stage = "discovery"
                catalog = await host.call("discover", {"provider": params["provider"], "auth": auth})
                stage = "save"
                flow.name = save(catalog, latest)
                flow.state = "connected"
        except asyncio.CancelledError:
            flow.state = "cancelled"
            raise
        except Exception as exc:
            flow.state = "failed"
            flow.error = "timeout" if isinstance(exc, TimeoutError) else stage
            if stage == "callback" and isinstance(exc, PluginError) and exc.code in {
                    "pat_rejected", "pat_profile", "pat_exchange"}:
                flow.error = exc.code
            # Do not log exception text: plugins can include codes or credentials.
            logger.warning("Provider plugin authorization failed at %s (%s)", stage, type(exc).__name__)
        finally:
            flow.expires = time.monotonic() + 60
            if not flow.ready.done():
                flow.ready.set_result(None)

    flow.task = asyncio.create_task(run(), name="provider-plugin-sign-in")
    try:
        descriptor = await asyncio.wait_for(asyncio.shield(flow.ready), 35)
        if not descriptor:
            raise ValueError("Provider sign-in could not start")
        return {"flow": identity, **descriptor}
    except BaseException:
        flow.task.cancel()
        _flows.pop(identity, None)
        raise


def get(identity):
    _prune()
    flow = _flows.get(identity)
    if flow is None:
        raise ValueError("Plugin sign-in expired")
    return flow


def status(identity):
    flow = get(identity)
    value = {"state": flow.state, "name": flow.name}
    if flow.error:
        value["error"] = flow.error
    return value


def submit(identity, code):
    flow = get(identity)
    if flow.state != "pending" or not flow.descriptor or flow.descriptor["method"] != "code" or flow.code.done():
        raise ValueError("Plugin sign-in is not waiting for a code")
    if not isinstance(code, str) or not code.strip() or len(code) > 16384:
        raise ValueError("Invalid authorization code")
    flow.code.set_result(code.strip())


async def cancel(identity):
    flow = _flows.pop(identity, None)
    if flow and flow.task and not flow.task.done():
        flow.task.cancel()
        await asyncio.gather(flow.task, return_exceptions=True)


async def shutdown():
    for identity in list(_flows):
        await cancel(identity)
