from __future__ import annotations

import asyncio
import os
import threading
from types import SimpleNamespace

import pytest

import local_shell_mcp
import local_shell_mcp.cli_call as cli_call
import local_shell_mcp.human_ui as human_ui
import local_shell_mcp.jobs as jobs
import local_shell_mcp.main as main_module
import local_shell_mcp.remote as remote
import local_shell_mcp.remote_worker_cli as remote_worker_cli
import local_shell_mcp.settings as settings_module
import local_shell_mcp.tools as tools
import local_shell_mcp.version as version


class FakeMcp:
    def __init__(self, *, streamable: bool = False, sse: bool = False, legacy_type_error: bool = False):
        self.calls: list[tuple[str, object]] = []
        self._legacy_type_error = legacy_type_error
        self._session_manager = SimpleNamespace(session_idle_timeout=0)
        if streamable:
            self.streamable_http_app = lambda: "streamable-inner"
        if sse:
            self.sse_app = lambda: "sse-inner"

    def run(self, *, transport: str) -> None:
        self.calls.append(("run", transport))
        if self._legacy_type_error and transport == "streamable-http":
            self._legacy_type_error = False
            raise TypeError("old sdk")


def _settings(**updates):
    defaults = {
        "mode": "mcp",
        "host": "127.0.0.1",
        "port": 9876,
        "forwarded_allow_ips": "10.0.0.2",
        "auth_mode": "none",
        "remote_enabled": False,
        "mcp_session_idle_timeout_s": 9,
    }
    defaults.update(updates)
    return SimpleNamespace(**defaults)


def test_run_mcp_stdio_and_legacy_fallback(monkeypatch):
    validated = []
    fake = FakeMcp()
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(mode="stdio"))
    monkeypatch.setattr(settings_module, "validate_public_oauth_configuration", validated.append)
    monkeypatch.setattr(tools, "build_mcp", lambda: fake)

    main_module.run_mcp()

    assert fake.calls == [("run", "stdio")]
    assert validated and validated[0].mode == "stdio"

    legacy = FakeMcp(legacy_type_error=True)
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(tools, "build_mcp", lambda: legacy)
    main_module.run_mcp()
    assert legacy.calls == [("run", "streamable-http"), ("run", "sse")]


def test_run_mcp_does_not_eagerly_create_ui_credential(monkeypatch):
    import local_shell_mcp.ui_security as ui_security

    fake = FakeMcp(legacy_type_error=True)
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(settings_module, "validate_public_oauth_configuration", lambda value: None)
    monkeypatch.setattr(tools, "build_mcp", lambda: fake)
    monkeypatch.setattr(
        ui_security,
        "issue_ui_local_token",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("UI credential materialized at startup")),
    )

    main_module.run_mcp()

    assert fake.calls == [("run", "streamable-http"), ("run", "sse")]


def test_run_mcp_streamable_and_sse(monkeypatch):
    runs = []

    def fake_run(app, settings):  # noqa: ANN001
        runs.append(
            (
                app,
                {
                    "host": settings.host,
                    "port": settings.port,
                    "forwarded_allow_ips": settings.forwarded_allow_ips,
                    "timeout_graceful_shutdown": main_module._GRACEFUL_SHUTDOWN_TIMEOUT_S,
                    "log_level": main_module._log_level_name().lower(),
                },
            )
        )

    monkeypatch.setattr(main_module, "_run_uvicorn", fake_run)
    monkeypatch.setattr(settings_module, "validate_public_oauth_configuration", lambda value: None)
    monkeypatch.setattr(main_module, "_build_mcp_http_app", lambda mcp: ("wrapped", mcp))

    streamable = FakeMcp(streamable=True)
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings())
    monkeypatch.setattr(tools, "build_mcp", lambda: streamable)
    main_module.run_mcp()
    assert runs.pop() == (
        ("wrapped", streamable),
        {
            "host": "127.0.0.1",
            "port": 9876,
            "forwarded_allow_ips": "10.0.0.2",
            "timeout_graceful_shutdown": 10,
            "log_level": "warning",
        },
    )

    class FakeApp:
        def __init__(self):
            self.middleware = []

        def add_middleware(self, middleware, **kwargs):
            self.middleware.append((middleware, kwargs))

    monkeypatch.setattr(main_module, "_with_oauth_routes", lambda inner: FakeApp())
    for auth_mode, expected_middleware_count in (("none", 1), ("oauth", 2)):
        sse = FakeMcp(sse=True)
        monkeypatch.setattr(settings_module, "get_settings", lambda mode=auth_mode: _settings(auth_mode=mode))
        monkeypatch.setattr(tools, "build_mcp", lambda item=sse: item)
        main_module.run_mcp()
        app, kwargs = runs.pop()
        assert kwargs == {
            "host": "127.0.0.1",
            "port": 9876,
            "forwarded_allow_ips": "10.0.0.2",
            "timeout_graceful_shutdown": 10,
            "log_level": "warning",
        }
        assert len(app.middleware) == expected_middleware_count


