from __future__ import annotations

import base64
from collections import namedtuple
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import local_shell_mcp.human_ui as ui
from local_shell_mcp.audit import _audit_summary_entry, _coalesce_audit_records
from local_shell_mcp.settings import get_settings


def _configure(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AUTH_MODE", "none")
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "false")
    monkeypatch.setenv("LOCAL_SHELL_MCP_UI_WALLPAPER", "none")
    get_settings.cache_clear()


def test_linux_dashboard_readers_parse_proc_files(monkeypatch):
    samples = {
        "/proc/stat": "cpu  100 5 25 200 10 0 0 0 0 0\n",
        "/proc/meminfo": "MemTotal: 1000 kB\nMemAvailable: 400 kB\n",
        "/proc/net/dev": (
            "Inter-| Receive | Transmit\n"
            " face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n"
            "    lo: 500 0 0 0 0 0 0 0 500 0 0 0 0 0 0 0\n"
            "  eth0: 1000 0 0 0 0 0 0 0 2000 0 0 0 0 0 0 0\n"
        ),
    }

    def read_text(path, *args, **kwargs):  # noqa: ANN001, ARG001
        return samples[str(path).replace("\\", "/")]

    monkeypatch.setattr(ui.Path, "read_text", read_text)

    assert ui._read_linux_network() == (1000, 2000)
    assert ui._percent(25, 100) == 25.0
    assert ui._percent(1, 0) is None


