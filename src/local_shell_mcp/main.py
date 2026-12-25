from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
import time

# Long-lived MCP connections must not prevent process supervisors from observing exit.
_GRACEFUL_SHUTDOWN_TIMEOUT_S = 10
_REMOTE_STATE_FLUSH_TIMEOUT_S = 1.0
_SHUTDOWN_STEP_TIMEOUT_S = 3.0
_SLOW_SHUTDOWN_WARN_S = 3.0
_LOG_LEVEL_ENV = "LOCAL_SHELL_MCP_LOG_LEVEL"
_DEFAULT_LOG_LEVEL = "WARNING"
_LOG_LEVELS = {
    "CRITICAL": logging.CRITICAL,
    "ERROR": logging.ERROR,
    "WARNING": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
}


def _log_level_name(value: str | None = None) -> str:
    raw = os.getenv(_LOG_LEVEL_ENV, _DEFAULT_LOG_LEVEL) if value is None else value
    name = str(raw).strip().upper()
    if name not in _LOG_LEVELS:
        choices = ", ".join(_LOG_LEVELS)
        raise ValueError(f"{_LOG_LEVEL_ENV} must be one of: {choices}")
    return name


def _configure_logging() -> str:
    name = _log_level_name()
    level = _LOG_LEVELS[name]
    logging.basicConfig(level=level)
    logging.getLogger().setLevel(level)
    return name


async def _await_shutdown_step(
    name: str,
    awaitable,  # noqa: ANN001
    timeout_s: float | None = None,
) -> None:
    timeout = _SHUTDOWN_STEP_TIMEOUT_S if timeout_s is None else max(0.0, timeout_s)
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        task.cancel()
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        logging.getLogger(__name__).warning(
            "Timed out waiting for shutdown step %s after %.2fs", name, timeout
        )
        return
    try:
        task.result()
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logging.getLogger(__name__).warning("Shutdown step %s failed: %s", name, exc)


async def _flush_remote_state_for_shutdown(manager, timeout_s: float | None = None) -> None:  # noqa: ANN001
    timeout = _REMOTE_STATE_FLUSH_TIMEOUT_S if timeout_s is None else max(0.0, timeout_s)
    finished = threading.Event()
    logger = logging.getLogger(__name__)

    def flush() -> None:
        try:
            manager.flush_registry()
        except Exception:
            logger.exception("Failed to persist remote worker state during controller shutdown")
        finally:
            finished.set()

    threading.Thread(
        target=flush,
        name="lsm-remote-state-flush",
        daemon=True,
    ).start()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not finished.is_set():
        remaining = deadline - loop.time()
        if remaining <= 0:
            logger.warning("Timed out persisting remote worker state during controller shutdown")
            return
        await asyncio.sleep(min(0.01, remaining))


def _run_uvicorn(app, settings) -> None:  # noqa: ANN001
    from contextlib import suppress

    import uvicorn
    from uvicorn.main import STARTUP_FAILURE

    from .remote import (
        _interrupt_remote_polls_for_shutdown,
        _prepare_remote_polls_for_server_start,
        remote_manager,
    )

    class ShutdownAwareServer(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:  # noqa: ANN001
            started = time.monotonic()
            _interrupt_remote_polls_for_shutdown()
            t_polls = time.monotonic()
            await super().shutdown(sockets=sockets)
            t_server = time.monotonic()
            await _flush_remote_state_for_shutdown(remote_manager())
            t_flush = time.monotonic()
            total = t_flush - started
            if total > _SLOW_SHUTDOWN_WARN_S:
                logging.getLogger(__name__).warning(
                    "Slow controller shutdown: total=%.2fs "
                    "(interrupt_polls=%.2fs, server_shutdown=%.2fs, flush_remote=%.2fs)",
                    total,
                    t_polls - started,
                    t_server - t_polls,
                    t_flush - t_server,
                )

    config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        forwarded_allow_ips=settings.forwarded_allow_ips,
        timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_TIMEOUT_S,
        log_level=_log_level_name().lower(),
    )
    from . import controller_restart

    server = ShutdownAwareServer(config=config)
    controller_restart.set_active_server(server)
    _prepare_remote_polls_for_server_start()
    try:
        with suppress(KeyboardInterrupt):  # pragma: full coverage
            server.run()
        if not server.started:
            raise SystemExit(STARTUP_FAILURE)
    finally:
        controller_restart.clear_active_server()
    if controller_restart.restart_requested():
        os.execv(sys.executable, [sys.executable, *getattr(sys, "orig_argv", sys.argv)[1:]])


