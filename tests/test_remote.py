

import asyncio
import contextlib
import ctypes
import http.client
import json
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from local_shell_mcp import remote
from local_shell_mcp.settings import get_settings


@pytest.mark.asyncio
async def test_remote_invites_use_requested_origin_prune_expired_entries_and_validate_names(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.delenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL", raising=False)
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager.invites["expired"] = remote.RemoteInvite(
        code="expired",
        name=None,
        workdir=None,
        expires_at=0,
    )

    result = await manager.create_invite(
        "worker-a",
        "/workspace",
        120,
        base_url="https://control.example.test",
    )

    assert result["join_url"] == "https://control.example.test/join"
    assert "https://control.example.test/join" in result["command"]
    assert result["persistent_command"] == result["command"] + ' --persist && export PATH="${LOCAL_SHELL_MCP_WORKER_BIN_DIR:-$HOME/.local/bin}:$PATH"'
    assert result["powershell_join_url"] == "https://control.example.test/join.ps1"
    assert "https://control.example.test/join.ps1" in result["powershell_command"]
    assert result["powershell_persistent_command"].endswith(" -Persist")
    assert "expired" not in manager.invites
    with pytest.raises(ValueError, match="unsupported characters"):
        await manager.create_invite("bad/name")
    with pytest.raises(ValueError, match="128 characters"):
        await manager.create_invite("x" * 129)



@pytest.mark.asyncio
async def test_timed_out_remote_job_is_skipped_on_next_poll(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    with pytest.raises(TimeoutError, match="remote job timed out"):
        await manager.call("worker-a", "list_files", {"path": "."}, timeout_s=0.01)

    cancelled_job = await worker.queue.get()
    worker.queue.put_nowait(cancelled_job)
    worker.queue.put_nowait({"id": "job-valid", "tool": "list_files", "args": {}})
    result = await manager.poll(worker.token)

    assert result["job"]["id"] == "job-valid"
    assert cancelled_job["id"] not in manager.cancelled_jobs
    assert cancelled_job["id"] not in manager.pending


@pytest.mark.asyncio
async def test_remote_poll_updates_machine_resource_info(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    worker.queue.put_nowait({"id": "job-1", "tool": "list_files", "args": {}})

    await manager.poll(
        worker.token,
        {
            "resources": {
                "cpu_percent": 23.4,
                "cpu_count": 16,
                "memory_percent": 61.2,
                "memory_used_bytes": 6_120,
                "memory_total_bytes": 10_000,
                "sampled_at": 123.5,
            }
        },
    )

    assert worker.info["cpu_percent"] == 23.4
    assert worker.info["cpu_count"] == 16
    assert worker.info["memory_percent"] == 61.2
    assert worker.info["memory_used_bytes"] == 6_120
    assert worker.info["memory_total_bytes"] == 10_000
    assert worker.info["sampled_at"] == 123.5


@pytest.mark.asyncio
async def test_cancelled_unclaimed_tombstone_does_not_use_live_queue_capacity(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_MAX_PENDING_JOBS", "1")
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    with pytest.raises(TimeoutError, match="remote job timed out"):
        await manager.call("worker-a", "list_files", {"path": "."}, timeout_s=0.01)

    assert manager.pending_machines == {}
    assert manager.pending == {}
    assert worker.queue.qsize() == 1

    admitted = asyncio.create_task(
        manager.call("worker-a", "list_files", {"path": "admitted"}, timeout_s=10)
    )
    await asyncio.sleep(0)
    assert len(manager.pending_machines) == 1
    assert worker.queue.qsize() == 2

    with pytest.raises(RuntimeError, match="queue is full"):
        await manager.call("worker-a", "list_files", {"path": "again"}, timeout_s=1)

    admitted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await admitted


@pytest.mark.asyncio
async def test_execution_rpc_budget_includes_queue_and_result_grace(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    call = asyncio.create_task(
        manager.call(
            "worker-a",
            "run_shell_tool",
            {"command": "echo ok", "timeout_s": 23},
            execution_timeout_s=23,
            queue_timeout_s=17,
        )
    )
    await asyncio.sleep(0)
    queued_job = worker.queue._queue[0]

    assert queued_job["expires_at"] == pytest.approx(
        100.0 + 17.0 + 23.0 + remote.REMOTE_RESULT_GRACE_S
    )

    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call


@pytest.mark.asyncio
async def test_worker_job_outbox_sender_drains_and_accepts_persisted_result(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(remote, "_worker_state_dir", lambda: tmp_path / "worker-state")

    async def execute(_tool, _args):
        return {"exit_code": 0, "stdout": "finished\n"}

    monkeypatch.setattr(remote, "execute_worker_tool", execute)
    monkeypatch.setattr(
        remote, "_worker_post_json",
        lambda *_args, **_kwargs: {"ok": True, "data": {"accepted": True}},
    )
    job = {"id": "job-outbox", "tool": "run_shell_tool", "args": {}}

    await remote._run_worker_job(job, "https://controller.test", {}, 1.0)

    outbox_dir = remote._worker_result_outbox_dir()
    outbox_files = list(outbox_dir.glob("*.json"))
    assert len(outbox_files) == 1
    persisted = json.loads(outbox_files[0].read_text(encoding="utf-8"))
    assert persisted["job_id"] == "job-outbox"
    assert persisted["data"] == {"exit_code": 0, "stdout": "finished\n"}

    accepted = asyncio.Event()
    submitted = []

    async def submit(result, _server, _headers, _heartbeat_interval_s):
        submitted.append(result)
        accepted.set()
        return {"ok": True, "data": {"accepted": True}}

    monkeypatch.setattr(remote, "_submit_worker_result_with_heartbeat", submit)
    sender = asyncio.create_task(
        remote._worker_result_outbox_sender("https://controller.test", {}, 1.0, set())
    )
    try:
        await asyncio.wait_for(accepted.wait(), timeout=15)
        assert submitted[0]["job_id"] == "job-outbox"
        async def wait_until_drained():
            while outbox_files[0].exists():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_until_drained(), timeout=15)
        assert not outbox_files[0].exists()
    finally:
        sender.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sender


@pytest.mark.asyncio
async def test_poll_requires_upgrade_before_dequeuing_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    worker.queue.put_nowait({"id": "job-valid", "tool": "list_files", "args": {}})

    mismatch = await manager.poll(
        worker.token,
        {
            "protocol_version": 1,
            "worker_version": "0.0.0",
        },
    )

    assert mismatch == {
        "job": None,
        "upgrade": {
            "required": True,
            "version": remote.__version__,
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        },
        "poll_timeout_s": 25.0,
        "reset_generation": 0,
    }
    assert worker.queue.qsize() == 1
    assert worker.info["lsm_version"] == "0.0.0"
    assert worker.info["poll_protocol_version"] == 1

    protocol2 = await manager.poll(
        worker.token,
        {
            "protocol_version": 2,
            "worker_version": "4.3.1",
        },
    )
    from local_shell_mcp.remote_worker_routes import worker_bundle_manifest

    manifest = worker_bundle_manifest()
    assert protocol2["job"] is None
    assert protocol2["upgrade"] == {
        "required": True,
        "version": remote.__version__,
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "sha256": manifest["sha256"],
        "manifest_path": "/remote/worker-bundle.tgz?manifest=1",
    }
    assert worker.queue.qsize() == 1

    # Same-package-version workers at protocol 6 have PTY relay, but no GUI stream.
    # Require their automatic runtime refresh on the next poll.
    assert remote.REMOTE_WORKER_TERMINAL_PROTOCOL_VERSION == 6
    assert remote.REMOTE_WORKER_DESKTOP_STREAM_PROTOCOL_VERSION == 7
    assert remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION - 1 == 6
    stale_protocol = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION - 1,
            "worker_version": remote.__version__,
        },
    )
    assert stale_protocol["job"] is None
    assert stale_protocol["upgrade"] == {
        "required": True,
        "version": remote.__version__,
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
    }
    assert worker.queue.qsize() == 1

    matched = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
        },
    )
    assert matched["job"]["id"] == "job-valid"
    assert matched["upgrade"] == {
        "required": False,
        "version": remote.__version__,
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
    }
    assert matched["poll_timeout_s"] == 25.0


@pytest.mark.asyncio
async def test_poll_clamps_to_worker_timeout_and_returns_current_controller_value(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_POLL_TIMEOUT_S", "50")
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    captured = []

    async def fake_poll_wait(queue, timeout_s):  # noqa: ANN001
        assert queue is worker.queue
        captured.append(timeout_s)
        raise TimeoutError

    monkeypatch.setattr(remote, "_wait_for_remote_poll_item", fake_poll_wait)

    # Control the deadline clock: real scheduling overhead may exceed the
    # default pytest.approx tolerance on a loaded CI runner.
    with monkeypatch.context() as clock:
        clock.setattr(asyncio.get_running_loop(), "time", lambda: 100.0)
        result = await manager.poll(worker.token, {"poll_timeout_s": 10})

    assert captured == [10.0]
    assert result["poll_timeout_s"] == 50.0


@pytest.mark.asyncio
async def test_shutdown_interrupt_wakes_waiting_remote_poll(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_POLL_TIMEOUT_S", "50")
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    remote._prepare_remote_polls_for_server_start()  # noqa: SLF001
    try:
        poll = asyncio.create_task(manager.poll(worker.token))
        for _ in range(10):
            if remote._REMOTE_POLL_SHUTDOWN_WAITERS:  # noqa: SLF001
                break
            await asyncio.sleep(0)

        assert len(remote._REMOTE_POLL_SHUTDOWN_WAITERS) == 1  # noqa: SLF001
        assert remote._interrupt_remote_polls_for_shutdown() == 1  # noqa: SLF001
        with pytest.raises(remote.RemoteControllerShuttingDown, match="shutting down"):
            await poll
        assert not remote._REMOTE_POLL_SHUTDOWN_WAITERS  # noqa: SLF001

        with pytest.raises(remote.RemoteControllerShuttingDown, match="shutting down"):
            await manager.poll(worker.token)
    finally:
        remote._prepare_remote_polls_for_server_start()  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["cancel", "shutdown"])
async def test_interrupted_poll_returns_dequeued_job_to_worker_queue(interrupt, monkeypatch):
    queue = asyncio.Queue()
    job = {"id": "job-in-flight", "tool": "list_files", "args": {}}
    queue.put_nowait(job)
    remote._prepare_remote_polls_for_server_start()
    wait_returned, resume = asyncio.Event(), asyncio.Event()
    real_wait = asyncio.wait

    async def gated_wait(*args, **kwargs):
        # Freeze the poll after its get task has completed but before it can
        # consume the wait result. An event from Queue.get alone does not
        # guarantee this ordering on all asyncio implementations.
        result = await real_wait(*args, **kwargs)
        wait_returned.set()
        await resume.wait()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "wait", gated_wait)
        poll = asyncio.create_task(remote._wait_for_remote_poll_item(queue, 30))
        try:
            await asyncio.wait_for(wait_returned.wait(), timeout=30)
            assert queue.empty()
            assert not poll.done()
            if interrupt == "cancel":
                poll.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await poll
            else:
                remote._interrupt_remote_polls_for_shutdown()
                resume.set()
                with pytest.raises(remote.RemoteControllerShuttingDown):
                    await poll
            assert not remote._REMOTE_POLL_SHUTDOWN_WAITERS
        finally:
            remote._prepare_remote_polls_for_server_start()
            if not poll.done():
                poll.cancel()
                await asyncio.gather(poll, return_exceptions=True)

    assert queue.qsize() == 1
    assert await remote._wait_for_remote_poll_item(queue, 30) == job
    assert queue.empty()


@pytest.mark.asyncio
async def test_remote_queue_is_bounded_per_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_MAX_PENDING_JOBS", "1")
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    for index in range(4):
        worker.queue.put_nowait({"id": f"already-queued-{index}"})

    with pytest.raises(RuntimeError, match="physical queue backlog is full"):
        await manager.call("worker-a", "list_files", {"path": "."}, timeout_s=1)


@pytest.mark.asyncio
async def test_lane_aware_worker_routes_transfer_jobs_separately(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    transfer_call = asyncio.create_task(
        manager.call("worker-a", "transfer_stat", {"path": "."}, timeout_s=2)
    )
    interactive_call = asyncio.create_task(
        manager.call("worker-a", "list_files", {"path": "."}, timeout_s=2)
    )
    await asyncio.sleep(0)

    interactive = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
            "lane": remote.REMOTE_WORKER_INTERACTIVE_LANE,
        },
    )
    transfer = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
            "lane": remote.REMOTE_WORKER_TRANSFER_LANE,
        },
    )

    assert interactive["job"]["tool"] == "list_files"
    assert transfer["job"]["tool"] == "transfer_stat"
    await manager.submit_result(
        worker.token,
        {"job_id": interactive["job"]["id"], "ok": True, "data": []},
    )
    await manager.submit_result(
        worker.token,
        {"job_id": transfer["job"]["id"], "ok": True, "data": {"type": "directory"}},
    )
    await interactive_call
    await transfer_call