def test_local_dashboard_snapshot_calculates_rates_and_percentages(tmp_path, monkeypatch):
    monkeypatch.setattr(ui.sys, "platform", "linux")
    monkeypatch.setattr(ui, "_CPU_SAMPLE", None)
    monkeypatch.setattr(ui, "_NETWORK_SAMPLE", None)
    cpu = iter([(1000, 200), (1200, 250)])
    network = iter([(100, 50), (300, 150), None, (300, 150)])
    monotonic = iter([10.0, 12.0, 14.0, 16.0])
    monkeypatch.setattr(ui, "_read_worker_cpu_times", lambda: next(cpu, None))
    monkeypatch.setattr(ui, "_read_worker_memory", lambda: (1000, 500))
    monkeypatch.setattr(ui, "_read_linux_network", lambda: next(network))
    monkeypatch.setattr(ui.os, "getloadavg", lambda: (2.0, 1.0, 0.5), raising=False)
    monkeypatch.setattr(ui.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(ui.time, "monotonic", lambda: next(monotonic))
    monkeypatch.setattr(ui.Path, "read_text", lambda *args, **kwargs: "123.4 0")
    DiskUsage = namedtuple("DiskUsage", "total used free")
    monkeypatch.setattr(ui.shutil, "disk_usage", lambda path: DiskUsage(1000, 600, 400))
    monkeypatch.setattr(ui, "get_settings", lambda: SimpleNamespace(workspace_root=tmp_path))

    first = ui._local_system_snapshot()
    second = ui._local_system_snapshot()
    unavailable = ui._local_system_snapshot()
    idle = ui._local_system_snapshot()

    assert unavailable["network_rx_bps"] is None
    assert unavailable["network_tx_bps"] is None
    assert idle["network_rx_bps"] == 0.0
    assert idle["network_tx_bps"] == 0.0

    assert first["network_rx_bps"] is None
    assert first["network_tx_bps"] is None
    assert first["cpu_percent"] == 50.0
    assert second["cpu_percent"] == 75.0
    assert second["memory_percent"] == 50.0
    assert second["disk_percent"] == 60.0
    assert second["network_rx_bps"] == 100.0
    assert second["network_tx_bps"] == 50.0
    assert second["uptime_s"] == 123


def test_local_dashboard_snapshot_uses_cross_platform_memory_reader(tmp_path, monkeypatch):
    monkeypatch.setattr(ui.sys, "platform", "darwin")
    monkeypatch.setattr(ui, "_CPU_SAMPLE", None)
    monkeypatch.setattr(ui, "_NETWORK_SAMPLE", None)
    monkeypatch.setattr(ui, "_read_worker_cpu_times", lambda: None)
    monkeypatch.setattr(ui, "_read_linux_network", lambda: None)
    monkeypatch.setattr(ui, "_read_worker_memory", lambda: (1_000, 250))
    monkeypatch.setattr(ui.os, "getloadavg", lambda: (0.0, 0.0, 0.0), raising=False)
    monkeypatch.setattr(ui.Path, "read_text", lambda *args, **kwargs: (_ for _ in ()).throw(OSError()))
    DiskUsage = namedtuple("DiskUsage", "total used free")
    monkeypatch.setattr(ui.shutil, "disk_usage", lambda path: DiskUsage(1000, 600, 400))
    monkeypatch.setattr(ui, "get_settings", lambda: SimpleNamespace(workspace_root=tmp_path))

    snapshot = ui._local_system_snapshot()

    assert snapshot["network_rx_bps"] is None
    assert snapshot["network_tx_bps"] is None
    assert snapshot["memory_percent"] == 25.0
    assert snapshot["memory_used_bytes"] == 250
    assert snapshot["memory_total_bytes"] == 1_000


def test_dashboard_helpers_build_alerts_and_activity(tmp_path, monkeypatch):
    monkeypatch.setattr(ui, "get_settings", lambda: SimpleNamespace(workspace_root=tmp_path))
    alerts = ui._dashboard_alerts(
        [
            {"name": "local", "status": "online", "info": {}},
            {"name": "old-node", "status": "online", "info": {"version": "3.0.1"}},
            {"name": "off-node", "status": "offline", "last_seen_age_s": 120, "info": {}},
        ],
        {"disk_percent": 96},
        [{"name": "seed-run", "status": "failed", "updated_at": ui.time.time(), "error": "OOM"}],
        [{"ok": False, "status": "failed"}],
        "3.0.4",
    )
    titles = {alert["title"] for alert in alerts}
    assert "old-node uses LSM 3.0.1" in titles
    assert "off-node is offline" in titles
    assert "Workspace disk is 96% full" in titles
    assert "Job seed-run failed" in titles
    assert "1 recent MCP call failure(s)" in titles
    assert ui._remote_version({"info": {"lsm_version": "3.0.5"}}) == "3.0.5"

    activity = ui._dashboard_activity(
        [
            {"ts": 3, "node": "a", "tool": "read_file", "ok": True},
            {"ts": 2, "node": "b", "tool": "run_shell", "ok": False},
            {"ts": 1, "node": "c", "tool": "job_start", "paired": False},
        ]
    )
    assert [item["kind"] for item in activity] == ["success", "failed", "running"]


def test_dashboard_activity_distinguishes_unpaired_ends_from_pending_starts():
    entries = _coalesce_audit_records(
        [
            {"event": "mcp_tool_call_end", "call_id": "a", "tool": "file_read", "ok": True, "duration_ms": 0},
            {"event": "mcp_tool_call_end", "call_id": "b", "tool": "file_write", "ok": False},
            {"event": "mcp_tool_call_start", "call_id": "c", "tool": "run_shell"},
        ]
    )
    activity = ui._dashboard_activity([_audit_summary_entry(entry) for entry in entries])
    assert {row["title"]: row["kind"] for row in activity} == {
        "file_read": "success",
        "file_write": "failed",
        "run_shell": "running",
    }


def test_dashboard_api_returns_macro_snapshot(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(
        ui,
        "_machine_rows",
        lambda: {
            "machines": [
                {"name": "local", "status": "online", "info": {"local": True}},
                {"name": "remote-a", "status": "offline", "last_seen_age_s": 90, "info": {}},
            ],
            "counts": {"online": 1, "offline": 1, "total": 2},
        },
    )
    monkeypatch.setattr(
        ui,
        "_local_system_snapshot",
        lambda: {
            "timestamp": 1000,
            "cpu_percent": 25,
            "cpu_count": 8,
            "memory_percent": 50,
            "disk_percent": 40,
            "load_1m": 1.2,
            "network_rx_bps": 100,
            "network_tx_bps": 50,
            "uptime_s": 3600,
        },
    )

    async def fake_shells():
        return {
            "sessions": [
                {"session_id": "job-session", "backend": "tmux"},
                *({"session_id": f"manual-{i}", "backend": "tmux"} for i in range(15)),
            ]
        }

    async def fake_jobs(include_finished=True, *, include_recent_failures=False, **_kwargs):  # noqa: ARG001
        return {
            "jobs": [
                {
                    "job_id": "job-1",
                    "name": "experiment",
                    "status": "running",
                    "session_id": "job-session",
                    "created_at": 900,
                },
                {"job_id": "job-2", "name": "done", "status": "completed"},
            ],
            "counts": {"running": 1, "completed": 1},
        }

    monkeypatch.setattr(ui, "list_shells", fake_shells)
    monkeypatch.setattr(ui, "list_jobs", fake_jobs)
    monkeypatch.setattr(
        ui,
        "query_audit",
        lambda **kwargs: {
            "entries": [
                {"ts": 950, "node": "local", "tool": "read_file", "ok": True, "operation": "files"},
                {"ts": 940, "node": "local", "tool": "run_shell", "ok": False, "operation": "shell"},
            ],
            "count": 2,
            "total_matched": 2,
        },
    )
    monkeypatch.setattr(
        ui,
        "version_info",
        lambda: {"version": "3.0.4", "package_version": "3.0.4", "python": "3.12", "platform": "test"},
    )

    response = TestClient(Starlette(routes=ui.ui_routes())).get("/api/ui/dashboard")

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["health"] == "attention"
    assert payload["machines"]["counts"]["total"] == 2
    assert [job["job_id"] for job in payload["jobs"]] == ["job-1"]
    assert [session["session_id"] for session in payload["sessions"]] == [f"manual-{i}" for i in range(12)]
    assert payload["session_count"] == 16
    assert payload["standalone_session_count"] == 15
    assert payload["audit_total_24h"] == 2
    assert any(alert["title"] == "remote-a is offline" for alert in payload["alerts"])
    assert any("MCP call failure" in alert["title"] for alert in payload["alerts"])
    assert [entry["kind"] for entry in payload["activity"]] == ["success", "failed"]


def test_dashboard_api_degrades_when_optional_sources_fail(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(ui, "_machine_rows", lambda: {"machines": [{"name": "local", "status": "online", "info": {}}], "counts": {"online": 1, "offline": 0, "total": 1}})
    monkeypatch.setattr(ui, "_local_system_snapshot", lambda: {"timestamp": 1, "disk_percent": 1})

    async def broken(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("optional source unavailable")

    monkeypatch.setattr(ui, "list_shells", broken)
    monkeypatch.setattr(ui, "list_jobs", broken)
    monkeypatch.setattr(ui, "query_audit", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("audit")))

    response = TestClient(Starlette(routes=ui.ui_routes())).get("/api/ui/dashboard")

    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["health"] == "attention"
    assert payload["jobs"] == []
    assert payload["sessions"] == []
    assert payload["activity"] == []
    assert {alert["title"] for alert in payload["alerts"]} == {
        "Persistent sessions unavailable",
        "Tracked jobs unavailable",
        "Audit activity unavailable",
    }


def test_dashboard_api_prioritizes_critical_alerts_before_truncation(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    machines = [
        {"name": "local", "status": "online", "info": {}},
        *[
            {"name": f"node-{index}", "status": "online", "info": {"lsm_version": "old"}}
            for index in range(15)
        ],
    ]
    monkeypatch.setattr(
        ui,
        "_machine_rows",
        lambda: {
            "machines": machines,
            "counts": {"online": len(machines), "offline": 0, "total": len(machines)},
        },
    )
    monkeypatch.setattr(ui, "_local_system_snapshot", lambda: {"timestamp": 1, "disk_percent": 96})
    monkeypatch.setattr(ui, "list_shells", lambda: {"sessions": []})

    async def no_jobs(include_finished=True, **_kwargs):  # noqa: ARG001
        return {"jobs": [], "counts": {}}

    monkeypatch.setattr(ui, "list_jobs", no_jobs)
    monkeypatch.setattr(ui, "query_audit", lambda **kwargs: {"entries": [], "total_matched": 0})
    monkeypatch.setattr(ui, "version_info", lambda: {"version": "current"})

    response = TestClient(Starlette(routes=ui.ui_routes())).get("/api/ui/dashboard")

    payload = response.json()["data"]
    assert len(payload["alerts"]) == 12
    assert payload["alerts"][0]["severity"] == "critical"
    assert payload["alerts"][0]["title"] == "Workspace disk is 96% full"


def test_dashboard_source_warnings_survive_offline_nodes_and_clear_on_recovery(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    nodes = [{"name": f"node-{index}", "status": "offline"} for index in range(15)]
    monkeypatch.setattr(ui, "_machine_rows", lambda: {"machines": nodes, "counts": {"offline": 15}})
    monkeypatch.setattr(ui, "_local_system_snapshot", lambda: {"disk_percent": 96})

    async def shells():
        return {"sessions": []}

    async def jobs(**kwargs):
        return {"jobs": [], "counts": {}}

    def audit(**kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(ui, "list_shells", shells)
    monkeypatch.setattr(ui, "list_jobs", jobs)
    monkeypatch.setattr(ui, "query_audit", audit)
    client = TestClient(Starlette(routes=ui.ui_routes()))

    alerts = client.get("/api/ui/dashboard").json()["data"]["alerts"]
    assert len(alerts) == 12
    assert alerts[0]["severity"] == "critical"
    assert alerts[1]["title"] == "Audit activity unavailable"

    monkeypatch.setattr(ui, "query_audit", lambda **kwargs: {"entries": []})
    recovered = client.get("/api/ui/dashboard").json()["data"]["alerts"]
    assert len(recovered) == 12
    assert recovered[1]["title"] == "node-0 is offline"
    assert all(alert["title"] != "Audit activity unavailable" for alert in recovered)


def test_native_file_write_accepts_base64_uploads(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    client = TestClient(Starlette(routes=ui.ui_routes()))
    payload = b"\x00native-webui\xff"

    response = client.post(
        "/api/ui/files/write",
        json={
            "machine": "local",
            "path": "upload.bin",
            "content": base64.b64encode(payload).decode("ascii"),
            "encoding": "base64",
            "overwrite": True,
        },
    )

    assert response.status_code == 200
    assert (tmp_path / "upload.bin").read_bytes() == payload


def test_dashboard_api_alerts_include_failures_outside_active_job_page(tmp_path, monkeypatch):
    import json
    import time

    import local_shell_mcp.jobs as jobs

    _configure(tmp_path, monkeypatch)
    state_dir = tmp_path / ".state"
    state_dir.mkdir()
    now = time.time()
    active = [
        {
            "job_id": f"active-{i}",
            "kind": "shell",
            "status": "running",
            "session_id": f"session-{i}",
            "created_at": now - i,
            "updated_at": now,
        }
        for i in range(30)
    ]
    failure = {
        "job_id": "failed-old-start",
        "status": "failed",
        "command": "python train.py",
        "error": "GPU out of memory",
        "created_at": now - 100_000,
        "updated_at": now - 10,
    }
    (state_dir / jobs.JOB_STORE_FILE_NAME).write_text(
        json.dumps({"version": jobs.JOB_STORE_VERSION, "jobs": [*active, failure]}),
        encoding="utf-8",
    )

    async def fake_shells():
        return {"sessions": [{"session_id": row["session_id"]} for row in active] + [{"session_id": "manual"}]}

    monkeypatch.setattr(jobs, "list_shells", fake_shells)
    monkeypatch.setattr(ui, "list_shells", fake_shells)
    monkeypatch.setattr(ui, "_machine_rows", lambda: {"machines": [], "counts": {}})
    monkeypatch.setattr(ui, "_local_system_snapshot", lambda: {"disk_percent": 10})
    monkeypatch.setattr(ui, "query_audit", lambda **kwargs: {"entries": [], "total_matched": 0})

    payload = TestClient(Starlette(routes=ui.ui_routes())).get("/api/ui/dashboard").json()["data"]
    assert payload["job_counts"]["running"] == 30
    assert payload["job_counts"]["failed"] == 1
    assert [row["session_id"] for row in payload["sessions"]] == ["manual"]
    assert len(payload["jobs"]) == 12
    assert all(row["status"] == "running" for row in payload["jobs"])
    assert payload["health"] == "attention"
    assert any(
        alert["title"] == "Job failed-old-start failed"
        and alert["detail"] == "GPU out of memory"
        and alert["node"] == "local"
        for alert in payload["alerts"]
    )


@pytest.mark.parametrize("page_fails", [False, True])
def test_remote_dashboard_requests_bounded_failure_summaries(tmp_path, monkeypatch, page_fails):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_REMOTE_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(ui, "_machine_rows", lambda: {"machines": [], "counts": {}})
    monkeypatch.setattr(ui, "_local_system_snapshot", lambda: {"disk_percent": 10})
    monkeypatch.setattr(ui, "query_audit", lambda **kwargs: {"entries": [], "total_matched": 0})
    seen = []

    async def dispatch(machine, local_call, remote_tool, remote_args):  # noqa: ARG001
        seen.append((machine, remote_tool, remote_args))
        if remote_tool == "job_list" and remote_args.get("offset") == 1:
            if page_fails:
                raise RuntimeError("worker offline")
            return {"jobs": [{"session_id": "job-session", "status": "running"}]}
        if remote_tool == "job_list":
            return {
                "jobs": [{"job_id": "active", "status": "running"}],
                "recent_failures": [
                    {
                        "job_id": "failed",
                        "status": "failed",
                        "error": "OOM",
                        "updated_at": ui.time.time(),
                    }
                ],
                "counts": {"running": 2, "failed": 1},
                "next_offset": 1,
            }
        return {"sessions": [{"session_id": "job-session"}, {"session_id": "manual"}]}

    monkeypatch.setattr(ui, "_machine_dispatch", dispatch)
    payload = (
        TestClient(Starlette(routes=ui.ui_routes()))
        .get("/api/ui/dashboard?machine=node1")
        .json()["data"]
    )
    assert (
        "node1",
        "job_list",
        {"include_finished": True, "include_recent_failures": True},
    ) in seen
    assert ("node1", "job_list", {"include_finished": False, "offset": 1}) in seen
    assert [row["session_id"] for row in payload["sessions"]] == ([] if page_fails else ["manual"])
    assert any(alert["title"] == "Standalone sessions unavailable" for alert in payload["alerts"]) == page_fails
    failure = next(alert for alert in payload["alerts"] if alert["title"] == "Job failed failed")
    assert failure["detail"] == "OOM"
    assert failure["node"] == "node1"


def test_dashboard_reuses_the_shell_listing_for_job_refresh(tmp_path, monkeypatch):
    import local_shell_mcp.jobs as jobs

    _configure(tmp_path, monkeypatch)
    shell_lists = {"ui": 0, "jobs": 0}

    async def fake_shells():
        shell_lists["ui"] += 1
        return {"sessions": [{"session_id": "job-session"}, {"session_id": "manual"}]}

    async def unexpected_job_shells():
        shell_lists["jobs"] += 1
        raise AssertionError("dashboard job refresh should reuse the shell listing")

    async def fake_jobs(include_finished=True, *, include_recent_failures=False, active_sessions=None, **_kwargs):  # noqa: ARG001
        assert active_sessions == {"job-session", "manual"}
        return {
            "jobs": [
                {
                    "job_id": "job-1",
                    "status": "running",
                    "session_id": "job-session",
                    "created_at": 1,
                }
            ],
            "counts": {"running": 1},
        }

    monkeypatch.setattr(ui, "list_shells", fake_shells)
    monkeypatch.setattr(jobs, "list_shells", unexpected_job_shells)
    monkeypatch.setattr(ui, "list_jobs", fake_jobs)
    monkeypatch.setattr(ui, "_machine_rows", lambda: {"machines": [], "counts": {}})
    monkeypatch.setattr(ui, "_local_system_snapshot", lambda: {"disk_percent": 10})
    monkeypatch.setattr(ui, "query_audit", lambda **kwargs: {"entries": [], "total_matched": 0})
    monkeypatch.setattr(ui, "version_info", lambda: {"version": "current"})

    payload = TestClient(Starlette(routes=ui.ui_routes())).get("/api/ui/dashboard").json()["data"]
    assert shell_lists == {"ui": 1, "jobs": 0}
    assert [session["session_id"] for session in payload["sessions"]] == ["manual"]
    assert payload["jobs"][0]["job_id"] == "job-1"


def test_dashboard_job_alert_age_uses_the_same_timestamp_as_the_recent_filter(monkeypatch):
    now = 200_000
    monkeypatch.setattr(ui.time, "time", lambda: now)
    jobs = [
        {"name": "old", "status": "failed", "created_at": now - 86_401},
        {"name": "boundary", "status": "lost", "created_at": now - 86_400, "updated_at": None},
        {"name": "updated", "status": "failed", "created_at": now - 90_000, "updated_at": now - 15},
        {"name": "fresh", "status": "failed", "created_at": now},
    ]
    alerts = ui._dashboard_alerts([], {}, jobs, [], "test")
    assert [(alert["title"], alert["age_s"]) for alert in alerts] == [
        ("Job boundary lost", 86_400),
        ("Job updated failed", 15),
        ("Job fresh failed", 0),
    ]