def _with_oauth_routes(inner_app):  # noqa: ANN001
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Mount, Route

    from .downloads import download_routes
    from .human_ui import ui_routes
    from .live_channel_routes import live_channel_routes
    from .oauth import (
        oauth_authorize_get,
        oauth_authorize_post,
        oauth_protected_resource,
        oauth_register,
        oauth_revoke,
        oauth_server_metadata,
        oauth_token,
    )
    from .remote_worker_routes import remote_routes
    from .settings import get_settings

    @asynccontextmanager
    async def lifespan(app):  # noqa: ANN001
        from .settings import get_settings

        current = get_settings()
        enabled = current.ui_enabled and current.state_backend == "sqlite"
        if enabled:
            # A crash can leave an old generation marked as running. Replay
            # final 'interrupted' events before admitting new chat requests.
            from .webui.event_triggers import active_event_generations, start_event_worker
            from .webui.generation_routes import _generation_store
            from .webui.providers import stream_model, stream_model_with_tools
            from .webui.subagent_task_host import active_child_generations, recover_subagent_tasks

            generation_store = _generation_store()
            # Perform the one-time legacy database compaction before starting
            # actors or exposing the Controller to incoming requests.
            from .webui.checkpoints import migrate_legacy_checkpoint_database

            await asyncio.to_thread(migrate_legacy_checkpoint_database, generation_store.database)
            from .webui.background_tools import recover_background_tools

            # Ordinary tool executions may have irreversible effects. An
            # expired Controller ownership lease is outcome-uncertain; never
            # silently invoke the same native tool twice after a restart.
            recover_background_tools(generation_store.database)
            from .webui.generation_actor_lease import active_run_ids, resumable_run_ids

            children = active_child_generations(generation_store.database) | active_event_generations(generation_store.database)
            # A second healthy Controller may own the other live runs. Never
            # rewrite its pending action or terminate it on startup.
            live = children | active_run_ids(generation_store.database)
            generation_store.recover_claimed_resumes(live)
            # A crashed Controller cannot transfer its prior OAuth grant.
            # Keep checkpointed sessions recoverable, but do not execute tools
            # until an authenticated browser SSE/resume request re-attaches.
            recoverable = resumable_run_ids(generation_store.database, excludes=live)
            from .webui.schedule_routes import unstarted_schedule_generations

            # A committed schedule generation without an actor lease has not
            # reached execution. Preserve it for the scheduled worker to
            # retry using its original idempotency key, not a new generation.
            generation_store.recover_orphans(
                live | recoverable | unstarted_schedule_generations(generation_store.database))
            await recover_subagent_tasks(
                generation_store.database,
                stream_tools=stream_model_with_tools, stream_text=stream_model,
            )
            await start_event_worker(generation_store.database)
            from .webui.schedule_routes import start_schedule_worker

            await start_schedule_worker(generation_store.database)
            from .webui.attachments import recover_attachment_deletions

            recover_attachment_deletions()
        recovery_task = None
        generation_retention_task = None
        checkpoint_task = None
        durable_state_task = None
        if enabled:
            from .webui.durable_tasks import serve

            recovery_task = asyncio.create_task(serve(), name="agent-durable-task-recovery")
            from .webui.generation_event_retention import serve_generation_event_retention

            generation_retention_task = asyncio.create_task(
                serve_generation_event_retention(generation_store.database),
                name="generation-event-retention",
            )
            from .webui.checkpoints import serve_checkpoint_maintenance

            checkpoint_task = asyncio.create_task(serve_checkpoint_maintenance(generation_store.database),
                                                  name="agent-checkpoint-maintenance")
            from .webui.durable_state_reclaim import serve_durable_state_reclaim

            durable_state_task = asyncio.create_task(
                serve_durable_state_reclaim(generation_store.database),
                name="durable-state-reclaim",
            )
        async with inner_app.router.lifespan_context(inner_app):
            from .dynamic_mcp import DynamicMCPManager

            mcp_refresh_task = asyncio.create_task(
                DynamicMCPManager(current.state_dir, max_timeout_s=current.max_timeout_s).serve_refresh(),
                name="dynamic-mcp-discovery",
            )
            model_refresh_task = None
            plugin_refresh_task = None
            if enabled:
                from .webui.model_discovery import serve_model_refresh
                from .webui.provider_plugins.accounts import serve_plugin_account_refresh
                from .webui.provider_plugins.packages import cleanup

                cleanup()

                model_refresh_task = asyncio.create_task(
                    serve_model_refresh(generation_store.database), name="model-catalog-refresh")
                plugin_refresh_task = asyncio.create_task(
                    serve_plugin_account_refresh(generation_store.database), name="provider-credential-refresh")
            try:
                yield
            finally:
                refresh_tasks = [
                    t
                    for t in (model_refresh_task, plugin_refresh_task, mcp_refresh_task)
                    if t is not None
                ]
                for task in refresh_tasks:
                    task.cancel()
                for task in refresh_tasks:
                    await _await_shutdown_step(task.get_name(), task)
                if enabled:
                    from .webui.background_tools import shutdown_background_tools
                    from .webui.event_triggers import shutdown_event_workers
                    from .webui.generation_routes import shutdown_generations
                    from .webui.provider_plugins.flows import shutdown as shutdown_plugin_flows
                    from .webui.schedule_routes import shutdown_schedule_worker

                    for step_name, step_fn in (
                        ("shutdown_background_tools", shutdown_background_tools),
                        ("shutdown_event_workers", shutdown_event_workers),
                        ("shutdown_schedule_worker", shutdown_schedule_worker),
                        ("shutdown_generations", shutdown_generations),
                        ("shutdown_plugin_flows", shutdown_plugin_flows),
                    ):
                        await _await_shutdown_step(step_name, step_fn())
                    # A lease a dying actor could not release would otherwise
                    # stay valid for the whole renewal window and make its
                    # conversation look stuck. Release only this process's
                    # rows; a concurrent healthy Controller keeps its own.
                    from .webui.generation_actor_lease import release_run_leases

                    await _await_shutdown_step(
                        "release_run_leases",
                        asyncio.to_thread(release_run_leases, generation_store.database),
                    )
                from .jobs import active_job_session_ids
                from .remote_transfer import shutdown_transfer_tickets
                from .shell_ops import (
                    GRACEFUL_TERMINATION_TIMEOUT_S,
                    KILL_TERMINATION_TIMEOUT_S,
                    shutdown_native_shells,
                )

                # Stopping a native shell may take its full SIGTERM grace plus the
                # SIGKILL wait; job runners hosted in native shells survive a
                # controller restart like tmux-hosted ones do.
                await _await_shutdown_step(
                    "shutdown_native_shells",
                    shutdown_native_shells(keep=active_job_session_ids()),
                    timeout_s=GRACEFUL_TERMINATION_TIMEOUT_S + KILL_TERMINATION_TIMEOUT_S + 1.0,
                )
                await _await_shutdown_step(
                    "shutdown_transfer_tickets",
                    asyncio.to_thread(shutdown_transfer_tickets),
                )
                tail_tasks = [
                    t
                    for t in (generation_retention_task, checkpoint_task, durable_state_task, recovery_task)
                    if t is not None
                ]
                for task in tail_tasks:
                    task.cancel()
                for task in tail_tasks:
                    await _await_shutdown_step(task.get_name(), task)

    routes = [
        Route("/healthz", lambda request: JSONResponse({"ok": True}), methods=["GET"]),
        Route("/readyz", lambda request: JSONResponse({"ok": True}), methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", oauth_protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", oauth_server_metadata, methods=["GET"]),
        Route("/.well-known/openid-configuration", oauth_server_metadata, methods=["GET"]),
        Route("/oauth/register", oauth_register, methods=["POST"]),
        Route("/oauth/authorize", oauth_authorize_get, methods=["GET"]),
        Route("/oauth/authorize", oauth_authorize_post, methods=["POST"]),
        Route("/oauth/token", oauth_token, methods=["POST"]),
        Route("/oauth/revoke", oauth_revoke, methods=["POST"]),
        Route("/.well-known/oauth-protected-resource/mcp", oauth_protected_resource, methods=["GET"]),
        # Clients that insert /.well-known/ after the resource path probe these.
        Route("/mcp/.well-known/oauth-protected-resource", oauth_protected_resource, methods=["GET"]),
        Route("/mcp/.well-known/oauth-authorization-server", oauth_server_metadata, methods=["GET"]),
        Mount("/", app=inner_app),
    ]
    settings = get_settings()
    routes[2:2] = download_routes()
    if settings.ui_enabled and settings.live_workspace_enabled:
        routes[2:2] = live_channel_routes()
    if settings.ui_enabled:
        routes[2:2] = ui_routes()
        if settings.state_backend == "sqlite":
            from .webui.agent_routes import agent_routes
            from .webui.auth import auth_routes
            from .webui.config_routes import config_routes
            from .webui.controller_routes import controller_routes
            from .webui.conversation_routes import conversation_routes
            from .webui.event_trigger_routes import event_trigger_routes
            from .webui.generation_routes import generation_routes
            from .webui.memory_routes import memory_routes
            from .webui.message_bookmark_routes import message_bookmark_routes
            from .webui.misc_routes import misc_routes
            from .webui.routes import webui_routes
            from .webui.schedule_routes import schedule_routes
            from .webui.skill_routes import skill_routes
            from .webui.skill_tree_routes import skill_tree_routes
            from .webui.tag_routes import tag_routes

            routes[2:2] = webui_routes()
            routes[2:2] = auth_routes()
            routes[2:2] = config_routes()
            routes[2:2] = conversation_routes()
            routes[2:2] = agent_routes()
            routes[2:2] = generation_routes()
            routes[2:2] = event_trigger_routes()
            routes[2:2] = misc_routes()
            routes[2:2] = memory_routes()
            routes[2:2] = [*tag_routes(), *message_bookmark_routes()]
            routes[2:2] = skill_routes()
            routes[2:2] = skill_tree_routes()
            routes[2:2] = schedule_routes()
            routes[2:2] = controller_routes()
    if settings.remote_enabled:
        routes[2:2] = remote_routes()
    if settings.ui_enabled and settings.state_backend == "sqlite":
        from .webui.frontend import frontend_routes

        routes[-1:-1] = frontend_routes()
    return Starlette(
        routes=routes,
        lifespan=lifespan,
    )