@pytest.mark.asyncio
async def test_upgrade_hold_preserves_compatible_worker_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_WORKER_UPGRADE_HOLD", "worker-a")
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    worker.queue.put_nowait({"id": "hold-job", "tool": "list_files", "args": {}})
    response = await manager.poll(worker.token, {
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "worker_version": "6.0.0",
    })
    assert response["upgrade"]["required"] is False
    assert response["job"]["id"] == "hold-job"

    outdated = await manager.poll(worker.token, {
        "protocol_version": 1,
        "worker_version": "6.0.0",
    })
    assert outdated["upgrade"]["required"] is True

    monkeypatch.delenv("LOCAL_SHELL_MCP_REMOTE_WORKER_UPGRADE_HOLD")
    normal = await manager.poll(worker.token, {
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "worker_version": "6.0.0",
    })
    assert normal["upgrade"]["required"] is True


@pytest.mark.asyncio
async def test_compatible_worker_upgrade_failure_does_not_starve_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.delenv("LOCAL_SHELL_MCP_REMOTE_WORKER_UPGRADE_HOLD", raising=False)
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    payload = {
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "worker_version": "old-compatible",
    }

    first = await manager.poll(worker.token, payload)
    assert first["upgrade"]["required"] is True
    assert first["job"] is None

    worker.queue.put_nowait({"id": "after-failed-upgrade", "tool": "list_files", "args": {}})
    next_poll = await manager.poll(worker.token, payload)
    assert next_poll["upgrade"]["required"] is False
    assert next_poll["job"]["id"] == "after-failed-upgrade"

    incompatible = await manager.poll(worker.token, {**payload, "protocol_version": 1})
    assert incompatible["upgrade"]["required"] is True

    worker.compatible_upgrade_retry_at = 0.0
    retry = await manager.poll(worker.token, payload)
    assert retry["upgrade"]["required"] is True


@pytest.mark.asyncio
async def test_invalid_worker_poll_protocol_uses_legacy_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        info={"poll_protocol_version": "future"},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    call = asyncio.create_task(
        manager.call("worker-a", "transfer_stat", {"path": "."}, timeout_s=2)
    )
    await asyncio.sleep(0)

    assert worker.queue.qsize() == 1
    assert worker.transfer_queue.qsize() == 0
    stale = await manager.poll(
        worker.token,
        {"protocol_version": 1, "worker_version": remote.__version__},
    )
    assert stale["job"] is None
    assert stale["upgrade"]["required"] is True

    polled = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
            "lane": remote.REMOTE_WORKER_TRANSFER_LANE,
        },
    )
    await manager.submit_result(
        worker.token,
        {"job_id": polled["job"]["id"], "ok": True, "data": {"type": "directory"}},
    )
    await call


@pytest.mark.asyncio
async def test_lane_upgrade_migrates_queued_transfer_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        info={"poll_protocol_version": 1},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name

    call = asyncio.create_task(
        manager.call("worker-a", "transfer_stat", {"path": "."}, timeout_s=2)
    )
    await asyncio.sleep(0)
    assert worker.queue.qsize() == 1
    assert worker.transfer_queue.qsize() == 0

    polled = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
            "lane": remote.REMOTE_WORKER_TRANSFER_LANE,
        },
    )

    assert polled["job"]["tool"] == "transfer_stat"
    assert worker.queue.qsize() == 0
    await manager.submit_result(
        worker.token,
        {"job_id": polled["job"]["id"], "ok": True, "data": {"type": "directory"}},
    )
    await call

def _serve_worker_posts(handler_cls):
    import http.server

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _close_worker_http_pool() -> None:
    for idle in remote._WORKER_HTTP_POOL.values():  # noqa: SLF001
        for conn in idle:
            conn.close()
    remote._WORKER_HTTP_POOL.clear()  # noqa: SLF001


def test_worker_post_json_reuses_one_keepalive_connection(monkeypatch):
    import http.server

    connections = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            connections.append(self.client_address)
            super().setup()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = b'{"ok": true, "data": {"registered": true}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server, thread = _serve_worker_posts(Handler)
    monkeypatch.setattr(remote, "_WORKER_HTTP_POOL", {})
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/remote/poll"
        first = remote._worker_post_json(url, {"n": 1}, {"Authorization": "Bearer token"}, 5)  # noqa: SLF001
        second = remote._worker_post_json(url, {"n": 2}, {"Authorization": "Bearer token"}, 5)  # noqa: SLF001
    finally:
        _close_worker_http_pool()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert first == second == {"ok": True, "data": {"registered": True}}
    assert len(connections) == 1


def test_worker_post_json_handles_timeouts_errors_and_redirects_without_curl(monkeypatch):
    import http.server
    import time as time_module

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            if self.path == "/slow":
                time_module.sleep(0.5)
                body = b'{"ok": true, "data": {}}'
                self.send_response(200)
            elif self.path == "/denied":
                body = b"<html>Cloudflare 1010</html>"
                self.send_response(403)
            elif self.path == "/moved":
                self.send_response(307)
                self.send_header("Location", "/final")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            else:
                body = b'{"ok": true, "data": {"path": "/final"}}'
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(OSError):
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    server, thread = _serve_worker_posts(Handler)
    monkeypatch.setattr(remote, "_WORKER_HTTP_POOL", {})
    monkeypatch.setattr(remote.shutil, "which", lambda name: None)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(TimeoutError, match="timed out"):
            remote._worker_post_json(f"{base}/slow", {}, {}, 0.2)  # noqa: SLF001
        with pytest.raises(RuntimeError, match="failed with 403: <html>Cloudflare 1010</html>"):
            remote._worker_post_json(f"{base}/denied", {}, {}, 5)  # noqa: SLF001
        assert remote._worker_post_json(f"{base}/moved", {"a": 1}, {}, 5) == {  # noqa: SLF001
            "ok": True, "data": {"path": "/final"},
        }
    finally:
        _close_worker_http_pool()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_worker_post_json_retries_after_a_stale_pooled_connection(monkeypatch):
    import http.server
    import socket

    connections = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            connections.append(self.client_address)
            super().setup()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = b'{"ok": true, "data": {"pong": true}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server, thread = _serve_worker_posts(Handler)
    monkeypatch.setattr(remote, "_WORKER_HTTP_POOL", {})
    url = f"http://127.0.0.1:{server.server_address[1]}/remote/poll"
    try:
        first = remote._worker_post_json(url, {}, {}, 5)  # noqa: SLF001
        pooled = [conn for idle in remote._WORKER_HTTP_POOL.values() for conn in idle]  # noqa: SLF001
        assert len(pooled) == 1
        # The server drops the idle connection without the client knowing.
        pooled[0].sock.shutdown(socket.SHUT_RDWR)

        second = remote._worker_post_json(url, {}, {}, 5)  # noqa: SLF001
    finally:
        _close_worker_http_pool()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert first == second == {"ok": True, "data": {"pong": True}}
    assert len(connections) == 2