def test_build_mcp_http_app_applies_timeout_and_middleware(monkeypatch):
    class FakeInnerMcp:
        def __init__(self):
            self._session_manager = SimpleNamespace(session_idle_timeout=0)

        def streamable_http_app(self):
            return object()

    class FakeApp:
        def __init__(self):
            self.middleware = []

        def add_middleware(self, middleware, **kwargs):
            self.middleware.append((middleware, kwargs))

    fake_app = FakeApp()
    monkeypatch.setattr(main_module, "_with_oauth_routes", lambda inner: fake_app)
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(auth_mode="oauth"))
    mcp = FakeInnerMcp()

    result = main_module._build_mcp_http_app(mcp)

    assert result is fake_app
    assert mcp._session_manager.session_idle_timeout == 9
    assert len(fake_app.middleware) == 4

    no_manager = SimpleNamespace(streamable_http_app=lambda: object())
    fake_app.middleware.clear()
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(auth_mode="none"))
    main_module._build_mcp_http_app(no_manager)
    assert len(fake_app.middleware) == 2


def test_run_http(monkeypatch):
    import local_shell_mcp.http_app as http_app

    settings = _settings(mode="http")
    calls = []
    monkeypatch.setattr(settings_module, "get_settings", lambda: settings)
    monkeypatch.setattr(settings_module, "validate_public_oauth_configuration", lambda value: calls.append(("validate", value)))
    monkeypatch.setattr(http_app, "build_http_app", lambda: "http-app")

    def fake_run(app, run_settings):  # noqa: ANN001
        calls.append(
            (
                app,
                {
                    "host": run_settings.host,
                    "port": run_settings.port,
                    "forwarded_allow_ips": run_settings.forwarded_allow_ips,
                    "timeout_graceful_shutdown": main_module._GRACEFUL_SHUTDOWN_TIMEOUT_S,
                    "log_level": main_module._log_level_name().lower(),
                },
            )
        )

    monkeypatch.setattr(main_module, "_run_uvicorn", fake_run)

    main_module.run_http()

    assert calls == [
        ("validate", settings),
        (
            "http-app",
            {
                "host": "127.0.0.1",
                "port": 9876,
                "forwarded_allow_ips": "10.0.0.2",
                "timeout_graceful_shutdown": 10,
                "log_level": "warning",
            },
        ),
    ]


def test_run_uvicorn_interrupts_remote_polls_before_base_shutdown(monkeypatch):
    import uvicorn

    calls = []
    configs = []

    class FakeConfig:
        def __init__(self, app, **kwargs):  # noqa: ANN001
            self.app = app
            self.kwargs = kwargs
            configs.append(self)

    class FakeServer:
        def __init__(self, config):  # noqa: ANN001
            self.config = config
            self.started = True

        def run(self):
            asyncio.run(self.shutdown(sockets=["socket"]))

        async def shutdown(self, sockets=None):  # noqa: ANN001
            calls.append(("base", sockets))

    monkeypatch.setattr(uvicorn, "Config", FakeConfig)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(
        remote,
        "_prepare_remote_polls_for_server_start",
        lambda: calls.append(("prepare", None)),
    )
    monkeypatch.setattr(
        remote,
        "_interrupt_remote_polls_for_shutdown",
        lambda: calls.append(("interrupt", None)) or 0,
    )
    monkeypatch.setattr(
        remote,
        "remote_manager",
        lambda: SimpleNamespace(flush_registry=lambda: calls.append(("flush", None))),
    )

    settings = _settings()
    main_module._run_uvicorn("app", settings)

    assert configs[0].app == "app"
    assert configs[0].kwargs == {
        "host": "127.0.0.1",
        "port": 9876,
        "forwarded_allow_ips": "10.0.0.2",
        "timeout_graceful_shutdown": 10,
        "log_level": "warning",
    }
    assert calls == [
        ("prepare", None),
        ("interrupt", None),
        ("base", ["socket"]),
        ("flush", None),
    ]