def _build_mcp_http_app(mcp):  # noqa: ANN001
    from .auth import (
        AuthMiddleware,
        EmbeddedUiCorsMiddleware,
        McpSessionLimitMiddleware,
        RequestBodyLimitMiddleware,
    )
    from .settings import get_settings

    settings = get_settings()
    inner = mcp.streamable_http_app()
    session_manager = getattr(mcp, "_session_manager", None)
    if session_manager is not None and hasattr(session_manager, "session_idle_timeout"):
        session_manager.session_idle_timeout = max(1, settings.mcp_session_idle_timeout_s)

    app = _with_oauth_routes(inner)
    if session_manager is not None:
        app.add_middleware(
            McpSessionLimitMiddleware,
            session_manager=session_manager,
        )
    if settings.auth_mode != "none":
        app.add_middleware(AuthMiddleware)
    app.add_middleware(RequestBodyLimitMiddleware)
    # Must be outermost so browser preflights from the MCP App sandbox do not
    # reach OAuth middleware. Actual API requests still require bearer auth.
    app.add_middleware(EmbeddedUiCorsMiddleware)
    return app


def run_mcp() -> None:
    from .deprecated_tools import install_deprecated_tool_tombstones

    install_deprecated_tool_tombstones()

    from .settings import get_settings, validate_public_oauth_configuration
    from .tools import build_mcp

    settings = get_settings()
    validate_public_oauth_configuration(settings)
    mcp = build_mcp()

    if settings.mode == "stdio":
        mcp.run(transport="stdio")
        return

    if hasattr(mcp, "streamable_http_app"):
        _run_uvicorn(_build_mcp_http_app(mcp), settings)
        return
    if hasattr(mcp, "sse_app"):
        from .auth import AuthMiddleware, RequestBodyLimitMiddleware

        app = _with_oauth_routes(mcp.sse_app())
        if settings.auth_mode != "none":
            app.add_middleware(AuthMiddleware)
        app.add_middleware(RequestBodyLimitMiddleware)
        _run_uvicorn(app, settings)
        return

    try:
        mcp.run(transport="streamable-http")
    except TypeError:
        mcp.run(transport="sse")