@pytest.mark.asyncio
async def test_worker_result_cancellation_terminates_active_curl(monkeypatch):
    started = threading.Event()
    killed = threading.Event()

    class FakePopen:
        def __init__(self, command, *, stdin, stdout, stderr, creationflags):  # noqa: ANN001
            assert command[0] == "/usr/bin/curl"
            assert stdin is subprocess.PIPE
            assert stdout is subprocess.PIPE
            assert stderr is subprocess.PIPE
            assert creationflags == remote._worker_subprocess_creationflags()  # noqa: SLF001
            self.returncode = None

        def communicate(self, input):  # noqa: A002, ANN001
            assert input == b'{"job_id": "job-1"}'
            started.set()
            killed.wait(1)
            self.returncode = -9
            return b"", b"terminated"

        def kill(self):
            killed.set()

    monkeypatch.setattr(remote, "_worker_url_has_env_proxy", lambda url: True)
    monkeypatch.setattr(remote.shutil, "which", lambda name: "/usr/bin/curl" if name == "curl" else None)
    monkeypatch.setattr(remote.subprocess, "Popen", FakePopen)

    submission = asyncio.create_task(
        remote._worker_post_json_forever(  # noqa: SLF001
            "https://example.test/remote/result",
            {"job_id": "job-1"},
            {"Authorization": "Bearer token"},
            30,
            "submit result",
        )
    )
    assert await asyncio.to_thread(started.wait, 1)

    submission.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(submission, timeout=1)

    assert killed.is_set()


def test_worker_post_json_curl_reports_non_2xx_body(monkeypatch):
    def fake_run(  # noqa: A002, ARG001
        command, *, input, capture_output, check, creationflags
    ):
        assert creationflags == remote._worker_subprocess_creationflags()  # noqa: SLF001
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=b"<html>Cloudflare 1010</html>\nLOCAL_SHELL_MCP_HTTP_STATUS:403",
            stderr=b"",
        )

    monkeypatch.setattr(remote.shutil, "which", lambda name: "/usr/bin/curl" if name == "curl" else None)
    monkeypatch.setattr(remote.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="failed with 403: <html>Cloudflare 1010</html>"):
        remote._worker_post_json_with_curl(  # noqa: SLF001
            "https://example.test/remote/register", b'{"invite": "abc"}', {}, None,
        )


def test_worker_curl_subprocess_hides_windows_console(monkeypatch):
    monkeypatch.setattr(remote, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(remote.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    assert remote._worker_subprocess_creationflags() == 0x08000000  # noqa: SLF001


def test_worker_poll_request_timeout_uses_only_advertised_values():
    assert remote._worker_poll_request_timeout_s({"poll_timeout_s": 25}) == 35  # noqa: SLF001
    assert remote._worker_poll_request_timeout_s({"poll_timeout_s": 4.5}) == 14.5  # noqa: SLF001
    assert remote._worker_poll_request_timeout_s({}) is None  # noqa: SLF001
    for value in (None, 0, -1, "invalid", float("nan")):
        assert remote._worker_poll_request_timeout_s({"poll_timeout_s": value}) is None  # noqa: SLF001


def test_worker_poll_payload_advertises_current_long_poll_budget(monkeypatch):
    monkeypatch.setattr(
        remote,
        "_worker_resource_snapshot",
        lambda: {"cpu_percent": 12.5, "memory_percent": 34.5},
    )
    assert remote._worker_poll_payload() == {  # noqa: SLF001
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "worker_version": remote.__version__,
        "resources": {"cpu_percent": 12.5, "memory_percent": 34.5},
    }
    assert remote._worker_poll_payload(27)["poll_timeout_s"] == 17  # noqa: SLF001


def test_worker_resource_snapshot_calculates_cpu_and_memory(monkeypatch):
    monkeypatch.setattr(remote, "_WORKER_CPU_SAMPLE", None)
    monkeypatch.setattr(remote, "_WORKER_RESOURCE_SAMPLE", None)
    monkeypatch.setattr(remote, "_WORKER_RESOURCE_SAMPLE_GENERATION", "runtime-a")
    monkeypatch.setattr(remote, "_WORKER_RESOURCE_SAMPLE_SEQUENCE", 0)
    cpu = iter([(1000, 200), (1200, 250)])
    monotonic = iter([10.0, 12.0])
    monkeypatch.setattr(remote, "_read_worker_cpu_times", lambda: next(cpu))
    monkeypatch.setattr(remote, "_read_worker_memory", lambda: (1000, 500))
    monkeypatch.setattr(remote.os, "getloadavg", lambda: (2.0, 1.0, 0.5), raising=False)
    monkeypatch.setattr(remote.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(remote.time, "monotonic", lambda: next(monotonic))

    first = remote._worker_resource_snapshot()  # noqa: SLF001
    second = remote._worker_resource_snapshot()  # noqa: SLF001

    assert first["cpu_percent"] == 50.0
    assert first["sample_generation"] == "runtime-a"
    assert first["sample_sequence"] == 1
    assert second["cpu_percent"] == 75.0
    assert second["sample_sequence"] == 2
    assert second["cpu_count"] == 4
    assert second["memory_percent"] == 50.0
    assert second["memory_used_bytes"] == 500
    assert second["memory_total_bytes"] == 1000


def test_worker_resource_snapshot_reuses_short_lived_sample(monkeypatch):
    monkeypatch.setattr(remote, "_WORKER_CPU_SAMPLE", None)
    monkeypatch.setattr(remote, "_WORKER_RESOURCE_SAMPLE", None)
    monkeypatch.setattr(remote, "_read_worker_cpu_times", lambda: (1000, 200))
    monkeypatch.setattr(remote, "_read_worker_memory", lambda: (1000, 500))
    monkeypatch.setattr(remote.os, "getloadavg", lambda: (1.0, 0.5, 0.25), raising=False)
    monkeypatch.setattr(remote.os, "cpu_count", lambda: 4)
    monotonic = iter([10.0, 10.5])
    monkeypatch.setattr(remote.time, "monotonic", lambda: next(monotonic))

    first = remote._worker_resource_snapshot()  # noqa: SLF001
    second = remote._worker_resource_snapshot()  # noqa: SLF001

    assert second == first


def test_worker_resource_readers_linux(monkeypatch):
    monkeypatch.setattr(remote.sys, "platform", "linux")
    samples = {
        "/proc/stat": "cpu  100 5 25 200 10 0 0 0 50 10\n",
        "/proc/meminfo": "MemTotal: 1000 kB\nMemAvailable: 400 kB\n",
    }
    monkeypatch.setattr(
        remote.Path,
        "read_text",
        lambda path, **kwargs: samples[str(path).replace("\\", "/")],
    )

    assert remote._read_worker_cpu_times() == (340, 210)  # noqa: SLF001
    assert remote._read_worker_memory() == (1_024_000, 614_400)  # noqa: SLF001


def test_worker_resource_readers_windows(monkeypatch):
    monkeypatch.setattr(remote.sys, "platform", "win32")

    class Kernel32:
        @staticmethod
        def GetSystemTimes(idle, kernel, user):  # noqa: N802, ANN001
            idle._obj.dwLowDateTime = 10
            kernel._obj.dwLowDateTime = 30
            user._obj.dwLowDateTime = 20
            return 1

        @staticmethod
        def GlobalMemoryStatusEx(status):  # noqa: N802, ANN001
            status._obj.ullTotalPhys = 1_000
            status._obj.ullAvailPhys = 250
            return 1

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=Kernel32()), raising=False)

    assert remote._read_worker_cpu_times() == (50, 10)  # noqa: SLF001
    assert remote._read_worker_memory() == (1_000, 750)  # noqa: SLF001


def test_worker_resource_readers_darwin(monkeypatch):
    monkeypatch.setattr(remote.sys, "platform", "darwin")

    def mach_host_self():
        return 42

    def host_statistics(host, flavor, info_ptr, count_ptr):  # noqa: ANN001
        assert host == 42
        assert flavor == 3
        assert ctypes.cast(count_ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value == 4
        ticks = ctypes.cast(info_ptr, ctypes.POINTER(ctypes.c_uint32 * 4)).contents
        ticks[:] = (10, 20, 30, 40)
        return 0

    libsystem = SimpleNamespace(
        mach_host_self=mach_host_self,
        host_statistics=host_statistics,
    )
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: libsystem)

    def fake_run(command, **kwargs):  # noqa: ANN001, ARG001
        if command == ["sysctl", "-n", "hw.memsize"]:
            return SimpleNamespace(stdout="1048576\n")
        assert command == ["vm_stat"]
        return SimpleNamespace(
            stdout=(
                "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
                "Pages free: 10.\n"
                "Pages inactive: 20.\n"
                "Pages speculative: 5.\n"
                "Pages active: 100.\n"
            )
        )

    monkeypatch.setattr(remote.subprocess, "run", fake_run)

    assert remote._read_worker_cpu_times() == (100, 30)  # noqa: SLF001
    assert remote._read_worker_memory() == (1_048_576, 905_216)  # noqa: SLF001


def test_worker_resource_readers_freebsd(monkeypatch):
    monkeypatch.setattr(remote.sys, "platform", "freebsd14")

    def fake_run(command, **kwargs):  # noqa: ANN001, ARG001
        if command == ["sysctl", "-n", "kern.cp_time"]:
            return SimpleNamespace(stdout="10 20 30 40 50\n")
        assert command == [
            "sysctl",
            "-n",
            "hw.physmem",
            "vm.stats.vm.v_page_size",
            "vm.stats.vm.v_free_count",
            "vm.stats.vm.v_inactive_count",
        ]
        return SimpleNamespace(stdout="1048576\n4096\n10\n20\n")

    monkeypatch.setattr(remote.subprocess, "run", fake_run)

    assert remote._read_worker_cpu_times() == (150, 50)  # noqa: SLF001
    assert remote._read_worker_memory() == (1_048_576, 925_696)  # noqa: SLF001


def test_worker_resource_readers_fail_closed(monkeypatch):
    monkeypatch.setattr(remote.sys, "platform", "linux")
    monkeypatch.setattr(
        remote.Path,
        "read_text",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("unavailable")),
    )
    assert remote._read_worker_cpu_times() is None  # noqa: SLF001
    assert remote._read_worker_memory() is None  # noqa: SLF001

    monkeypatch.setattr(remote.sys, "platform", "plan9")
    assert remote._read_worker_cpu_times() is None  # noqa: SLF001
    assert remote._read_worker_memory() is None  # noqa: SLF001