def test_remote_state_shutdown_flush_is_bounded(caplog):
    release = threading.Event()
    manager = SimpleNamespace(flush_registry=lambda: release.wait(1))
    try:
        asyncio.run(main_module._flush_remote_state_for_shutdown(manager, timeout_s=0.001))
        assert "Timed out persisting remote worker state" in caplog.text
    finally:
        release.set()


def test_remote_state_shutdown_flush_logs_failures(caplog):
    def fail_flush():
        raise OSError("state backend unavailable")

    manager = SimpleNamespace(flush_registry=fail_flush)
    asyncio.run(main_module._flush_remote_state_for_shutdown(manager, timeout_s=0.1))

    assert "Failed to persist remote worker state" in caplog.text
    assert "state backend unavailable" in caplog.text


def test_await_shutdown_step_bounds_blocking_and_logs_failures(caplog):
    import logging
    import time

    caplog.set_level(logging.WARNING, logger=main_module.__name__)

    async def exercise() -> float:
        ran_after = False

        async def ok_step() -> None:
            await asyncio.sleep(0)

        await main_module._await_shutdown_step("fast-ok", ok_step(), timeout_s=0.2)
        assert not caplog.records

        cancelled_task = asyncio.create_task(asyncio.sleep(10), name="clean-cancel")
        await asyncio.sleep(0)
        cancelled_task.cancel()
        await main_module._await_shutdown_step("clean-cancel", cancelled_task, timeout_s=0.2)
        assert not caplog.records

        async def stuck_step() -> None:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await asyncio.sleep(10)

        t0 = time.monotonic()
        await main_module._await_shutdown_step("stuck-cleanup", stuck_step(), timeout_s=0.05)
        elapsed = time.monotonic() - t0

        async def fail_step() -> None:
            nonlocal ran_after
            ran_after = True
            raise RuntimeError("boom")

        await main_module._await_shutdown_step("failing-cleanup", fail_step(), timeout_s=0.2)
        assert ran_after
        return elapsed

    elapsed = asyncio.run(exercise())
    assert elapsed < 0.5
    assert "Timed out waiting for shutdown step stuck-cleanup" in caplog.text
    assert "Shutdown step failing-cleanup failed: boom" in caplog.text


def test_shutdown_aware_server_warns_only_when_slow(monkeypatch, caplog):
    import logging

    import uvicorn

    caplog.set_level(logging.WARNING, logger=main_module.__name__)
    delay_s = 0.0

    class FakeConfig:
        def __init__(self, app, **kwargs):  # noqa: ANN001
            self.app = app
            self.kwargs = kwargs

    class FakeServer:
        def __init__(self, config):  # noqa: ANN001
            self.config = config
            self.started = True

        def run(self):
            asyncio.run(self.shutdown())

        async def shutdown(self, sockets=None):  # noqa: ANN001
            if delay_s:
                await asyncio.sleep(delay_s)

    monkeypatch.setattr(uvicorn, "Config", FakeConfig)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(remote, "_prepare_remote_polls_for_server_start", lambda: None)
    monkeypatch.setattr(remote, "_interrupt_remote_polls_for_shutdown", lambda: 0)
    monkeypatch.setattr(remote, "remote_manager", lambda: SimpleNamespace(flush_registry=lambda: None))
    monkeypatch.setattr(main_module, "_SLOW_SHUTDOWN_WARN_S", 0.03)

    main_module._run_uvicorn("app", _settings())
    assert not caplog.records

    delay_s = 0.06
    main_module._run_uvicorn("app", _settings())
    assert "Slow controller shutdown:" in caplog.text
    assert "server_shutdown=" in caplog.text


def test_lifespan_shutdown_bounds_stuck_mcp_refresh(tmp_path, monkeypatch, caplog):
    import logging
    import time

    from starlette.applications import Starlette

    import local_shell_mcp.dynamic_mcp as dynamic_mcp

    caplog.set_level(logging.WARNING, logger=main_module.__name__)
    monkeypatch.setattr(main_module, "_SHUTDOWN_STEP_TIMEOUT_S", 0.05)
    monkeypatch.setattr(
        settings_module,
        "get_settings",
        lambda: _settings(
            ui_enabled=False,
            live_workspace_enabled=False,
            state_backend="sqlite",
            state_dir=str(tmp_path),
            max_timeout_s=5,
        ),
    )

    async def stuck_refresh(self):  # noqa: ANN001
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(10)

    monkeypatch.setattr(dynamic_mcp.DynamicMCPManager, "serve_refresh", stuck_refresh)

    async def run_lifespan() -> float:
        app = main_module._with_oauth_routes(Starlette())
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0)
            t0 = time.monotonic()
        return time.monotonic() - t0

    elapsed = asyncio.run(run_lifespan())
    assert elapsed < 0.5
    assert "Timed out waiting for shutdown step dynamic-mcp-discovery" in caplog.text