def run_http() -> None:
    from .http_app import build_http_app
    from .settings import get_settings, validate_public_oauth_configuration

    settings = get_settings()
    validate_public_oauth_configuration(settings)
    app = build_http_app()
    _run_uvicorn(app, settings)


def main(argv: list[str] | None = None) -> None:
    _configure_logging()
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] == "_gui-capture-window":
        if len(argv) != 3:
            raise SystemExit("_gui-capture-window requires HWND and destination")
        from pathlib import Path

        from .gui.windows import _capture_window_image_native

        if argv[2] == "--stdout-rgb":
            from .gui.windows import _write_capture_rgb

            _write_capture_rgb(int(argv[1]))
        else:
            _capture_window_image_native(int(argv[1]), Path(argv[2]))
        return
    if argv and argv[0] == "job-runner":
        from .job_runner_entry import run_job_runner

        run_job_runner(argv[1:])
        return
    if argv and argv[0] == "worker":
        from .remote_worker_cli import run_worker_cli

        run_worker_cli(argv[1:])
        return
    if argv and argv[0] == "version":
        from .version import format_version_info

        print(format_version_info())
        return
    if argv and argv[0] == "tui":
        from .human_ui import run_tui_cli

        run_tui_cli(argv[1:])
        return
    if argv and argv[0] == "call":
        from .cli_call import run_call_cli

        run_call_cli(argv[1:])
        return
    if argv and argv[0] in {"--version", "-V"}:
        from . import __version__

        print(__version__)
        return

    parser = argparse.ArgumentParser(description="local-shell-mcp")
    parser.add_argument("--mode", choices=["mcp", "http", "stdio"], default=None)
    parser.add_argument("--config", default=None, help="Path to config YAML")
    parser.add_argument(
        "--remote",
        dest="remote",
        action="store_true",
        default=None,
        help="Enable remote worker mode (default)",
    )
    parser.add_argument(
        "--no-remote", dest="remote", action="store_false", help="Disable remote worker mode"
    )
    args = parser.parse_args(argv)
    if args.config:
        os.environ["LOCAL_SHELL_MCP_CONFIG"] = args.config
    if args.mode:
        os.environ["LOCAL_SHELL_MCP_MODE"] = args.mode
    if args.remote is not None:
        os.environ["LOCAL_SHELL_MCP_REMOTE_ENABLED"] = "true" if args.remote else "false"

    from .settings import get_settings

    settings = get_settings()
    if settings.mode == "http":
        run_http()
    elif settings.mode in {"mcp", "stdio"}:
        run_mcp()
    elif settings.mode == "both":
        raise SystemExit("mode=both is reserved; run separate mcp/http processes for now")
    else:
        raise SystemExit(f"Unsupported mode: {settings.mode}")


if __name__ == "__main__":
    main(sys.argv[1:])
