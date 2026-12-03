from __future__ import annotations

import asyncio
import json
import stat
from io import BytesIO
from urllib.error import HTTPError

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from local_shell_mcp import __version__, remote
from local_shell_mcp import remote_worker_endpoint as endpoint
from local_shell_mcp import remote_worker_state as state
from local_shell_mcp.remote_worker_routes import remote_routes
from local_shell_mcp.settings import Settings, get_settings

OLD = "https://old.test"
NEW = "https://new.test"
NAME = "worker-a"
ACCESS = "test-worker-identity"


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER", "false")
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / "controller"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_STATE_DIR", str(tmp_path / "worker"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_POLL_TIMEOUT_S", "1")
    monkeypatch.delenv("LOCAL_SHELL_MCP_REMOTE_WORKER_MIGRATION_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def configure_target(monkeypatch, target=NEW):
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_WORKER_MIGRATION_URL", target)
    get_settings.cache_clear()


def enrolled_worker():
    state.write_worker_config(
        server=OLD, name=NAME, workdir="/work", runtime_digest="digest", runtime_version="6.1.0",
    )
    remote._write_worker_identity({"server": OLD, "name": NAME, "access": ACCESS, "workdir": "/work"})


def controller():
    manager = remote.RemoteManager()
    worker = remote.RemoteWorker(name=NAME, token=ACCESS)
    manager.workers[NAME] = worker
    manager.tokens[ACCESS] = NAME
    return manager, worker


def poll_payload(**extra):
    return {
        "protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION,
        "worker_version": __version__,
        "connected_server": OLD,
        "endpoint_migration_ready": True,
        **extra,
    }


@pytest.mark.parametrize("value", [
    "http://new.test", "https://user:password@new.test", "https://new.test/mcp",
    "https://new.test?", "https://new.test#fragment", "https://new.test:0",
    "https://new.test:invalid", "https://new.test\\evil", "https://new.test\n",
    "https://new%2etest", "//new.test", "", "https://[::1", "https://bad_host.test",
])
def test_reject_non_origin_targets(value):
    with pytest.raises(ValueError):
        endpoint.https_origin(value)


def test_settings_opt_in_and_normalization():
    assert Settings().remote_worker_migration_url is None
    assert Settings(remote_worker_migration_url="https://NEW.TEST:443/").remote_worker_migration_url == NEW
    assert endpoint.https_origin("https://[::1]:9443/") == "https://[::1]:9443"
    with pytest.raises(ValueError):
        Settings(remote_worker_migration_url="http://new.test")


@pytest.mark.asyncio
async def test_controller_only_offers_to_ready_worker_and_preserves_queue(monkeypatch):
    manager, worker = controller()
    configure_target(monkeypatch)
    job = {"id": "queued", "tool": "list_files", "args": {}}
    worker.queue.put_nowait(job)
    response = await manager.poll(ACCESS, poll_payload())
    assert response["endpoint_migration"] == {"target": NEW, "name": NAME}
    assert response["job"] is None
    assert worker.queue.qsize() == 1
    assert worker.info["controller_endpoint"] == OLD
    assert worker.info["endpoint_migration_target"] == NEW
    response = await manager.poll(ACCESS, poll_payload(endpoint_migration_ready=False))
    assert response["job"] == job
    for payload in (
        poll_payload(connected_server=NEW), poll_payload(connected_server="http://old.test"),
        {"protocol_version": remote.REMOTE_WORKER_POLL_PROTOCOL_VERSION, "worker_version": __version__},
    ):
        worker.queue.put_nowait(job)
        response = await manager.poll(ACCESS, payload)
        assert response["job"] == job
        assert "endpoint_migration" not in response
    worker.queue.put_nowait(job)
    response = await manager.poll(ACCESS, poll_payload(worker_version="old-version"))
    assert response["upgrade"]["required"]
    assert "endpoint_migration" not in response
    assert worker.queue.qsize() == 1


def proof_payload(**extra):
    nonce = "a" * 64
    return {
        "name": NAME, "origin": NEW, "nonce": nonce,
        "proof": endpoint.identity_proof(ACCESS, NAME, NEW, nonce, "worker"),
        **extra,
    }


def test_controller_proof_requires_enabled_target_and_correct_identity(monkeypatch):
    manager, _ = controller()
    monkeypatch.setattr(remote, "REMOTE_MANAGER", manager)
    client = TestClient(Starlette(routes=remote_routes()))
    path = "/remote/endpoint-proof"
    assert client.post(path, json=proof_payload()).status_code == 401
    configure_target(monkeypatch)
    response = client.post(path, json=proof_payload())
    assert response.status_code == 200
    assert response.json()["data"]["proof"] == endpoint.identity_proof(ACCESS, NAME, NEW, "a" * 64, "controller")
    for payload in (
        proof_payload(origin=OLD), proof_payload(name="unknown"), proof_payload(nonce="b" * 64),
        proof_payload(proof="0" * 64), proof_payload(proof=proof_payload()["nonce"]), [],
    ):
        rejected = client.post(path, json=payload)
        assert rejected.status_code == 401
        assert ACCESS not in rejected.text
    manager.tokens.pop(ACCESS)
    manager.workers.pop(NAME)
    assert client.post(path, json=proof_payload()).status_code == 401


def test_candidate_proof_never_sends_bearer_and_rejects_wrong_controller(monkeypatch):
    def fake_post(origin, path, payload, *, headers=None):
        assert origin == NEW and path == "/remote/endpoint-proof"
        assert headers is None and ACCESS not in json.dumps(payload)
        assert payload["proof"] == endpoint.identity_proof(ACCESS, NAME, NEW, payload["nonce"], "worker")
        return {"proof": endpoint.identity_proof(ACCESS, NAME, NEW, payload["nonce"], "controller")}

    monkeypatch.setattr(endpoint, "endpoint_post", fake_post)
    endpoint.verify_controller(NEW, NAME, ACCESS)
    monkeypatch.setattr(endpoint, "endpoint_post", lambda *args, **kwargs: {"proof": "0" * 64})
    with pytest.raises(PermissionError):
        endpoint.verify_controller(NEW, NAME, ACCESS)


def test_resume_checks_enrolled_token_and_disallows_redirects(monkeypatch):
    assert endpoint._NoRedirect().redirect_request(None, None, 307, "", {}, OLD) is None
    monkeypatch.setattr(endpoint, "endpoint_post", lambda *args, **kwargs: {"name": NAME, "token": "wrong"})
    with pytest.raises(PermissionError):
        endpoint.verify_resume(NEW, ACCESS)


@pytest.mark.parametrize(("status", "body", "message"), [
    (201, b'{"ok":true,"data":{}}', "verification failed"),
    (200, b"x" * 65537, "response too large"),
    (200, b'[]', "verification failed"),
    (200, b'{"ok":false,"data":{}}', "verification failed"),
    (200, b'{"ok":true,"data":[]}', "verification failed"),
])
def test_endpoint_post_rejects_invalid_responses(monkeypatch, status, body, message):
    class Response(BytesIO):
        pass

    response = Response(body)
    response.status = status

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == NEW + "/remote/endpoint-proof"
            assert request.get_method() == "POST"
            assert timeout == 8
            return response

    def build_opener(handler):
        assert isinstance(handler, endpoint._NoRedirect)
        return Opener()

    monkeypatch.setattr(endpoint.urllib.request, "build_opener", build_opener)
    with pytest.raises(RuntimeError, match=message):
        endpoint.endpoint_post(NEW, "/remote/endpoint-proof", {})
    assert response.closed


def test_endpoint_record_preserves_identity_and_runtime_metadata():
    enrolled_worker()
    original = state.read_worker_config()
    migration = state.select_worker_endpoint(OLD, NEW, NEW)
    assert migration["selected"] == NEW
    assert state.read_worker_config() == {**original, "server": NEW}
    assert remote._read_worker_identity(NEW)["access"] == ACCESS
    assert remote._read_worker_identity(OLD) is None
    assert ACCESS not in state.worker_endpoint_migration_path().read_text()
    if not state._is_windows():
        assert stat.S_IMODE(state.worker_endpoint_migration_path().stat().st_mode) == 0o600
    state.select_worker_endpoint(OLD, NEW, OLD, retry_after=123)
    assert state.read_worker_config() == original
    assert remote._read_worker_identity(OLD)["access"] == ACCESS
    assert state.read_worker_endpoint_migration()["retry_after"] == 123


@pytest.mark.parametrize("changes", [
    {"version": 2}, {"source": None}, {"target": None}, {"target": OLD},
    {"selected": "https://other.test"}, {"retry_after": "later"}, {"retry_after": float("inf")},
])
def test_invalid_migration_record_never_changes_enrolled_endpoint(changes):
    enrolled_worker()
    record = state.select_worker_endpoint(OLD, NEW, NEW)
    path = state.worker_endpoint_migration_path()
    path.write_text(json.dumps({**record, **changes}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid worker endpoint migration record"):
        state.recover_worker_endpoint_migration()
    assert state.read_worker_config()["server"] == NEW
    assert remote._read_worker_identity(NEW)["access"] == ACCESS


@pytest.mark.parametrize("fail_file", ["identity.json", "config.json"])
@pytest.mark.parametrize("rollback", [False, True])
def test_interrupted_migration_record_recovers_both_files(monkeypatch, fail_file, rollback):
    enrolled_worker()
    if rollback:
        state.select_worker_endpoint(OLD, NEW, NEW)
    selected = OLD if rollback else NEW
    real_write = state._write_endpoint_json

    def interrupted(path, data):
        if path.name == fail_file:
            raise OSError("simulated crash")
        real_write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(state, "_write_endpoint_json", interrupted)
        with pytest.raises(OSError):
            state.select_worker_endpoint(OLD, NEW, selected)
    assert state.recover_worker_endpoint_migration()["selected"] == selected
    assert state.read_worker_config()["server"] == selected
    assert remote._read_worker_identity(selected)["access"] == ACCESS


def test_stale_migration_record_does_not_modify_new_enrollment():
    enrolled_worker()
    state.select_worker_endpoint(OLD, NEW, NEW)
    remote._write_worker_identity({"server": OLD, "name": NAME, "access": "different-token"})
    state.write_worker_config(server=OLD, name=NAME, workdir="/new-work")
    assert state.recover_worker_endpoint_migration() is None
    assert state.read_worker_config()["server"] == OLD
    assert remote._read_worker_identity(OLD)["access"] == "different-token"


@pytest.mark.asyncio
async def test_live_migration_drains_active_and_in_flight_lanes(monkeypatch):
    enrolled_worker()
    active = asyncio.Event()
    release = asyncio.Event()
    offer_seen = asyncio.Event()
    late_claim = asyncio.Event()
    events = []
    worker_state = remote._WorkerLaneState(endpoint_enabled=True, access=ACCESS)

    async def poll(server, headers, timeout, payload, lane_state, changed):
        lane = payload["lane"]
        if lane == "interactive":
            return {"data": {"job": {"id": "active"}}}
        if lane == "transfer":
            await active.wait()
            offer_seen.set()
            return {"data": {"endpoint_migration": {"target": NEW, "name": NAME}}}
        await offer_seen.wait()
        while lane_state.endpoint_offer is None:
            await asyncio.sleep(0)
        return {"data": {"job": {"id": "late"}}}

    async def run_job(job, *args):
        if job["id"] == "active":
            active.set()
        else:
            late_claim.set()
        await release.wait()
        events.append(job["id"])

    def verify(*args):
        assert {"active", "late"} <= set(events)
        events.append("proof")

    monkeypatch.setattr(remote, "_worker_poll_request", poll)
    monkeypatch.setattr(remote, "_run_worker_job", run_job)
    monkeypatch.setattr(remote, "_worker_resource_snapshot", lambda: {})
    monkeypatch.setattr(remote, "verify_controller", verify)
    monkeypatch.setattr(remote, "verify_resume", lambda *args: events.append("resume"))
    changed, lock = asyncio.Event(), asyncio.Lock()
    lanes = [asyncio.create_task(remote._worker_poll_lane(
        lane, OLD, {}, 1, 1, worker_state, changed, lock,
    )) for lane in ("interactive", "transfer", "late")]
    try:
        await asyncio.wait_for(late_claim.wait(), 5)
        assert state.read_worker_config()["server"] == OLD
        assert "proof" not in events
        release.set()
        await asyncio.wait_for(asyncio.gather(*lanes), 5)
    finally:
        for task in lanes:
            task.cancel()
        await asyncio.gather(*lanes, return_exceptions=True)
    assert worker_state.endpoint_next == NEW
    assert events[-2:] == ["proof", "resume"]
    assert remote._read_worker_identity(NEW)["access"] == ACCESS


@pytest.mark.asyncio
async def test_invalid_candidate_keeps_old_identity_and_does_not_starve_jobs(monkeypatch):
    enrolled_worker()
    ran_job = asyncio.Event()
    worker_state = remote._WorkerLaneState(endpoint_enabled=True, access=ACCESS)

    async def poll(server, headers, timeout, payload, lane_state, changed):
        if payload["endpoint_migration_ready"]:
            return {"data": {"endpoint_migration": {"target": NEW, "name": NAME}}}
        return {"data": {"job": {"id": "still-available"}}}

    def reject(*args):
        raise PermissionError("wrong controller")

    async def run_job(*args):
        ran_job.set()
        await asyncio.Future()

    monkeypatch.setattr(remote, "_worker_poll_request", poll)
    monkeypatch.setattr(remote, "_worker_resource_snapshot", lambda: {})
    monkeypatch.setattr(remote, "verify_controller", reject)
    monkeypatch.setattr(remote, "verify_resume", lambda *args: pytest.fail("sent bearer before proof"))
    monkeypatch.setattr(remote, "_run_worker_job", run_job)
    task = asyncio.create_task(remote._worker_poll_lane(
        "interactive", OLD, {}, 1, 1, worker_state, asyncio.Event(), asyncio.Lock(),
    ))
    try:
        await asyncio.wait_for(ran_job.wait(), 5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert state.read_worker_config()["server"] == OLD
    assert remote._read_worker_identity(OLD)["access"] == ACCESS
    assert state.read_worker_endpoint_migration() is None
    assert worker_state.endpoint_retry_after > remote._utc()


@pytest.mark.asyncio
@pytest.mark.parametrize(("current", "alternate"), [(NEW, OLD), (OLD, NEW)])
async def test_running_worker_falls_back_to_previous_verified_origin(monkeypatch, current, alternate):
    enrolled_worker()
    state.select_worker_endpoint(OLD, NEW, current)
    worker_state = remote._WorkerLaneState(endpoint_enabled=True, endpoint_fallback=alternate, access=ACCESS)

    def unavailable(*args):
        raise remote.WorkerHttpError(current, 401, "route unavailable")

    calls = []
    monkeypatch.setattr(remote, "_worker_post_json", unavailable)
    monkeypatch.setattr(remote, "verify_resume", lambda origin, token: calls.append((origin, token)))
    assert await remote._worker_poll_request(current, {}, 1, {}, worker_state, asyncio.Event()) is None
    assert worker_state.endpoint_offer == (alternate, "")
    assert await remote._apply_worker_endpoint_offer(current, worker_state) == alternate
    assert calls == [(alternate, ACCESS), (alternate, ACCESS)]
    assert state.read_worker_config()["server"] == alternate
    record = state.read_worker_endpoint_migration()
    assert (record["source"], record["target"], record["selected"]) == (OLD, NEW, alternate)
    assert remote._read_worker_identity(alternate)["access"] == ACCESS
    assert state.read_worker_endpoint_migration()["retry_after"] > remote._utc()


@pytest.mark.asyncio
@pytest.mark.parametrize(("current", "alternate"), [(NEW, OLD), (OLD, NEW)])
async def test_startup_fallback_preserves_identity_when_selected_origin_unavailable(monkeypatch, tmp_path, current, alternate):
    from local_shell_mcp import remote_worker_installer

    enrolled_worker()
    state.select_worker_endpoint(OLD, NEW, current)
    monkeypatch.setattr(remote_worker_installer, "ensure_platform_dependencies", lambda: {"available": True})
    monkeypatch.setattr(remote, "worker_info", lambda *args: {})
    monkeypatch.setattr(remote, "worker_capabilities", lambda: [])
    monkeypatch.setattr(remote, "_worker_post_json_forever", lambda *args: pytest.fail("re-enrollment attempted"))

    def resume(origin, token, payload=None):
        assert token == ACCESS
        if origin == current:
            raise ConnectionError("unavailable")
        return {"name": NAME, "token": token}

    monkeypatch.setattr(remote, "verify_resume", resume)
    selected = await remote._run_worker_connection(current, "", None, str(tmp_path))
    assert selected == alternate
    assert remote._read_worker_identity(alternate)["access"] == ACCESS
    assert state.read_worker_config()["server"] == alternate
    record = state.read_worker_endpoint_migration()
    assert (record["source"], record["target"], record["selected"]) == (OLD, NEW, alternate)


@pytest.mark.asyncio
@pytest.mark.parametrize(("current", "alternate"), [(NEW, OLD), (OLD, NEW)])
@pytest.mark.parametrize("multiple_lanes", [False, True])
async def test_claimed_job_survives_failed_start_heartbeat(monkeypatch, current, alternate, multiple_lanes):
    enrolled_worker()
    state.select_worker_endpoint(OLD, NEW, current)
    worker_state = remote._WorkerLaneState(endpoint_enabled=True, endpoint_fallback=alternate, access=ACCESS)
    changed, lock = asyncio.Event(), asyncio.Lock()
    job = {"id": "claimed", "tool": "list_files", "args": {}, "reset_generation": 7}
    claimed = asyncio.Event()
    executed = []
    attempts = []
    results = []

    async def poll(server, headers, timeout, payload, lane_state, state_changed):
        if payload["lane"] == "interactive":
            claimed.set()
            return {"data": {"job": job}}
        await claimed.wait()
        # The second lane observes the same outage while a claimed job is starting.
        while not worker_state.endpoint_offer:
            await state_changed.wait()
            state_changed.clear()
        return None

    def post(url, payload, headers, timeout):
        assert url.endswith("/heartbeat")
        assert payload["job_id"] == job["id"]
        assert payload["starting"]
        attempts.append(url)
        if url.startswith(current):
            raise remote.WorkerHttpError(current, 503, "ingress unavailable")
        assert url.startswith(alternate)
        return {"data": {"accepted": True, "reset_generation": 7}}

    async def execute(tool, args):
        executed.append((tool, args))
        return {"ok": True}

    monkeypatch.setattr(remote, "_worker_poll_request", poll)
    monkeypatch.setattr(remote, "_worker_post_json", post)
    monkeypatch.setattr(remote, "_worker_resource_snapshot", lambda: {})
    monkeypatch.setattr(remote, "execute_worker_tool", execute)
    monkeypatch.setattr(remote, "_worker_store_result_outbox", results.append)
    monkeypatch.setattr(remote, "verify_resume", lambda origin, token: None)
    lanes = ["interactive", "transfer"] if multiple_lanes else ["interactive"]
    await asyncio.wait_for(asyncio.gather(*(remote._worker_poll_lane(
        lane, current, {}, 1, 1, worker_state, changed, lock,
    ) for lane in lanes)), 5)
    assert attempts == [current + "/remote/heartbeat", alternate + "/remote/heartbeat"]
    assert executed == [("list_files", {})]
    assert len(results) == 1
    assert results[0]["job_id"] == "claimed" and results[0]["ok"]
    assert results[0]["reset_generation"] == 7
    assert worker_state.endpoint_next == alternate
    assert worker_state.active_jobs == worker_state.polling == 0
    record = state.read_worker_endpoint_migration()
    assert (record["source"], record["target"], record["selected"]) == (OLD, NEW, alternate)
    assert remote._read_worker_identity(alternate)["access"] == ACCESS


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_succeeds", [False, True])
async def test_job_retry_uses_original_if_alternate_unavailable(monkeypatch, probe_succeeds):
    worker_state = remote._WorkerLaneState(endpoint_enabled=True, endpoint_fallback=OLD, access=ACCESS)
    changed = asyncio.Event()
    attempts = []

    def post(url, payload, headers, timeout):
        attempts.append(url)
        if len(attempts) == 1 or url.startswith(OLD):
            raise remote.WorkerHttpError(url, 503, "temporary outage")
        return {"data": {"accepted": True}}

    def probe(origin, token):
        if not probe_succeeds:
            raise ConnectionError("alternate unavailable")

    monkeypatch.setattr(remote, "_worker_post_json", post)
    monkeypatch.setattr(remote, "verify_resume", probe)
    monkeypatch.setattr(remote, "_worker_retry_delay", lambda attempt: 0)
    result = await asyncio.wait_for(remote._worker_post_json_forever(
        NEW + "/remote/heartbeat", {"job_id": "claimed", "starting": True}, {}, 1,
        failover=(worker_state, changed),
    ), 5)
    assert result["data"]["accepted"]
    expected = [NEW, OLD, NEW] if probe_succeeds else [NEW, NEW]
    assert attempts == [origin + "/remote/heartbeat" for origin in expected]
    assert changed.is_set() == probe_succeeds


@pytest.mark.asyncio
async def test_job_retry_can_replace_planned_migration_with_verified_failover(monkeypatch):
    worker_state = remote._WorkerLaneState(
        endpoint_enabled=True, endpoint_fallback=OLD, endpoint_offer=(OLD, NAME), access=ACCESS,
    )
    changed = asyncio.Event()

    def post(url, payload, headers, timeout):
        if url.startswith(NEW):
            raise remote.WorkerHttpError(url, 401, "old ingress unavailable")
        return {"data": {"accepted": True}}

    monkeypatch.setattr(remote, "_worker_post_json", post)
    monkeypatch.setattr(remote, "verify_resume", lambda origin, token: None)
    result = await asyncio.wait_for(remote._worker_post_json_forever(
        NEW + "/remote/heartbeat", {"job_id": "claimed"}, {}, 1,
        failover=(worker_state, changed),
    ), 5)
    assert result["data"]["accepted"]
    assert worker_state.endpoint_offer == (OLD, "")
    assert remote._worker_job_heartbeat_server(NEW, (worker_state, changed)) == OLD


@pytest.mark.asyncio
async def test_job_permanent_error_not_retried_if_alternate_rejects_identity(monkeypatch):
    worker_state = remote._WorkerLaneState(endpoint_enabled=True, endpoint_fallback=OLD, access=ACCESS)
    changed = asyncio.Event()
    error = remote.WorkerHttpError(NEW, 401, "rejected")

    def post(*args):
        raise error

    def reject(origin, token):
        raise HTTPError(origin, 401, "rejected", {}, None)

    monkeypatch.setattr(remote, "_worker_post_json", post)
    monkeypatch.setattr(remote, "verify_resume", reject)
    with pytest.raises(remote.WorkerHttpError) as exc:
        await asyncio.wait_for(remote._worker_post_json_forever(
            NEW + "/remote/heartbeat", {}, {}, 1, failover=(worker_state, changed),
        ), 5)
    assert exc.value is error
    assert worker_state.endpoint_offer is None


@pytest.mark.asyncio
async def test_revoked_identity_is_not_reenrolled_or_deleted(monkeypatch, tmp_path):
    from local_shell_mcp import remote_worker_installer

    enrolled_worker()
    state.select_worker_endpoint(OLD, NEW, NEW)
    monkeypatch.setattr(remote_worker_installer, "ensure_platform_dependencies", lambda: {"available": True})
    monkeypatch.setattr(remote, "worker_info", lambda *args: {})
    monkeypatch.setattr(remote, "worker_capabilities", lambda: [])

    def revoked(origin, token, payload=None):
        raise HTTPError(origin, 401, "revoked", {}, None)

    monkeypatch.setattr(remote, "verify_resume", revoked)
    with pytest.raises(RuntimeError, match="identity rejected at both endpoints"):
        await remote._run_worker_connection(NEW, "", None, str(tmp_path))
    assert remote._read_worker_identity(NEW)["access"] == ACCESS


@pytest.mark.asyncio
async def test_dual_https_ingress_migration_and_failback(tmp_path, monkeypatch):
    import shutil
    import socket
    import subprocess
    import sys

    import uvicorn

    from local_shell_mcp import remote_worker_installer

    openssl = shutil.which("openssl")
    if sys.platform != "linux" or openssl is None or shutil.which("curl") is None:
        pytest.skip("Linux with OpenSSL and curl required for dual HTTPS integration test")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", str(key), "-out", str(cert),
    ], check=True, capture_output=True)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("CURL_CA_BUNDLE", str(cert))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_RESULT_OUTBOX_DIR", str(tmp_path / "outbox"))
    app = Starlette(routes=remote_routes())
    listeners = []
    for _ in range(2):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listeners.append(listener)
    old, new = [f"https://127.0.0.1:{sock.getsockname()[1]}" for sock in listeners]
    monkeypatch.setenv("LOCAL_SHELL_MCP_PUBLIC_BASE_URL", old)
    configure_target(monkeypatch, new)
    manager = remote.RemoteManager()
    monkeypatch.setattr(remote, "REMOTE_MANAGER", manager)
    invite = await manager.create_invite(NAME, base_url=old)
    registration = await manager.register_worker({"invite": invite["code"], "name": NAME})
    access = registration["token"]
    state.write_worker_config(server=old, name=NAME, workdir=str(tmp_path))
    remote._write_worker_identity({"server": old, "name": NAME, "access": access, "workdir": str(tmp_path)})
    monkeypatch.setattr(remote_worker_installer, "ensure_platform_dependencies", lambda: {"available": True})
    monkeypatch.setattr(remote, "worker_info", lambda *args: {})
    monkeypatch.setattr(remote, "worker_capabilities", lambda: [])
    monkeypatch.setattr(remote, "_worker_resource_snapshot", lambda: {})
    servers = [uvicorn.Server(uvicorn.Config(
        app, log_level="error", access_log=False, ssl_certfile=str(cert), ssl_keyfile=str(key),
        timeout_graceful_shutdown=2,
    )) for _ in listeners]
    tasks = [asyncio.create_task(server.serve(sockets=[sock])) for server, sock in zip(servers, listeners, strict=True)]
    worker_task = None

    async def wait_until(predicate, timeout=20):
        async def check():
            while not predicate():
                if worker_task is not None and worker_task.done():
                    await worker_task
                    pytest.fail("worker exited unexpectedly")
                await asyncio.sleep(0.05)
        await asyncio.wait_for(check(), timeout)

    try:
        await wait_until(lambda: all(server.started for server in servers))
        worker_task = asyncio.create_task(remote._run_worker_locked(old, "", NAME, str(tmp_path)))
        await wait_until(lambda: state.read_worker_config()["server"] == new and
                         manager.workers[NAME].info.get("controller_endpoint") == new)
        assert remote._read_worker_identity(new)["access"] == access
        assert set(manager.workers) == {NAME}
        # Shut down only the new ingress; the old ingress and registry survive.
        servers[1].should_exit = True
        await asyncio.wait_for(tasks[1], 10)
        await wait_until(lambda: state.read_worker_config()["server"] == old and
                         manager.workers[NAME].info.get("controller_endpoint") == old)
        assert remote._read_worker_identity(old)["access"] == access
        assert set(manager.workers) == {NAME}
        assert state.read_worker_endpoint_migration()["retry_after"] > remote._utc()
    finally:
        if worker_task is not None:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
        for sock in listeners:
            sock.close()


def test_cached_runtime_can_start_without_new_ingress(monkeypatch):
    from local_shell_mcp import remote_worker_cli as cli

    enrolled_worker()
    state.select_worker_endpoint(OLD, NEW, NEW)
    state.worker_runtime_dir().mkdir()
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli, "install_or_update_runtime", lambda *args: pytest.fail("network required to start cached worker"))
    monkeypatch.setattr(cli, "install_launcher", lambda: None)
    monkeypatch.setattr(cli, "ensure_user_bin_on_path", lambda: None)
    monkeypatch.setattr(cli, "refresh_installed_service_definition", lambda: None)
    cli._prepare_worker_start()
    assert state.read_worker_config()["server"] == NEW


def test_runtime_bundle_uses_selected_ingress(monkeypatch):
    from local_shell_mcp import remote_worker_installer as installer

    manifest = {
        "schema_version": 1, "sha256": "a" * 64,
        "bundle_version": "6.1.0", "url": OLD + "/remote/worker-bundle.tgz?sha256=" + "a" * 64,
    }
    monkeypatch.setattr(installer, "_fetch_bytes", lambda url: json.dumps(manifest).encode())
    assert installer.fetch_manifest(NEW)["url"] == manifest["url"].replace(OLD, NEW)
    manifest["url"] = "https://cdn.test/custom-bundle.tgz"
    assert installer.fetch_manifest(NEW)["url"] == manifest["url"]