def test_merge_worker_resource_usage_validates_metrics():
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    remote._merge_worker_resource_usage(  # noqa: SLF001
        worker,
        {
            "resources": {
                "cpu_percent": 120,
                "memory_percent": -1,
                "cpu_count": 16.9,
                "memory_used_bytes": "6120",
                "memory_total_bytes": float("nan"),
                "sampled_at": True,
            }
        },
    )

    assert worker.info == {
        "cpu_percent": 100.0,
        "cpu_count": 16,
        "memory_used_bytes": 6120,
    }
    remote._merge_worker_resource_usage(worker, {"resources": "invalid"})  # noqa: SLF001
    assert worker.info["cpu_percent"] == 100.0


def test_merge_worker_resource_usage_rejects_stale_and_clears_unavailable_metrics():
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        info={
            "sample_generation": "runtime-a",
            "sample_sequence": 2,
            "sampled_at": 200.0,
            "cpu_percent": 75.0,
            "memory_percent": 60.0,
            "memory_used_bytes": 600,
            "memory_total_bytes": 1000,
        },
    )

    remote._merge_worker_resource_usage(  # noqa: SLF001
        worker,
        {
            "resources": {
                "sample_generation": "runtime-a",
                "sample_sequence": 1,
                "sampled_at": 300.0,
                "cpu_percent": 10.0,
                "memory_percent": 20.0,
            }
        },
    )
    assert worker.info["sample_sequence"] == 2
    assert worker.info["sampled_at"] == 200.0
    assert worker.info["cpu_percent"] == 75.0
    assert worker.info["memory_percent"] == 60.0

    remote._merge_worker_resource_usage(  # noqa: SLF001
        worker,
        {
            "resources": {
                "sample_generation": "runtime-a",
                "sample_sequence": 3,
                "sampled_at": 150.0,
                "cpu_percent": None,
                "memory_percent": None,
                "memory_used_bytes": None,
                "memory_total_bytes": None,
            }
        },
    )
    assert worker.info["sample_sequence"] == 3
    assert worker.info["sampled_at"] == 150.0
    assert "cpu_percent" not in worker.info
    assert "memory_percent" not in worker.info
    assert "memory_used_bytes" not in worker.info
    assert "memory_total_bytes" not in worker.info

    remote._merge_worker_resource_usage(  # noqa: SLF001
        worker,
        {
            "resources": {
                "sample_generation": "runtime-old",
                "sample_sequence": 99,
                "sampled_at": 400.0,
                "cpu_percent": 5.0,
            }
        },
    )
    assert worker.info["sample_generation"] == "runtime-a"
    assert worker.info["sample_sequence"] == 3
    assert worker.info["sampled_at"] == 150.0
    assert "cpu_percent" not in worker.info


def test_worker_retry_delay_is_capped():
    assert [remote._worker_retry_delay(i) for i in range(7)] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]  # noqa: SLF001


def test_reexec_updated_worker_runtime_prefers_installed_bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    from local_shell_mcp import remote_worker_cli, remote_worker_service

    state_dir = tmp_path / "state"
    runtime = state_dir / "runtime"
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_STATE_DIR", str(state_dir))
    monkeypatch.setenv("PYTHONPATH", remote.os.pathsep.join(("/old/runtime", "/other")))
    monkeypatch.setattr(
        remote_worker_cli,
        "_worker_run_exec_argv",
        lambda: [sys.executable, "-m", "local_shell_mcp.remote_worker", "run"],
    )
    monkeypatch.setattr(remote_worker_service, "_current_worker_is_managed", lambda: False)
    calls = []
    monkeypatch.setattr(remote.os, "execv", lambda executable, argv: calls.append((executable, argv)))

    remote._reexec_updated_worker_runtime()  # noqa: SLF001

    pythonpath = remote.os.environ["PYTHONPATH"].split(remote.os.pathsep)
    assert pythonpath == [str(runtime), "/old/runtime", "/other"]
    assert calls == [
        (
            sys.executable,
            [sys.executable, "-m", "local_shell_mcp.remote_worker", "run"],
        )
    ]


def test_reexec_updated_managed_windows_worker_requests_supervisor_restart(monkeypatch):
    from local_shell_mcp.remote_worker_bootstrap import WorkerRestartRequested

    monkeypatch.setattr(remote.sys, "platform", "win32")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_MANAGED", "1")
    monkeypatch.setattr(remote.os, "execv", lambda *args: pytest.fail("Windows must not reexec"))
    with pytest.raises(WorkerRestartRequested):
        remote._reexec_updated_worker_runtime()


@pytest.mark.asyncio
async def test_upgrade_worker_runtime_validates_manifest_version(monkeypatch):
    from local_shell_mcp import remote_worker_installer, remote_worker_service, remote_worker_state

    monkeypatch.setattr(
        remote_worker_installer,
        "install_or_update_runtime",
        lambda server: {"version": "3.1.0"},
    )
    monkeypatch.setattr(
        remote,
        "_reexec_updated_worker_runtime",
        lambda: pytest.fail("re-executed mismatched runtime"),
    )
    monkeypatch.setattr(
        remote_worker_service,
        "refresh_installed_service_definition",
        lambda: pytest.fail("refreshed service for mismatched runtime"),
    )
    with pytest.raises(RuntimeError, match="manifest provides 3.1.0"):
        await remote._upgrade_worker_runtime("https://example.test", "3.2.0")  # noqa: SLF001

    calls = []
    monkeypatch.setattr(
        remote_worker_installer,
        "install_or_update_runtime",
        lambda server: {"version": "3.2.0"},
    )
    monkeypatch.setattr(
        remote_worker_service,
        "refresh_installed_service_definition",
        lambda **kwargs: calls.append(("refresh", kwargs)),
    )
    monkeypatch.setattr(remote_worker_state, "install_launcher", lambda: calls.append("launcher"))
    monkeypatch.setattr(remote, "_reexec_updated_worker_runtime", lambda: calls.append("reexec"))
    await remote._upgrade_worker_runtime("https://example.test", "3.2.0")  # noqa: SLF001
    assert calls == ["launcher", "reexec"]


@pytest.mark.asyncio
async def test_worker_post_json_forever_retries_until_success(monkeypatch, capsys):
    calls = []
    sleeps = []

    def fake_post(url, payload, headers=None, timeout=None):
        calls.append((url, payload, headers, timeout))
        if len(calls) < 3:
            raise RuntimeError(f"temporary failure {len(calls)}")
        return {"ok": True, "data": {"heartbeat": True}}

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(remote, "_worker_post_json", fake_post)
    monkeypatch.setattr(remote.asyncio, "sleep", fake_sleep)

    result = await remote._worker_post_json_forever(  # noqa: SLF001
        "https://example.test/remote/poll",
        {},
        {"Authorization": "Bearer token"},
        12,
        "poll",
    )

    assert result == {"ok": True, "data": {"heartbeat": True}}
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]
    assert "Status: poll failed: temporary failure 1. Retrying in 1s..." in capsys.readouterr().err


