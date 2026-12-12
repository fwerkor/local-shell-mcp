from __future__ import annotations

import asyncio

import pytest

from local_shell_mcp.webui import schedule_routes


@pytest.mark.asyncio
async def test_shutdown_schedule_worker_cancels_active_tasks():
    cancelled = False

    async def slow_schedule_run():
        nonlocal cancelled
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise

    task = asyncio.create_task(slow_schedule_run())
    schedule_routes._ACTIVE.add(task)
    task.add_done_callback(schedule_routes._ACTIVE.discard)
    await asyncio.sleep(0)

    await asyncio.wait_for(schedule_routes.shutdown_schedule_worker(), timeout=1.0)
    assert cancelled is True
    assert task.cancelled()
    assert not schedule_routes._ACTIVE


@pytest.mark.asyncio
async def test_shutdown_generations_runs_subagent_shutdown_on_timeout(monkeypatch):
    from local_shell_mcp.webui import generation_routes, subagent_task_host

    subagent_shutdown_called = False
    release_stubborn = asyncio.Event()

    async def stubborn_generation():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await release_stubborn.wait()

    async def fake_shutdown_subagent_tasks():
        nonlocal subagent_shutdown_called
        subagent_shutdown_called = True

    monkeypatch.setattr(subagent_task_host, "shutdown_subagent_tasks", fake_shutdown_subagent_tasks)

    orig_wait_for = asyncio.wait_for

    async def fast_wait_for(aw, timeout=None):
        return await orig_wait_for(aw, timeout=0.05)

    monkeypatch.setattr(generation_routes.asyncio, "wait_for", fast_wait_for)

    task = asyncio.create_task(stubborn_generation())
    generation_routes._TASKS["gen-test-timeout"] = task
    await asyncio.sleep(0)

    try:
        await orig_wait_for(generation_routes.shutdown_generations(), timeout=1.0)
        assert subagent_shutdown_called is True
    finally:
        release_stubborn.set()
        await asyncio.gather(task, return_exceptions=True)
        generation_routes._TASKS.pop("gen-test-timeout", None)
        generation_routes._SHUTDOWN_TASKS.discard(task)


@pytest.mark.asyncio
async def test_shutdown_event_workers_snapshots_before_cancel():
    from local_shell_mcp.webui import event_triggers

    async def worker_loop():
        await asyncio.sleep(60)

    task = asyncio.create_task(worker_loop())
    event_triggers._WORKERS["ev-test"] = task
    task.add_done_callback(lambda _: event_triggers._WORKERS.pop("ev-test", None))
    await asyncio.sleep(0)

    await asyncio.wait_for(event_triggers.shutdown_event_workers(), timeout=1.0)
    assert task.cancelled()
    assert not event_triggers._WORKERS