def test_main_subcommands_and_version(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(jobs, "run_job_runner_cli", lambda argv: calls.append(("job", argv)))
    monkeypatch.setattr(remote_worker_cli, "run_worker_cli", lambda argv: calls.append(("worker", argv)))
    monkeypatch.setattr(human_ui, "run_tui_cli", lambda argv: calls.append(("tui", argv)))
    monkeypatch.setattr(cli_call, "run_call_cli", lambda argv: calls.append(("call", argv)))
    monkeypatch.setattr(version, "format_version_info", lambda: "version-info")

    main_module.main(["job-runner", "a"])
    main_module.main(["worker", "b"])
    main_module.main(["tui", "c"])
    main_module.main(["call", "run_shell", "--json", "{}"])
    main_module.main(["version"])
    main_module.main(["--version"])
    main_module.main(["-V"])

    assert calls == [
        ("job", ["a"]),
        ("worker", ["b"]),
        ("tui", ["c"]),
        ("call", ["run_shell", "--json", "{}"]),
    ]
    assert capsys.readouterr().out.splitlines() == [
        "version-info",
        local_shell_mcp.__version__,
        local_shell_mcp.__version__,
    ]


def test_main_internal_gui_capture_helper(tmp_path, monkeypatch):
    import local_shell_mcp.gui.windows as windows

    calls = []
    destination = tmp_path / "capture.png"
    monkeypatch.setattr(
        windows,
        "_capture_window_image_native",
        lambda hwnd, path: calls.append((hwnd, path)),
    )

    main_module.main(["_gui-capture-window", "123", str(destination)])

    assert calls == [(123, destination)]
    with pytest.raises(SystemExit, match="requires HWND and destination"):
        main_module.main(["_gui-capture-window", "123"])
    monkeypatch.setattr(windows, "_write_capture_rgb", lambda hwnd: calls.append(("rgb", hwnd)))
    main_module.main(["_gui-capture-window", "123", "--stdout-rgb"])
    assert calls[-1] == ("rgb", 123)


def test_main_modes_config_and_errors(tmp_path, monkeypatch):
    # main() writes these through os.environ, so adopt them into monkeypatch.
    # Otherwise LOCAL_SHELL_MCP_CONFIG leaks to every later test and points at
    # this test's deleted tmp_path, breaking unrelated suites.
    for name in ("LOCAL_SHELL_MCP_CONFIG", "LOCAL_SHELL_MCP_MODE",
                 "LOCAL_SHELL_MCP_REMOTE_ENABLED"):
        monkeypatch.setenv(name, os.environ.get(name, ""))
        monkeypatch.delenv(name, raising=False)
    calls = []
    monkeypatch.setattr(main_module, "run_http", lambda: calls.append("http"))
    monkeypatch.setattr(main_module, "run_mcp", lambda: calls.append("mcp"))

    config = tmp_path / "config.yaml"
    config.write_text("mode: http\n", encoding="utf-8")

    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(mode="http"))
    main_module.main(["--config", str(config), "--mode", "http", "--no-remote"])
    assert calls == ["http"]
    assert main_module.os.environ["LOCAL_SHELL_MCP_CONFIG"] == str(config)
    assert main_module.os.environ["LOCAL_SHELL_MCP_MODE"] == "http"
    assert main_module.os.environ["LOCAL_SHELL_MCP_REMOTE_ENABLED"] == "false"

    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(mode="mcp"))
    main_module.main(["--remote"])
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(mode="stdio"))
    main_module.main([])
    assert calls[-2:] == ["mcp", "mcp"]
    assert main_module.os.environ["LOCAL_SHELL_MCP_REMOTE_ENABLED"] == "true"

    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(mode="both"))
    with pytest.raises(SystemExit, match="mode=both"):
        main_module.main([])
    monkeypatch.setattr(settings_module, "get_settings", lambda: _settings(mode="invalid"))
    with pytest.raises(SystemExit, match="Unsupported mode"):
        main_module.main([])