@pytest.mark.asyncio
async def test_worker_result_uses_pooled_http_even_when_curl_is_installed(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "")
    calls = []
    monkeypatch.setattr(remote, "_worker_url_has_env_proxy", lambda url: False)
    monkeypatch.setattr(remote, "_windows_result_requires_curl", lambda url: False)
    monkeypatch.setattr(remote.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(remote, "_worker_post_json_with_curl", lambda *args: pytest.fail("spawned curl"))
    monkeypatch.setattr(remote, "_worker_post_json_with_stdlib", lambda *args: calls.append(args) or {"ok": True})

    result = await remote._worker_post_json_forever(
        "https://example.test/remote/result", {"job_id": "one"}, None, 30,
    )
    assert result == {"ok": True}
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="Windows result uploads deliberately use killable curl")
@pytest.mark.asyncio
async def test_cancellable_pooled_http_closes_socket_instead_of_spawning_curl(monkeypatch):
    import http.server
    import socketserver

    started = threading.Event()
    release = threading.Event()

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            started.set()
            release.wait(10)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(remote, "_worker_url_has_env_proxy", lambda url: False)
    monkeypatch.setattr(remote.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(remote, "_worker_post_json_with_curl", lambda *args: pytest.fail("spawned curl"))
    monkeypatch.setattr(remote, "_WORKER_HTTP_POOL", {})

    submission = asyncio.create_task(
        remote._worker_post_json_cancellable(
            f"http://127.0.0.1:{server.server_address[1]}/remote/result", {"job_id": "one"}, None, 30,
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        submission.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(submission, timeout=2)
        assert not remote._WORKER_HTTP_POOL
    finally:
        release.set()
        _close_worker_http_pool()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_cancelled_pooled_http_never_reconnects_before_send(monkeypatch):
    import http.server

    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server, thread = _serve_worker_posts(Handler)
    host, port = server.server_address
    cancellation = remote._WorkerRequestCancellation()  # noqa: SLF001

    class Connection(http.client.HTTPConnection):
        def __init__(self):
            super().__init__(host, port, timeout=1)
            self.connect_calls = 0

        def connect(self):
            self.connect_calls += 1
            super().connect()

    connection = Connection()

    def open_connection(*args):
        if connection.connect_calls:
            return connection, True
        connection.connect()
        return connection, False

    original_attach = cancellation.attach_connection

    def attach_then_cancel(conn):
        original_attach(conn)
        # The request is cancelled after registration but before send().
        cancellation.cancel()

    monkeypatch.setattr(cancellation, "attach_connection", attach_then_cancel)
    monkeypatch.setattr(remote._worker_request_context, "cancellation", cancellation, raising=False)
    monkeypatch.setattr(remote, "_worker_http_open", open_connection)
    monkeypatch.setattr(remote, "_WORKER_HTTP_POOL", {})
    try:
        with pytest.raises(RuntimeError, match="cancelled"):
            remote._worker_http_roundtrip(  # noqa: SLF001
                f"http://{host}:{port}/remote/result", ("http", host, port),
                "/remote/result", b"{}", {}, 1, 1,
            )
        assert connection.connect_calls == 1
        assert requests == []
        assert not remote._WORKER_HTTP_POOL  # noqa: SLF001
    finally:
        connection.close()
        _close_worker_http_pool()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_cancelled_stale_connection_does_not_open_a_retry(monkeypatch):
    import socket

    cancellation = remote._WorkerRequestCancellation()  # noqa: SLF001
    connection = http.client.HTTPConnection("127.0.0.1", 80)
    connection.sock, peer = socket.socketpair()
    opens = 0

    def open_connection(*args):
        nonlocal opens
        opens += 1
        if opens > 1:
            pytest.fail("a cancelled request opened a fresh retry connection")
        return connection, True

    def fail_after_cancelling(*args, **kwargs):
        cancellation.cancel()
        raise OSError("stale peer")

    monkeypatch.setattr(connection, "request", fail_after_cancelling)
    monkeypatch.setattr(remote._worker_request_context, "cancellation", cancellation, raising=False)
    monkeypatch.setattr(remote, "_worker_http_open", open_connection)
    with pytest.raises(RuntimeError, match="cancelled"):
        remote._worker_http_roundtrip(  # noqa: SLF001
            "http://127.0.0.1/remote/result", ("http", "127.0.0.1", 80),
            "/remote/result", b"{}", {}, 1, 1,
        )
    assert opens == 1
    peer.close()


def test_cancelled_completed_connection_is_not_returned_to_pool(monkeypatch):
    import socket

    cancellation = remote._WorkerRequestCancellation()  # noqa: SLF001
    connection = http.client.HTTPConnection("127.0.0.1", 80)
    connection.sock, peer = socket.socketpair()
    cancellation.attach_connection(connection)

    def cancel_during_detach(conn):
        cancellation.cancel()
        assert conn.sock is None

    cancellation.detach_connection = cancel_during_detach
    monkeypatch.setattr(remote._worker_request_context, "cancellation", cancellation, raising=False)
    try:
        monkeypatch.setattr(remote, "_worker_http_open", lambda *args: (connection, True))
        response = SimpleNamespace(
            status=200, will_close=False,
            read=lambda: b"{}", getheader=lambda name: None,
        )
        connection.request = lambda *args, **kwargs: None
        connection.getresponse = lambda: response
        with pytest.raises(RuntimeError, match="cancelled"):
            remote._worker_http_roundtrip(  # noqa: SLF001
                "http://127.0.0.1/remote/result", ("http", "127.0.0.1", 80),
                "/remote/result", b"{}", {}, 1, 1,
            )
        assert not remote._WORKER_HTTP_POOL  # noqa: SLF001
        assert connection.sock is None
    finally:
        peer.close()
        connection.close()


@pytest.mark.asyncio
async def test_windows_cancellation_keeps_killable_curl_fallback(monkeypatch):
    monkeypatch.setattr(remote, "_windows_result_requires_curl", lambda url: url.endswith("/remote/result"))
    monkeypatch.setattr(remote, "_worker_url_has_env_proxy", lambda url: False)
    monkeypatch.setattr(remote.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(remote, "_worker_post_json_with_stdlib", lambda *args: pytest.fail("pooled recv can hang on Windows"))
    monkeypatch.setattr(remote, "_worker_post_json_with_curl", lambda *args: {"ok": True})
    assert not remote._worker_requires_curl("https://example.test/remote/poll")
    assert await remote._worker_post_json_cancellable(
        "https://example.test/remote/result", {"job_id": "one"}, None, 30,
    ) == {"ok": True}


def test_worker_post_json_rejects_non_http_server_url():
    with pytest.raises(ValueError, match=r"absolute HTTP\(S\)"):
        remote._worker_post_json("file:///tmp/worker", {"invite": "abc"})  # noqa: SLF001


@pytest.mark.asyncio
async def test_worker_post_json_forever_stops_on_permanent_http_error(monkeypatch):
    calls = []
    sleeps = []

    def fake_post(url, payload, headers=None, timeout=None):
        calls.append((url, payload, headers, timeout))
        raise remote.WorkerHttpError(url, 400, "invalid invite code")

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(remote, "_worker_post_json", fake_post)
    monkeypatch.setattr(remote.asyncio, "sleep", fake_sleep)

    with pytest.raises(remote.WorkerHttpError, match="invalid invite code"):
        await remote._worker_post_json_forever(  # noqa: SLF001
            "https://example.test/remote/register",
            {"invite": "expired"},
            None,
            30,
            "register",
        )

    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_remote_heartbeat_refreshes_worker_last_seen(monkeypatch):
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(
        name="worker-a", token="token-a", last_seen=1, status="offline"
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 123.0)

    result = await manager.heartbeat(worker.token)

    assert result == {"accepted": True, "name": "worker-a", "reset_generation": 0}
    assert worker.last_seen == 123.0
    assert worker.status == "online"


@pytest.mark.asyncio
async def test_remote_heartbeat_rejects_job_missing_from_pending_state(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(name="worker-a", token="token-a", last_seen=1)
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    manager.cancelled_jobs.clear()

    result = await manager.heartbeat(worker.token, {"job_id": "job-reset-long-ago"})

    assert result == {
        "accepted": False,
        "name": "worker-a",
        "reset_generation": 0,
        "cancelled": True,
    }


@pytest.mark.asyncio
async def test_remote_reset_clears_both_queues_and_cancels_claimed_job(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        last_seen=100,
        reset_generation=7,
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    active = asyncio.create_task(
        manager.call("worker-a", "run_shell_tool", {"command": "sleep 30"}, timeout_s=10)
    )
    await asyncio.sleep(0)
    claimed = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
            "lane": remote.REMOTE_WORKER_INTERACTIVE_LANE,
        },
    )
    active_job_id = claimed["job"]["id"]
    assert claimed["job"]["reset_generation"] == 7

    queued = asyncio.create_task(
        manager.call("worker-a", "list_files", {"path": "."}, timeout_s=10)
    )
    transfer = asyncio.create_task(
        manager.call("worker-a", "transfer_pack_dir", {"path": "."}, timeout_s=10)
    )
    await asyncio.sleep(0)
    assert worker.queue.qsize() == 1
    assert worker.transfer_queue.qsize() == 1

    result = manager.reset("worker-a")

    assert result == {
        "machine": "worker-a",
        "reset": True,
        "reset_generation": 8,
        "cancelled_jobs": 3,
        "active_jobs": 1,
        "preserved_jobs": 0,
        "cleared_interactive_queue": 1,
        "cleared_transfer_queue": 1,
    }
    assert manager.workers["worker-a"] is worker
    assert manager.tokens["token-a"] == "worker-a"
    assert worker.queue.empty()
    assert worker.transfer_queue.empty()
    assert worker.reset_generation == 8

    heartbeat = await manager.heartbeat(worker.token, {"job_id": active_job_id})
    assert heartbeat == {
        "accepted": False,
        "name": "worker-a",
        "reset_generation": 8,
        "cancelled": True,
    }

    for task in (active, queued, transfer):
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_remote_reset_preserves_started_non_cancellable_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        last_seen=100,
        reset_generation=4,
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    mutation = asyncio.create_task(
        manager.call("worker-a", "write_file", {"path": "x", "content": "y"}, timeout_s=10)
    )
    await asyncio.sleep(0)
    claimed = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
        },
    )
    job_id = claimed["job"]["id"]
    start = await manager.heartbeat(
        worker.token,
        {"job_id": job_id, "starting": True, "reset_generation": 4},
    )
    assert start == {"accepted": True, "name": "worker-a", "reset_generation": 4}
    assert job_id in manager.started_jobs

    result = manager.reset("worker-a")

    assert result == {
        "machine": "worker-a",
        "reset": True,
        "reset_generation": 5,
        "cancelled_jobs": 0,
        "active_jobs": 1,
        "preserved_jobs": 1,
        "cleared_interactive_queue": 0,
        "cleared_transfer_queue": 0,
    }
    assert job_id in manager.pending
    assert job_id in manager.claimed_jobs
    assert job_id in manager.started_jobs

    retried_start = await manager.heartbeat(
        worker.token,
        {"job_id": job_id, "starting": True, "reset_generation": 4},
    )
    assert retried_start == {
        "accepted": True,
        "name": "worker-a",
        "reset_generation": 5,
        "preserved": True,
    }

    accepted = await manager.submit_result(
        worker.token,
        {"job_id": job_id, "ok": True, "data": {"written": True}},
    )
    assert accepted == {"accepted": True}
    assert await mutation == {"ok": True, "message": "", "data": {"written": True}}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["write_file", "run_shell_persist_tool", "run_python_persist_tool"])
async def test_remote_reset_cancels_claimed_mutation_that_has_not_started(tmp_path, monkeypatch, tool):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        last_seen=100,
        reset_generation=9,
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    mutation = asyncio.create_task(
        manager.call("worker-a", tool, {"path": "x", "content": "y"}, timeout_s=10)
    )
    await asyncio.sleep(0)
    claimed = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
        },
    )
    job_id = claimed["job"]["id"]
    assert job_id in manager.claimed_jobs
    assert job_id not in manager.started_jobs

    result = manager.reset("worker-a")

    assert result["cancelled_jobs"] == 1
    assert result["preserved_jobs"] == 0
    start = await manager.heartbeat(
        worker.token,
        {"job_id": job_id, "starting": True, "reset_generation": 9},
    )
    assert start == {
        "accepted": False,
        "name": "worker-a",
        "reset_generation": 10,
        "cancelled": True,
    }
    with pytest.raises(asyncio.CancelledError):
        await mutation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "lane"),
    [
        ("write_file", remote.REMOTE_WORKER_INTERACTIVE_LANE),
        ("transfer_write_chunk", remote.REMOTE_WORKER_TRANSFER_LANE),
        ("job_start", remote.REMOTE_WORKER_INTERACTIVE_LANE),
    ],
)
async def test_remote_reset_preserves_claimed_protected_job_on_legacy_worker(
    tmp_path, monkeypatch, tool, lane
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        last_seen=100,
        reset_generation=7,
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    operation = asyncio.create_task(manager.call("worker-a", tool, {}, timeout_s=10))
    await asyncio.sleep(0)
    claimed = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
            "lane": lane,
        },
    )
    job_id = claimed["job"]["id"]
    assert job_id in manager.claimed_jobs
    assert job_id not in manager.started_jobs

    worker.info["poll_protocol_version"] = remote.REMOTE_WORKER_RESET_PROTOCOL_VERSION - 1
    result = manager.reset("worker-a")

    assert result["cancelled_jobs"] == 0
    assert result["preserved_jobs"] == 1
    assert job_id in manager.pending
    assert job_id in manager.claimed_jobs

    accepted = await manager.submit_result(
        worker.token,
        {"job_id": job_id, "ok": True, "data": {"finished": True}},
    )
    assert accepted == {"accepted": True}
    assert await operation == {"ok": True, "message": "", "data": {"finished": True}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool", ["shell_start", "job_start", "job_retry", "run_shell_persist_tool", "run_python_persist_tool"]
)
async def test_remote_reset_preserves_started_persistent_process_mutations(
    tmp_path, monkeypatch, tool
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        last_seen=100,
        reset_generation=2,
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    operation = asyncio.create_task(manager.call("worker-a", tool, {}, timeout_s=10))
    await asyncio.sleep(0)
    claimed = await manager.poll(
        worker.token,
        {
            "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
            "worker_version": remote.__version__,
        },
    )
    job_id = claimed["job"]["id"]
    start = await manager.heartbeat(
        worker.token,
        {"job_id": job_id, "starting": True, "reset_generation": 2},
    )
    assert start["accepted"] is True

    result = manager.reset("worker-a")

    assert result["cancelled_jobs"] == 0
    assert result["preserved_jobs"] == 1
    assert job_id in manager.started_jobs

    await manager.submit_result(
        worker.token,
        {"job_id": job_id, "ok": True, "data": {"finished": True}},
    )
    assert await operation == {"ok": True, "message": "", "data": {"finished": True}}


@pytest.mark.asyncio
async def test_remote_reset_persistence_failure_keeps_queue_and_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(
        name="worker-a",
        token="token-a",
        last_seen=100,
        reset_generation=6,
        info={"poll_protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION},
    )
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    queued = asyncio.create_task(
        manager.call("worker-a", "list_files", {"path": "."}, timeout_s=10)
    )
    await asyncio.sleep(0)
    job_id = next(iter(manager.pending))
    assert worker.queue.qsize() == 1
    assert not manager.pending[job_id].done()

    def fail_save():
        raise OSError("disk full")

    monkeypatch.setattr(manager, "_save_registry_unlocked", fail_save)

    with pytest.raises(OSError, match="disk full"):
        manager.reset("worker-a")

    assert worker.reset_generation == 6
    assert worker.queue.qsize() == 1
    assert job_id in manager.pending
    assert job_id in manager.pending_machines
    assert not manager.pending[job_id].done()

    manager._cancel_job(job_id)
    with pytest.raises(asyncio.CancelledError):
        await queued


@pytest.mark.asyncio
async def test_worker_job_is_rejected_before_execution_when_reset_generation_changed(monkeypatch):
    executed = False

    async def fake_execute(_tool, _args):
        nonlocal executed
        executed = True
        return None

    def fake_post(url, payload, headers=None, timeout=None):
        assert url.endswith("/heartbeat")
        assert payload == {
            "job_id": "job-reset",
            "starting": True,
            "reset_generation": 1,
            "resources": payload["resources"],
        }
        assert headers == {"Authorization": "Bearer token"}
        assert timeout == 30
        return {
            "ok": True,
            "data": {"accepted": False, "cancelled": True, "reset_generation": 2},
        }

    monkeypatch.setattr(remote, "execute_worker_tool", fake_execute)
    monkeypatch.setattr(remote, "_worker_post_json", fake_post)

    with pytest.raises(remote.RemoteJobCancelled, match="cancelled by the controller"):
        await remote._execute_worker_job_with_heartbeat(  # noqa: SLF001
            {
                "id": "job-reset",
                "tool": "slow_tool",
                "args": {},
                "reset_generation": 1,
            },
            "https://example.test",
            {"Authorization": "Bearer token"},
            0.001,
        )

    assert executed is False


@pytest.mark.asyncio
async def test_worker_job_is_cancelled_when_reset_happens_after_start(monkeypatch):
    cancelled = asyncio.Event()
    heartbeat_count = 0

    async def fake_execute(_tool, _args):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def fake_post(url, payload, headers=None, timeout=None):
        nonlocal heartbeat_count
        assert url.endswith("/heartbeat")
        assert headers == {"Authorization": "Bearer token"}
        assert timeout == 30
        if payload.get("starting"):
            assert payload == {
                "job_id": "job-reset",
                "starting": True,
                "reset_generation": 1,
                "resources": payload["resources"],
            }
            return {"ok": True, "data": {"accepted": True, "reset_generation": 1}}
        assert payload == {"job_id": "job-reset", "resources": payload["resources"]}
        heartbeat_count += 1
        return {"ok": True, "data": {"accepted": True, "reset_generation": 2}}

    monkeypatch.setattr(remote, "execute_worker_tool", fake_execute)
    monkeypatch.setattr(remote, "_worker_post_json", fake_post)

    with pytest.raises(remote.RemoteJobCancelled, match="cancelled by the controller"):
        await remote._execute_worker_job_with_heartbeat(  # noqa: SLF001
            {
                "id": "job-reset",
                "tool": "slow_tool",
                "args": {},
                "reset_generation": 1,
            },
            "https://example.test",
            {"Authorization": "Bearer token"},
            0.001,
        )

    assert heartbeat_count >= 1
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_worker_retried_preserved_start_executes_after_generation_change(monkeypatch):
    executed = False

    async def fake_execute(tool, args):
        nonlocal executed
        assert tool == "write_file"
        assert args == {"path": "x", "content": "y"}
        executed = True
        return {"written": True}

    def fake_post(url, payload, headers=None, timeout=None):
        assert url.endswith("/heartbeat")
        assert payload == {
            "job_id": "job-write",
            "starting": True,
            "reset_generation": 5,
            "resources": payload["resources"],
        }
        assert headers == {"Authorization": "Bearer token"}
        assert timeout == 30
        return {
            "ok": True,
            "data": {"accepted": True, "reset_generation": 6, "preserved": True},
        }

    monkeypatch.setattr(remote, "execute_worker_tool", fake_execute)
    monkeypatch.setattr(remote, "_worker_post_json", fake_post)

    result = await remote._execute_worker_job_with_heartbeat(  # noqa: SLF001
        {
            "id": "job-write",
            "tool": "write_file",
            "args": {"path": "x", "content": "y"},
            "reset_generation": 5,
        },
        "https://example.test",
        {"Authorization": "Bearer token"},
        0.001,
    )

    assert executed is True
    assert result == {"written": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool", ["write_file", "shell_start", "job_start", "job_retry", "run_shell_persist_tool", "run_python_persist_tool"]
)
async def test_started_reset_preserved_worker_job_ignores_generation_change(monkeypatch, tool):
    heartbeat_seen = asyncio.Event()

    async def fake_execute(actual_tool, args):
        assert actual_tool == tool
        assert args == {"value": 1}
        await asyncio.wait_for(heartbeat_seen.wait(), timeout=15)
        return {"finished": True}

    def fake_post(url, payload, headers=None, timeout=None):
        assert url.endswith("/heartbeat")
        assert headers == {"Authorization": "Bearer token"}
        assert timeout == 30
        if payload.get("starting"):
            assert payload == {
                "job_id": "job-preserved",
                "starting": True,
                "reset_generation": 5,
                "resources": payload["resources"],
            }
            return {"ok": True, "data": {"accepted": True, "reset_generation": 5}}
        assert payload == {"job_id": "job-preserved", "resources": payload["resources"]}
        heartbeat_seen.set()
        return {"ok": True, "data": {"accepted": True, "reset_generation": 6}}

    monkeypatch.setattr(remote, "execute_worker_tool", fake_execute)
    monkeypatch.setattr(remote, "_worker_post_json", fake_post)

    result = await remote._execute_worker_job_with_heartbeat(  # noqa: SLF001
        {
            "id": "job-preserved",
            "tool": tool,
            "args": {"value": 1},
            "reset_generation": 5,
        },
        "https://example.test",
        {"Authorization": "Bearer token"},
        0.001,
    )

    assert result == {"finished": True}


@pytest.mark.asyncio
async def test_worker_job_sends_heartbeats_while_running(monkeypatch):
    posted_urls = []
    heartbeat_seen = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def fake_execute(tool, args):
        assert tool == "slow_tool"
        assert args == {"value": 1}
        await asyncio.wait_for(heartbeat_seen.wait(), timeout=15)
        return {"done": True}

    def fake_post(url, payload, headers=None, timeout=None):
        posted_urls.append(url)
        assert headers == {"Authorization": "Bearer token"}
        assert timeout == 30
        if payload.get("starting"):
            assert payload == {"job_id": "job-1", "starting": True, "resources": payload["resources"]}
            return {"ok": True, "data": {"accepted": True}}
        assert payload == {"job_id": "job-1", "resources": payload["resources"]}
        loop.call_soon_threadsafe(heartbeat_seen.set)
        return {"ok": True, "data": {"accepted": True}}

    monkeypatch.setattr(remote, "execute_worker_tool", fake_execute)
    monkeypatch.setattr(remote, "_worker_post_json", fake_post)

    result = await remote._execute_worker_job_with_heartbeat(  # noqa: SLF001
        {"id": "job-1", "tool": "slow_tool", "args": {"value": 1}},
        "https://example.test",
        {"Authorization": "Bearer token"},
        0.01,
    )

    assert result == {"done": True}
    assert posted_urls
    assert set(posted_urls) == {"https://example.test/remote/heartbeat"}


@pytest.mark.asyncio
async def test_worker_result_submission_sends_heartbeats_while_retrying(monkeypatch):
    result_attempts = 0
    heartbeat_calls = []
    heartbeat_observed = threading.Event()
    result = {"job_id": "job-1", "ok": True, "data": {"done": True}}
    headers = {"Authorization": "Bearer token"}

    def fake_post(url, payload, request_headers=None, timeout=None):
        nonlocal result_attempts
        assert request_headers == headers
        if url.endswith("/result"):
            assert timeout == remote._worker_result_request_timeout_s(result)  # noqa: SLF001
            assert payload == result
            result_attempts += 1
            if result_attempts < 3:
                raise RuntimeError(f"temporary result failure {result_attempts}")
            assert heartbeat_observed.wait(15), "heartbeat never ran while upload was pending"
            return {"ok": True, "data": {"accepted": True}}
        assert url.endswith("/heartbeat")
        assert timeout == 30
        assert payload == {"job_id": "job-1", "resources": payload["resources"]}
        heartbeat_calls.append(url)
        heartbeat_observed.set()
        return {"ok": True, "data": {"accepted": True}}

    monkeypatch.setattr(remote, "_worker_post_json", fake_post)
    monkeypatch.setattr(remote, "_WORKER_RETRY_INITIAL_DELAY_S", 0.02)
    monkeypatch.setattr(remote, "_WORKER_RETRY_MAX_DELAY_S", 0.02)

    response = await remote._submit_worker_result_with_heartbeat(  # noqa: SLF001
        result,
        "https://example.test",
        headers,
        0.005,
    )

    assert response == {"ok": True, "data": {"accepted": True}}
    assert result_attempts == 3
    assert heartbeat_calls
    heartbeat_count = len(heartbeat_calls)
    await asyncio.sleep(0.02)
    assert len(heartbeat_calls) == heartbeat_count


def test_worker_result_request_timeout_scales_with_payload_size():
    small = {"job_id": "job-1", "ok": True, "data": {"stdout": "ok"}}
    large = {"job_id": "job-1", "ok": True, "data": {"stdout": "x" * (3 * 1024 * 1024)}}

    assert remote._worker_result_request_timeout_s(small) == 30  # noqa: SLF001
    assert remote._worker_result_request_timeout_s(large) > 120  # noqa: SLF001


@pytest.mark.asyncio
async def test_worker_result_submission_stops_when_controller_cancels(monkeypatch):
    result_attempts = 0
    first_attempt = threading.Event()
    heartbeat_calls = []
    result = {"job_id": "job-1", "ok": True, "data": {"stdout": "x"}}
    headers = {"Authorization": "Bearer token"}

    def fake_post(url, payload, request_headers=None, timeout=None):
        nonlocal result_attempts
        assert request_headers == headers
        if url.endswith("/result"):
            result_attempts += 1
            first_attempt.set()
            raise RuntimeError("slow result upload")
        assert url.endswith("/heartbeat")
        assert first_attempt.wait(15), "result submission did not start"
        assert timeout == 30
        assert payload == {"job_id": "job-1", "resources": payload["resources"]}
        heartbeat_calls.append(payload)
        return {"ok": True, "data": {"accepted": True, "cancelled": True}}

    monkeypatch.setattr(remote, "_worker_post_json", fake_post)
    monkeypatch.setattr(remote, "_WORKER_RETRY_INITIAL_DELAY_S", 0.05)
    monkeypatch.setattr(remote, "_WORKER_RETRY_MAX_DELAY_S", 0.05)

    response = await remote._submit_worker_result_with_heartbeat(  # noqa: SLF001
        result,
        "https://example.test",
        headers,
        0.005,
    )

    assert response == {"ok": True, "data": {"accepted": False, "cancelled": True}}
    assert result_attempts >= 1
    assert heartbeat_calls == [{"job_id": "job-1", "resources": heartbeat_calls[0]["resources"]}]
    attempts_after_cancel = result_attempts
    await asyncio.sleep(0.06)
    assert result_attempts == attempts_after_cancel


@pytest.mark.asyncio
async def test_worker_result_submission_stops_when_reset_generation_changes(monkeypatch):
    result_attempts = 0
    first_attempt = threading.Event()
    result = {
        "job_id": "job-reset",
        "ok": True,
        "data": {"stdout": "x"},
        "reset_generation": 3,
    }
    headers = {"Authorization": "Bearer token"}

    def fake_post(url, payload, request_headers=None, timeout=None):
        nonlocal result_attempts
        assert request_headers == headers
        if url.endswith("/result"):
            result_attempts += 1
            first_attempt.set()
            raise RuntimeError("slow result upload")
        assert url.endswith("/heartbeat")
        assert first_attempt.wait(15), "result submission did not start"
        assert timeout == 30
        assert payload == {"job_id": "job-reset", "resources": payload["resources"]}
        return {"ok": True, "data": {"accepted": True, "reset_generation": 4}}

    monkeypatch.setattr(remote, "_worker_post_json", fake_post)
    monkeypatch.setattr(remote, "_WORKER_RETRY_INITIAL_DELAY_S", 0.05)
    monkeypatch.setattr(remote, "_WORKER_RETRY_MAX_DELAY_S", 0.05)

    response = await remote._submit_worker_result_with_heartbeat(  # noqa: SLF001
        result,
        "https://example.test",
        headers,
        0.005,
    )

    assert response == {"ok": True, "data": {"accepted": False, "cancelled": True}}
    attempts_after_reset = result_attempts
    await asyncio.sleep(0.06)
    assert result_attempts == attempts_after_reset


@pytest.mark.asyncio
async def test_worker_result_submission_preserves_started_mutation_across_reset(monkeypatch):
    result_attempts = 0
    heartbeat_calls = 0
    heartbeat_observed = threading.Event()
    result = {
        "job_id": "job-write",
        "ok": True,
        "data": {"written": True},
        "reset_generation": 3,
    }
    headers = {"Authorization": "Bearer token"}

    def fake_post(url, payload, request_headers=None, timeout=None):
        nonlocal result_attempts, heartbeat_calls
        assert request_headers == headers
        if url.endswith("/result"):
            result_attempts += 1
            if result_attempts < 3:
                raise RuntimeError("slow result upload")
            # Keep the upload in flight long enough for the heartbeat scheduler
            # even on heavily loaded macOS runners.
            assert heartbeat_observed.wait(15), "heartbeat never observed reset"
            return {"ok": True, "data": {"accepted": True}}
        assert url.endswith("/heartbeat")
        assert timeout == 30
        assert payload == {"job_id": "job-write", "resources": payload["resources"]}
        heartbeat_calls += 1
        heartbeat_observed.set()
        return {"ok": True, "data": {"accepted": True, "reset_generation": 4}}

    monkeypatch.setattr(remote, "_worker_post_json", fake_post)
    monkeypatch.setattr(remote, "_WORKER_RETRY_INITIAL_DELAY_S", 0.02)
    monkeypatch.setattr(remote, "_WORKER_RETRY_MAX_DELAY_S", 0.02)

    response = await remote._submit_worker_result_with_heartbeat(  # noqa: SLF001
        result,
        "https://example.test",
        headers,
        0.005,
        preserve_across_reset=True,
    )

    assert response == {"ok": True, "data": {"accepted": True}}
    assert result_attempts == 3
    assert heartbeat_calls >= 1


@pytest.mark.asyncio
async def test_remote_result_must_come_from_assigned_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker_a = remote.RemoteWorker(name="worker-a", token="token-a")
    worker_b = remote.RemoteWorker(name="worker-b", token="token-b")
    manager.workers = {worker_a.name: worker_a, worker_b.name: worker_b}
    manager.tokens = {worker_a.token: worker_a.name, worker_b.token: worker_b.name}
    future = asyncio.get_running_loop().create_future()
    manager.pending["job-owned"] = future
    manager.pending_machines["job-owned"] = worker_a.name

    with pytest.raises(PermissionError, match="belongs to machine"):
        await manager.submit_result(
            worker_b.token,
            {"job_id": "job-owned", "ok": True, "data": {"forged": True}},
        )

    assert not future.done()
    assert manager.pending["job-owned"] is future
    assert manager.pending_machines["job-owned"] == worker_a.name

    accepted = await manager.submit_result(
        worker_a.token,
        {"job_id": "job-owned", "ok": True, "data": {"valid": True}},
    )
    assert accepted == {"accepted": True}
    assert future.result()["data"] == {"valid": True}


def test_remote_cancelled_job_tombstones_are_pruned_and_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_CANCELLED_JOB_TTL_S", "10")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_MAX_PENDING_JOBS", "1")
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    manager.cancelled_jobs = {f"old-{index}": 0.0 for index in range(80)}
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    manager._cancel_job("new-job")

    assert "new-job" in manager.cancelled_jobs
    assert all(not job_id.startswith("old-") for job_id in manager.cancelled_jobs)
    assert len(manager.cancelled_jobs) <= 64


@pytest.mark.asyncio
async def test_preserved_claimed_mutation_expires_after_ttl_and_releases_slot(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_MAX_PENDING_JOBS", "1")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_CANCELLED_JOB_TTL_S", "1")
    get_settings.cache_clear()
    settings = get_settings()
    monkeypatch.setattr(settings, "remote_cancelled_job_ttl_s", 0.05)
    monkeypatch.setattr(remote, "REMOTE_RESULT_GRACE_S", 0.05)

    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(name="worker-a", token="token-a", last_seen=100.0)
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    call_task = asyncio.create_task(
        manager.call("worker-a", "write_file", {"path": "a.txt", "content": "x"}, rpc_timeout_s=0.1)
    )
    polled = await manager.poll("token-a", {"timeout_s": 1})
    job = polled["job"]
    assert job is not None
    job_id = job["id"]

    with pytest.raises(TimeoutError):
        await call_task

    assert job_id in manager.pending
    assert job_id in manager.pending_machines
    with pytest.raises(RuntimeError, match="queue is full"):
        await manager.call("worker-a", "list_files", {"path": "."}, rpc_timeout_s=0.2)

    await asyncio.sleep(0.1)

    assert job_id not in manager.pending
    assert job_id not in manager.pending_machines
    assert job_id not in manager.claimed_jobs
    assert job_id not in manager.pending_tools

    next_call = asyncio.create_task(
        manager.call("worker-a", "list_files", {"path": "."}, rpc_timeout_s=1.0)
    )
    next_polled = await manager.poll("token-a", {"timeout_s": 1})
    next_job = next_polled["job"]
    assert next_job is not None
    await manager.submit_result(
        "token-a",
        {"job_id": next_job["id"], "ok": True, "data": {"entries": []}},
    )
    assert (await next_call)["ok"] is True


@pytest.mark.asyncio
async def test_preserved_claimed_mutation_normal_result_cancels_ttl_timer(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_CANCELLED_JOB_TTL_S", "10")
    get_settings.cache_clear()
    monkeypatch.setattr(remote, "REMOTE_RESULT_GRACE_S", 10.0)

    loop = asyncio.get_running_loop()
    handles: list[asyncio.TimerHandle] = []
    real_call_later = loop.call_later

    def spy_call_later(delay, callback, *args, **kwargs):
        handle = real_call_later(delay, callback, *args, **kwargs)
        if delay == 10.0:
            handles.append(handle)
        return handle

    monkeypatch.setattr(loop, "call_later", spy_call_later)

    manager = remote.RemoteManager()
    manager._registry_loaded = True
    worker = remote.RemoteWorker(name="worker-a", token="token-a", last_seen=100.0)
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    monkeypatch.setattr(remote, "_utc", lambda: 100.0)

    call_task = asyncio.create_task(
        manager.call("worker-a", "write_file", {"path": "b.txt", "content": "y"}, rpc_timeout_s=0.1)
    )
    polled = await manager.poll("token-a", {"timeout_s": 1})
    job = polled["job"]
    assert job is not None
    job_id = job["id"]

    with pytest.raises(TimeoutError):
        await call_task

    assert len(handles) == 1
    assert not handles[0].cancelled()

    await manager.submit_result(
        "token-a",
        {"job_id": job_id, "ok": True, "data": {"written": True}},
    )
    await asyncio.sleep(0)

    assert handles[0].cancelled()
    assert job_id not in manager.pending
    assert job_id not in manager.pending_machines


def _lane_poll_payload(lane: str, poll_timeout_s: float = 1.0) -> dict:
    return {
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "worker_version": remote.__version__,
        "lane": lane,
        "poll_timeout_s": poll_timeout_s,
    }


async def _never_disconnected() -> bool:
    return False


async def _lane_poll_manager(tmp_path, monkeypatch) -> tuple[remote.RemoteManager, remote.RemoteWorker]:
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name="worker-a", token="token-a")
    manager.workers[worker.name] = worker
    manager.tokens[worker.token] = worker.name
    return manager, worker


@pytest.mark.asyncio
async def test_concurrent_interactive_lanes_do_not_supersede_each_other(tmp_path, monkeypatch):
    manager, worker = await _lane_poll_manager(tmp_path, monkeypatch)

    polls = [
        asyncio.create_task(
            manager.poll(
                worker.token,
                _lane_poll_payload(remote.REMOTE_WORKER_INTERACTIVE_LANE),
                is_disconnected=_never_disconnected,
            )
        )
        for _ in range(remote.REMOTE_WORKER_INTERACTIVE_CONCURRENCY)
    ]
    await asyncio.sleep(0.1)
    assert not any(poll.done() for poll in polls)

    results = await asyncio.gather(*polls)
    assert all(result["job"] is None and result["heartbeat"] for result in results)
    assert not manager._active_poll_waiters


@pytest.mark.asyncio
async def test_reconnecting_worker_supersedes_stale_polls_beyond_lane_slots(tmp_path, monkeypatch):
    manager, worker = await _lane_poll_manager(tmp_path, monkeypatch)
    payload = _lane_poll_payload(remote.REMOTE_WORKER_INTERACTIVE_LANE)
    # A worker that went offline without closing its sockets leaves polls that
    # cannot observe the disconnect.
    stale_polls = [
        asyncio.create_task(manager.poll(worker.token, payload, is_disconnected=_never_disconnected))
        for _ in range(remote.REMOTE_WORKER_INTERACTIVE_CONCURRENCY)
    ]
    await asyncio.sleep(0.1)

    # The worker reconnects and opens its interactive lanes again. Each new lane
    # may only retire one stale poll, and never a live one.
    fresh_polls = [asyncio.create_task(manager.poll(worker.token, payload))]
    superseded = await asyncio.wait_for(stale_polls[0], timeout=0.5)
    assert superseded["job"] is None and superseded["heartbeat"]
    assert not any(poll.done() for poll in stale_polls[1:])

    fresh_polls += [asyncio.create_task(manager.poll(worker.token, payload)) for _ in range(3)]
    for stale_poll in stale_polls[1:]:
        result = await asyncio.wait_for(stale_poll, timeout=0.5)
        assert result["job"] is None and result["heartbeat"]
    await asyncio.sleep(0.1)
    assert not any(poll.done() for poll in fresh_polls)

    # Work offered after the reconnect must reach a live lane.
    worker.queue.put_nowait({"id": "job-live", "tool": "run_command", "args": {}})
    done, pending = await asyncio.wait(fresh_polls, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
    assert len(done) == 1
    assert next(iter(done)).result()["job"]["id"] == "job-live"
    for poll in pending:
        poll.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    assert not manager._active_poll_waiters


@pytest.mark.asyncio
async def test_transfer_lane_still_supersedes_its_previous_poll(tmp_path, monkeypatch):
    manager, worker = await _lane_poll_manager(tmp_path, monkeypatch)
    payload = _lane_poll_payload(remote.REMOTE_WORKER_TRANSFER_LANE)
    stale_poll = asyncio.create_task(manager.poll(worker.token, payload, is_disconnected=_never_disconnected))
    await asyncio.sleep(0.1)

    fresh_poll = asyncio.create_task(manager.poll(worker.token, payload))
    result = await asyncio.wait_for(stale_poll, timeout=0.5)
    assert result["job"] is None and result["heartbeat"]
    assert not fresh_poll.done()
    fresh_poll.cancel()
    await asyncio.gather(fresh_poll, return_exceptions=True)
    assert not manager._active_poll_waiters
