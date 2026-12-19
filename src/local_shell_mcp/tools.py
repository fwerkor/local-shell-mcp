from __future__ import annotations

import asyncio
import base64
import inspect
import ipaddress
import json
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, Icon, ImageContent, TextContent, ToolAnnotations
from pathspec.gitignore import GitIgnoreSpec
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from pydantic.json_schema import SkipJsonSchema

from . import __version__
from .audit import audit, audit_call_context, audit_result_ok
from .auth import current_principal, principal_scopes, require_current_scopes
from .browser_sessions import get_browser_session_manager
from .command_preflight import CommandPreflightDecision, preflight_command
from .deprecated_tools import DeprecatedToolFastMCP as FastMCP
from .downloads import create_share_link, list_share_links, revoke_share_link
from .dynamic_mcp import DynamicMCPManager
from .errors import tool_exception_payload
from .fs_ops import (
    delete_path,
    edit_text,
    glob_paths,
    list_dir,
    prune_temp_dir,
    read_text,
    read_texts,
    refresh_temp_file_lease,
    relative_display,
    release_temp_file_lease,
    resolve_path,
    temp_dir,
    write_content,
    write_text,
)
from .gui import get_gui_manager
from .gui.base import GUI_MAX_KEY_PARTS, GUI_MAX_KEYS_BYTES, GUI_MAX_TEXT_BYTES
from .gui.delta import GuiElementDeltaCache
from .gui.limits import (
    GUI_MAX_ELEMENTS_TOTAL_BYTES,
    bounded_element,
    bounded_records,
    bounded_window,
)
from .image_ops import (
    MAX_VIEW_IMAGE_BYTES,
    ImageFile,
    assert_view_image_size,
    detect_image_type,
    read_image,
)
from .jobs import (
    JOB_LIST_DEFAULT_LIMIT,
    ManagedJobContext,
    discard_unreferenced_python_script,
    get_job,
    list_jobs,
    register_managed_job_handler,
    retry_job,
    run_job_with_timeout,
    start_job,
    start_managed_job,
    stop_job,
    tail_job,
    write_durable_python_script,
)
from .live_channel import (
    LIVE_RESOURCE_COMPAT_URIS,
    LIVE_RESOURCE_MIME,
    LIVE_RESOURCE_TEMPLATE_URI,
    LIVE_RESOURCE_URI,
    LIVE_RESOURCE_VERSIONED_URI,
    get_live_channel_manager,
)
from .models import ToolResult
from .models import ok_result as _ok
from .oauth import ALL_OAUTH_SCOPES
from .patch_ops import git_apply_command, git_apply_prefix, normalize_patch_text
from .playwright_ops import playwright_run_script
from .process_utils import managed_process_kwargs
from .remote import (
    REMOTE_QUEUE_TIMEOUT_S,
    REMOTE_RESULT_GRACE_S,
    REMOTE_WORKER_INTERACTIVE_LANE,
    REMOTE_WORKER_TRANSFER_LANE,
    remote_execution_rpc_timeout_s,
    remote_manager,
)
from .remote_transfer import (
    create_stream_download_ticket,
    create_upload_ticket,
    finalize_upload_ticket,
    get_download_ticket_status,
    get_upload_ticket_status,
    revoke_transfer_ticket,
)
from .result_compaction import compact_native_result
from .search_ops import grep, tree
from .session_runtime import (
    SESSION_IN_FLIGHT_LEASE_S,
    SessionToolLeaseStartPersistenceError,
    get_session_runtime_manager,
)
from .settings import get_settings, safe_settings_dump
from .shell_ops import (
    ENVIRONMENT_PROBE_TIMEOUT_S,
    PUBLIC_RUN_SHELL_DEFAULT_TIMEOUT_S,
    PUBLIC_RUN_SHELL_TIMEOUT_CAP_S,
    PUBLIC_TOOL_WATCHDOG_TIMEOUT_S,
    environment_probe_command,
    kill_shell,
    list_shells,
    public_run_shell,
    public_run_shell_timeout,
    python_script_command,
    quote_shell_argument,
    quote_shell_executable,
    read_shell,
    run_shell,
    send_shell,
    start_shell,
)
from .skill_ops import (
    list_skills,
    load_skill,
    read_skill,
)
from .state_store import get_state_store
from .tmux_helper import persistent_shell_backend_info
from .transfer_ops import (
    DEFAULT_HTTP_TRANSFER_CHUNK_BYTES,
    normalize_http_chunk_size,
    transfer_alloc_temp_path,
    transfer_pack_dir_async,
    transfer_stat,
    transfer_unpack_archive_async,
)
from .version import version_info as get_version_info


class TextEdit(BaseModel):
    """One exact text replacement accepted by the unified edit tool."""

    model_config = ConfigDict(extra="forbid", strict=True)

    old: str = Field(min_length=1)
    new: str
    replace_all: bool = False


class ViewImageResult(BaseModel):
    """Structured metadata accompanying native MCP image content."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    path: str
    machine: str | None = None
    mime_type: str | None = None
    bytes: int | None = None
    message: str = ""
    error_type: str | None = None


class GuiAction(BaseModel):
    """One action against a fresh gui_state observation."""

    model_config = ConfigDict(extra="forbid")

    type: Literal[
        "click",
        "double_click",
        "right_click",
        "move",
        "scroll",
        "drag",
        "type",
        "key",
        "set_value",
        "focus",
    ] | SkipJsonSchema[Literal["invoke", "select", "expand", "collapse", "wait"]]
    element_id: str | None = None
    x: int | None = None
    y: int | None = None
    to_x: int | None = None
    to_y: int | None = None
    delta_x: float | None = None
    delta_y: float | None = None
    amount: int | None = None
    text: str | None = None
    keys: str | list[str] | None = None
    # Keep legacy callers working without advertising fixed delays to models.
    seconds: SkipJsonSchema[float | None] = None

    @model_validator(mode="after")
    def validate_payload_size(self) -> GuiAction:
        if self.element_id is not None and not self.element_id.strip():
            raise ValueError("element_id must not be empty")
        coordinate_actions = {
            "click",
            "double_click",
            "right_click",
            "move",
            "scroll",
            "drag",
        }
        if (
            self.type in coordinate_actions
            and self.element_id is None
            and (self.x is None or self.y is None)
        ):
            raise ValueError(f"{self.type} requires x and y, or an element_id")
        if self.type == "drag" and (self.to_x is None or self.to_y is None):
            raise ValueError("drag requires to_x and to_y")
        if self.type == "type" and self.text is None:
            raise ValueError("type requires text")
        if self.type == "key" and self.keys is None:
            raise ValueError("key requires keys")
        if self.type in {"invoke", "select", "expand", "collapse"}:
            if self.element_id is None:
                raise ValueError(f"{self.type} requires element_id")
            if any(value is not None for value in (self.x, self.y, self.to_x, self.to_y)):
                raise ValueError(f"{self.type} is a semantic-only action and does not accept coordinates")
        if self.type == "set_value":
            if self.element_id is None:
                raise ValueError("set_value requires element_id")
            if self.text is None:
                raise ValueError("set_value requires text")

        if self.text is not None and len(self.text.encode("utf-8")) > GUI_MAX_TEXT_BYTES:
            raise ValueError(f"text may not exceed {GUI_MAX_TEXT_BYTES} UTF-8 bytes")
        if self.keys is not None:
            if isinstance(self.keys, str):
                parts = [
                    part.strip() for part in self.keys.replace("+", " ").split() if part.strip()
                ]
                byte_count = len(self.keys.encode("utf-8"))
            else:
                parts = [str(part).strip() for part in self.keys if str(part).strip()]
                byte_count = sum(len(part.encode("utf-8")) for part in parts)
            if not parts:
                raise ValueError("keys must contain at least one key")
            if len(parts) > GUI_MAX_KEY_PARTS:
                raise ValueError(f"keys may contain at most {GUI_MAX_KEY_PARTS} parts")
            if byte_count > GUI_MAX_KEYS_BYTES:
                raise ValueError(f"keys may not exceed {GUI_MAX_KEYS_BYTES} UTF-8 bytes")
        return self


class GuiStateResult(BaseModel):
    """Structured GUI observation accompanying optional native image content."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    machine: str | None = None
    backend: str | None = None
    state_id: str | None = None
    state_ttl_s: float | None = None
    window: dict[str, Any] | None = None
    elements: list[dict[str, Any]] = Field(default_factory=list)
    element_delta: dict[str, Any] | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)
    screenshot: bool = False
    mime_type: str | None = None
    bytes: int | None = None
    message: str = ""
    error_type: str | None = None


class LiveChannelResult(BaseModel):
    """Model-visible state returned when the interactive workspace is opened."""

    model_config = ConfigDict(extra="forbid")

    ok: bool = True
    live_id: str
    session_id: str | None = None
    api_base: str
    ui_path: str
    machine: str
    cwd: str
    message: str = "Live workspace ready"


def _error_call_result(data: dict[str, Any], message: str) -> CallToolResult:
    structured = {"ok": False, "message": message, "data": data}
    return CallToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(structured, ensure_ascii=False, indent=2),
            )
        ],
        structuredContent=structured,
        isError=True,
    )


def _handled_error(exc: Exception) -> CallToolResult:
    audit("tool_error", error=repr(exc))
    data, message = tool_exception_payload(exc)
    return _error_call_result(data, message)


def _sync(coro):  # noqa: ANN001
    return asyncio.get_event_loop().run_until_complete(coro)


async def _tool_call(operation, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
    try:
        result = operation(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return _ok(result)
    except Exception as exc:
        return _handled_error(exc)


def _assert_text_input_size(label: str, text: str, limit: int | None = None) -> None:
    settings = get_settings()
    max_bytes = limit or settings.max_file_write_bytes
    size = len(text.encode("utf-8"))
    if size > max_bytes:
        raise ValueError(f"Refusing {label} of {size} bytes; max is {max_bytes}")


async def _apply_patch_text(patch: str, cwd: str = ".") -> dict:
    _assert_text_input_size("patch", patch)
    normalized_patch = await asyncio.to_thread(normalize_patch_text, patch, cwd)
    await asyncio.to_thread(prune_temp_dir)
    patch_path = temp_dir() / f"patch-{uuid.uuid4().hex}.diff"
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(patch_path.write_bytes, normalized_patch.encode("utf-8"))
    quoted = quote_shell_argument(str(patch_path))
    git_bin = get_settings().git_bin
    git = quote_shell_executable(git_bin)
    prefix = await asyncio.to_thread(git_apply_prefix, git_bin, cwd)
    quoted_prefix = quote_shell_argument(prefix) if prefix else None
    check_result = await run_shell(
        git_apply_command(git, quoted, quoted_prefix, check=True),
        cwd=cwd,
        timeout_s=60,
        max_output_bytes=500_000,
    )
    if check_result.exit_code != 0 or check_result.timed_out:
        return {**check_result.model_dump(), "patch_path": relative_display(patch_path)}

    result = await run_shell(
        git_apply_command(git, quoted, quoted_prefix),
        cwd=cwd,
        timeout_s=60,
        max_output_bytes=500_000,
    )
    return {**result.model_dump(), "patch_path": relative_display(patch_path)}


async def _run_python(
    code: str, cwd: str = ".", timeout_s: int = 60, persist_on_timeout: bool = False,
    idempotency_key: str | None = None,
) -> dict:
    _assert_text_input_size("Python script", code)
    if persist_on_timeout:
        public_run_shell_timeout(timeout_s)
        resolve_path(cwd, must_exist=True)
        path = await asyncio.to_thread(write_durable_python_script, code, idempotency_key)
    else:
        await asyncio.to_thread(prune_temp_dir)
        path = temp_dir() / f"script-{uuid.uuid4().hex}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_text, code, encoding="utf-8")
    command = python_script_command(path)
    if persist_on_timeout:
        try:
            result = await run_job_with_timeout(command, cwd, timeout_s, 1_000_000, script_path=path,
                                                idempotency_key=idempotency_key)
        except BaseException:
            with suppress(Exception):
                await asyncio.to_thread(discard_unreferenced_python_script, path)
            raise
    else:
        result = (
            await run_shell(
                command,
                cwd=cwd,
                timeout_s=public_run_shell_timeout(timeout_s),
                max_output_bytes=1_000_000,
            )
        ).model_dump()
    return {**result, "script_path": relative_display(path)}


SECRET_PATTERNS = {
    "github_token": r"gh[pousr]_[A-Za-z0-9_]{36,}",
    "aws_access_key": r"AKIA[0-9A-Z]{16}",
    "private_key": r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----",
    "generic_assignment": r"(?i)(token|secret|password|passwd|api_key|apikey)\s*[:=]\s*['\"][^'\"]{8,}['\"]",
}


def _oauth_security_scheme(scopes: list[str] | tuple[str, ...]) -> dict[str, Any]:
    return {"type": "oauth2", "scopes": list(ALL_OAUTH_SCOPES)}


NOAUTH_SECURITY_SCHEMES = [{"type": "noauth"}]
PUBLIC_TOOL_TIMEOUT_S = PUBLIC_TOOL_WATCHDOG_TIMEOUT_S
MCP_BASE_INSTRUCTIONS = (
    "Skills: skill_list -> skill_load -> skill_read as needed. External MCP: "
    "mcp_tool_search -> mcp_tool_inspect -> mcp_tool_call."
)
LOGICAL_SESSION_MCP_INSTRUCTIONS = (
    "For substantive tool work, use one durable Logical Session. Start with "
    "session_manage(action='start'); resume only an id from this conversation or user; never infer elsewhere. "
    "Ordinary tools use logical_session_id; explicit-session tools use session_id. State the id after start/resume, "
    "at checkpoints, and before ending. Persist progress via session_manage(action='report'). "
)
MCP_INSTRUCTIONS = LOGICAL_SESSION_MCP_INSTRUCTIONS + MCP_BASE_INSTRUCTIONS

LOGICAL_SESSION_ARGUMENT_DESCRIPTION = (
    "Logical Session for this tool call. Pass the session_id returned by session_manage while working in that "
    "task. Use null only when no Logical Session is active. This is the same durable session_id used by "
    "session_manage."
)


class PublicToolTimeoutError(TimeoutError):
    pass


NON_CANCELLABLE_TOOL_NAMES = frozenset(
    {
        "link_create",
        "link_revoke",
        "image_view",
        "gui_action",
        "file_write",
        "file_edit",
        "file_delete",
        "file_patch",
        "remote_transfer",
        "mcp_tool_call",
        "shell_start",
        "shell_send",
        "shell_stop",
        "job_start",
        "job_stop",
        "job_retry",
    }
)

PUBLIC_TOOL_TIMEOUT_OVERRIDES_S: dict[str, float] = {
    "workspace_open": 90.0,
    "open_live_workspace": 90.0,
    "live_workspace_reconnect": 90.0,
    "environment_get": 90.0,
    "skill_list": 30.0,
    "skill_load": 45.0,
    "skill_read": 45.0,
    "shell_read": 60.0,
    "shell_list": 30.0,
    "job_list": 60.0,
    "job_get": 60.0,
    "job_tail": 60.0,
    "file_list": 60.0,
    "file_tree": 90.0,
    "file_glob": 90.0,
    "file_grep": 120.0,
    "file_read": 120.0,
    "image_view": 90.0,
    "link_list": 60.0,
    "secret_scan": 300.0,
    "session_manage": 60.0,
    "plan_manage": 60.0,
    "mcp_manage": 60.0,
    "mcp_tool_search": 60.0,
    "mcp_tool_inspect": 60.0,
    "audit_tail": 60.0,
    "remote_manage": 90.0,
}


REMOTE_MACHINE_ARGUMENTS = frozenset({"machine", "source_machine", "destination_machine"})


def _public_tool_timeout_s(tool_name: str, arguments: dict[str, Any]) -> float | None:
    """Return a watchdog budget derived from the public tool and its execution limit."""
    if tool_name in NON_CANCELLABLE_TOOL_NAMES:
        return None
    if tool_name in {"run_shell", "run_python"} and arguments.get("persist_on_timeout") is True:
        return None
    if tool_name in {"run_shell", "run_python"}:
        try:
            execution_s = public_run_shell_timeout(arguments.get("timeout_s"))
        except ValueError:
            return float(PUBLIC_RUN_SHELL_TIMEOUT_CAP_S + 15)
        return (
            remote_execution_rpc_timeout_s(execution_s)
            if arguments.get("machine")
            else execution_s + 15.0
        )
    if tool_name == "browser_run_script":
        execution_s = public_run_shell_timeout(arguments.get("timeout_s") or 60)
        return (
            remote_execution_rpc_timeout_s(execution_s)
            if arguments.get("machine")
            else execution_s + 15.0
        )
    if tool_name.startswith("browser_"):
        return 300.0
    if arguments.get("machine"):
        return 120.0
    return float(PUBLIC_TOOL_TIMEOUT_OVERRIDES_S.get(tool_name, PUBLIC_TOOL_TIMEOUT_S))


async def _await_tool_watchdog(awaitable: Awaitable[Any], tool_name: str, timeout_s: float) -> Any:
    task = asyncio.create_task(awaitable)
    try:
        await asyncio.wait({task}, timeout=max(0.1, timeout_s))
        if task.done():
            return task.result()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise PublicToolTimeoutError(
            f"{tool_name} exceeded {timeout_s:g} second public tool timeout"
        )
    except BaseException:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise


def _security_meta(schemes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"securitySchemes": schemes}


def _oauth_meta(scopes: list[str]) -> dict[str, Any]:
    if get_settings().auth_mode == "none":
        return _security_meta([*NOAUTH_SECURITY_SCHEMES])
    return _security_meta([_oauth_security_scheme(scopes)])


def _live_workspace_api_base() -> str:
    settings = get_settings()
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    host = settings.host
    if host in {"0.0.0.0", "::", "[::]"}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{settings.port}"


def _live_workspace_resource_meta() -> dict[str, Any]:
    parsed = urlparse(_live_workspace_api_base())
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    websocket_origin = ""
    if origin:
        websocket_scheme = "wss" if parsed.scheme == "https" else "ws"
        websocket_origin = f"{websocket_scheme}://{parsed.netloc}"
    connect_domains = [value for value in (origin, websocket_origin) if value]
    return {
        "ui": {
            "domain": origin,
            "csp": {"connectDomains": connect_domains},
            "permissions": {"clipboardWrite": {}},
            "prefersBorder": False,
        },
        "openai/widgetDescription": (
            "A live local-shell-mcp execution workspace with activity, terminal, files, "
            "diffs, jobs, remotes, audit, and shared human/agent interaction."
        ),
        "openai/widgetDomain": origin,
        "openai/widgetPrefersBorder": False,
    }


def _live_workspace_html() -> str:
    path = Path(__file__).resolve().parent / "ui_static" / "live-workspace.html"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return """<!doctype html><html><body style="font-family:system-ui;padding:16px">
<strong>local-shell-mcp Live Workspace assets are not built.</strong>
<p>Run <code>cd ui &amp;&amp; bun run build:web</code> and restart the server.</p>
</body></html>"""


def _transport_security_settings() -> TransportSecuritySettings:
    settings = get_settings()
    allowed_hosts = {
        "127.0.0.1",
        "127.0.0.1:*",
        "localhost",
        "localhost:*",
        "[::1]",
        "[::1]:*",
    }
    allowed_origins = {
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
        "https://chatgpt.com",
        "https://chat.openai.com",
    }

    configured_host = str(settings.host or "").strip()
    configured_candidate = configured_host.strip("[]").split("%", 1)[0]
    configured_loopback = configured_host.lower() == "localhost"
    if not configured_loopback:
        try:
            configured_loopback = ipaddress.ip_address(configured_candidate).is_loopback
        except ValueError:
            configured_loopback = False
    if configured_loopback:
        if ":" in configured_candidate:
            configured_transport_host = f"[{configured_candidate}]"
        else:
            configured_transport_host = configured_candidate
        allowed_hosts.add(configured_transport_host)
        allowed_hosts.add(f"{configured_transport_host}:*")
        allowed_origins.add(f"http://{configured_transport_host}:*")

    if settings.public_base_url:
        parsed = urlparse(settings.public_base_url)
        if parsed.netloc:
            allowed_hosts.add(parsed.netloc)
            allowed_hosts.add(f"{parsed.hostname}:*")
            allowed_origins.add(f"{parsed.scheme}://{parsed.netloc}")

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=sorted(allowed_hosts),
        allowed_origins=sorted(allowed_origins),
    )


def _serialize_audit_value(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return _serialize_audit_value(value.model_dump(mode="json"))
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_serialize_audit_value(item) for item in value]
    if isinstance(value, dict):
        return {str(name): _serialize_audit_value(item) for name, item in value.items()}
    return repr(value)


def _safe_audit_result(tool_name: str, value: Any) -> Any:
    serialized = _serialize_audit_value(value)
    if tool_name == "gui_state" and isinstance(serialized, dict):
        sanitized = dict(serialized)
        content = sanitized.get("content")
        if isinstance(content, list):
            sanitized["content"] = [
                item
                for item in content
                if not (isinstance(item, dict) and str(item.get("type") or "").lower() == "image")
            ]
        structured = sanitized.get("structuredContent")
        if isinstance(structured, dict):
            safe_structured = dict(structured)
            elements = safe_structured.get("elements")
            if isinstance(elements, list):
                safe_structured["elements"] = [
                    {
                        **item,
                        **({"value": "<redacted>"} if "value" in item else {}),
                    }
                    if isinstance(item, dict)
                    else item
                    for item in elements
                ]
            sanitized["structuredContent"] = safe_structured
        return sanitized
    if tool_name not in {
        "workspace_open",
        "open_live_workspace",
        "live_workspace_reconnect",
    } or not isinstance(serialized, dict):
        return serialized
    sanitized = dict(serialized)
    sanitized.pop("meta", None)
    return sanitized


def _audit_tool_arguments(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    return {
        "positional_count": len(args),
        "keyword_args": _serialize_audit_value(kwargs),
    }


def _safe_audit_call_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if tool_name == "mcp_tool_call":
        dynamic_arguments = arguments.get("arguments")
        return {
            "name": arguments.get("name"),
            "argument_keys": sorted(dynamic_arguments)
            if isinstance(dynamic_arguments, dict)
            else [],
            "timeout_s": arguments.get("timeout_s"),
        }
    if tool_name == "mcp_manage":
        safe = dict(arguments)
        for field_name in ("env", "headers"):
            value = safe.get(field_name)
            if isinstance(value, dict):
                safe[field_name] = {str(key): "<redacted>" for key in value}
        if str(safe.get("action") or "").lower() in {"env_set", "header_set"}:
            safe["value"] = "<redacted>"
        return safe
    if tool_name == "gui_action":
        safe = dict(arguments)
        actions = safe.get("actions")
        if isinstance(actions, list):
            sanitized_actions = []
            for action in actions:
                if isinstance(action, BaseModel):
                    item: Any = action.model_dump(exclude_none=True)
                elif isinstance(action, dict):
                    item = dict(action)
                else:
                    sanitized_actions.append(action)
                    continue
                if "text" in item:
                    item["text"] = "<redacted>"
                if "keys" in item:
                    item["keys"] = "<redacted>"
                sanitized_actions.append(item)
            safe["actions"] = sanitized_actions
        return safe
    if tool_name == "browser_act":
        safe = dict(arguments)
        actions = safe.get("actions")
        if isinstance(actions, list):
            safe["actions"] = [
                {
                    str(key): "<redacted>" if key == "value" else value
                    for key, value in action.items()
                }
                if isinstance(action, dict)
                else action
                for action in actions
            ]
        return safe
    return arguments


_LIVE_ARGUMENT_KEYS = (
    "machine",
    "source_machine",
    "destination_machine",
    "session_id",
    "job_id",
    "path",
    "source_path",
    "destination_path",
    "cwd",
    "name",
    "action",
    "purpose",
)


def _live_event_arguments(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {"tool": tool_name}
    for key in _LIVE_ARGUMENT_KEYS:
        value = arguments.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, str):
            data[key] = value[:500]
        elif isinstance(value, (int, float, bool)):
            data[key] = value
        elif isinstance(value, list):
            data[key] = [str(item)[:160] for item in value[:8]]
    command = arguments.get("command")
    if isinstance(command, str) and command:
        data["command"] = command[:500]
    return data


def _live_result_summary(result: Any) -> dict[str, Any]:
    if isinstance(result, CallToolResult):
        value: Any = result.structuredContent or {}
    elif isinstance(result, BaseModel):
        value = result.model_dump(mode="json")
    else:
        value = result
    if isinstance(value, dict) and isinstance(value.get("data"), dict):
        value = value["data"]
    if not isinstance(value, dict):
        return {}
    summary: dict[str, Any] = {}
    for key in (
        "status",
        "exit_code",
        "timed_out",
        "session_id",
        "job_id",
        "path",
        "machine",
        "bytes",
    ):
        item = value.get(key)
        if isinstance(item, (str, int, float, bool)):
            summary[key] = item
    return summary


def _command_preflight_for_call(
    tool_name: str,
    call_arguments: dict[str, Any],
    *,
    settings: Any,
    recent_activity: list[dict[str, Any]] | None,
) -> CommandPreflightDecision | None:
    if tool_name not in {"run_shell", "job_start", "shell_start"}:
        return None
    command = call_arguments.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    decision = preflight_command(
        command,
        cwd=str(call_arguments.get("cwd") or "."),
        machine=(str(call_arguments.get("machine")) if call_arguments.get("machine") else None),
        requested_timeout_s=(
            call_arguments.get("timeout_s") if tool_name == "run_shell" else None
        ),
        settings=settings,
        recent_activity=recent_activity,
    )
    persistent_run = tool_name == "run_shell" and call_arguments.get("persist_on_timeout") is True
    if (tool_name in {"job_start", "shell_start"} or persistent_run) and decision.action == "limit":
        return CommandPreflightDecision(
            action="block",
            reason_code="expensive_discovery_requires_bounded_tool",
            message=(
                "Refusing unbounded recursive filesystem discovery in a persistent job. "
                "Use file_glob/file_grep/file_tree or add an explicit depth bound."
            ),
            cost_score=decision.cost_score,
            recommended_tool=decision.recommended_tool or "file_glob",
            fingerprint=decision.fingerprint,
            signals=decision.signals,
            do_not_repeat_same_command=True,
        )
    return decision


def _command_preflight_error_result(decision: CommandPreflightDecision) -> CallToolResult:
    payload = decision.error_payload()
    return _error_call_result(payload, str(payload["message"]))


def _command_preflight_recovery(decision: CommandPreflightDecision) -> dict[str, Any]:
    return {
        "reason_code": decision.reason_code,
        "cost_score": decision.cost_score,
        "effective_timeout_s": decision.effective_timeout_s,
        "recommended_tool": decision.recommended_tool,
        "command_fingerprint": decision.fingerprint,
        "signals": list(decision.signals),
        "do_not_repeat_same_command": decision.do_not_repeat_same_command,
    }


def _annotate_command_preflight_result(
    result: Any, decision: CommandPreflightDecision | None
) -> Any:
    if decision is None or decision.action != "limit" or not isinstance(result, dict):
        return result
    updated = dict(result)
    recovery = _command_preflight_recovery(decision)
    data = updated.get("data")
    if isinstance(data, dict):
        data = dict(data)
        data["preflight"] = recovery
        updated["data"] = data
    else:
        updated["preflight"] = recovery
    return updated


def _audit_tool_purpose(
    tool_name: str, purpose: str | None = None, explanation: str | None = None
) -> dict[str, str]:
    details: dict[str, str] = {}
    if purpose is not None:
        purpose = purpose.strip()
        if len(purpose) > 500:
            raise ValueError("purpose must be <= 500 characters")
        if purpose:
            details["purpose"] = purpose
    if explanation is not None:
        explanation = explanation.strip()
        if len(explanation) > 2000:
            raise ValueError("explanation must be <= 2000 characters")
        if explanation:
            details["explanation"] = explanation
    if details:
        audit("tool_call_purpose", tool=tool_name, **details)
    return details


def _timeout_payload_for_tool(_tool_name: str, exc: Exception) -> CallToolResult:
    return _handled_error(exc)


def _install_logical_session_arguments(mcp: FastMCP) -> None:
    """Expose the active Logical Session id on tools that do not own a session_id field."""

    explicit_session_tools = {
        "session_manage",
        "plan_manage",
        "workspace_open",
        "open_live_workspace",
        "live_workspace_reconnect",
    }
    for name, tool in mcp._tool_manager._tools.items():  # noqa: SLF001
        if name in explicit_session_tools:
            continue
        argument_model = tool.fn_metadata.arg_model
        extended_model = create_model(
            f"{argument_model.__name__}WithLogicalSession",
            __base__=argument_model,
            logical_session_id=(
                str | None,
                Field(default=None, description=LOGICAL_SESSION_ARGUMENT_DESCRIPTION),
            ),
        )
        tool.fn_metadata.arg_model = extended_model
        parameters = extended_model.model_json_schema()
        session_schema = (parameters.get("properties") or {}).get("logical_session_id")
        if isinstance(session_schema, dict):
            session_schema.pop("default", None)
        required = list(parameters.get("required") or [])
        if "logical_session_id" not in required:
            required.append("logical_session_id")
        parameters["required"] = required
        tool.parameters = parameters


_PENDING_SESSION_LEASE_CLEANUPS: set[asyncio.Task[None]] = set()
_SESSION_LEASE_CLEANUP_TASKS: dict[tuple[int, str], asyncio.Task[None]] = {}
_SESSION_LEASE_CLEANUP_QUEUES: dict[
    tuple[int, str], dict[str, tuple[dict[str, Any], str, float]]
] = {}
_SESSION_LEASE_CLEANUP_MAX_PENDING_PER_SESSION = 128


async def _retry_session_tool_cleanups(
    manager: Any,
    *,
    queue_key: tuple[int, str],
) -> None:
    delay_s = 0.25
    try:
        while True:
            queue = _SESSION_LEASE_CLEANUP_QUEUES.get(queue_key)
            if not queue:
                return
            now = time.monotonic()
            for call_id, (lease, tool_name, deadline) in list(queue.items()):
                if now >= deadline:
                    queue.pop(call_id, None)
                    continue
                try:
                    cleaned = await asyncio.to_thread(manager.retry_tool_call_cleanup, lease)
                except Exception as exc:  # noqa: BLE001 - retry while the durable in-flight marker remains active.
                    with suppress(Exception):
                        audit(
                            "session_lease_cleanup_retry_failed",
                            tool=tool_name,
                            call_id=call_id,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                else:
                    if cleaned:
                        queue.pop(call_id, None)
            if not queue:
                return
            await asyncio.sleep(delay_s)
            delay_s = min(30.0, delay_s * 2)
    finally:
        _SESSION_LEASE_CLEANUP_QUEUES.pop(queue_key, None)
        _SESSION_LEASE_CLEANUP_TASKS.pop(queue_key, None)


def _schedule_session_tool_cleanup_retry(
    manager: Any,
    lease: dict[str, Any],
    *,
    tool_name: str,
    call_id: str,
) -> None:
    # Keep retry state alive for this controller, but do not infer completion
    # after a controller loss. If the shared state backend is completely
    # unavailable when the tool finishes, there is no durable fact a replacement
    # controller can use to distinguish "completed, then crashed" from "crashed
    # while the external operation was still running". In that failure mode the
    # persisted in-flight lease intentionally falls back to its bounded stale
    # timeout rather than leaving stale in-flight state indefinitely.
    session_id = str(lease.get("session_id") or "")
    if not session_id:
        return
    queue_key = (id(manager), session_id)
    queue = _SESSION_LEASE_CLEANUP_QUEUES.setdefault(queue_key, {})
    if call_id not in queue and len(queue) >= _SESSION_LEASE_CLEANUP_MAX_PENDING_PER_SESSION:
        # Cleanup is an optimization: durable leases already have a stale
        # timeout. Bound queued retries during a prolonged state-backend outage.
        return
    if call_id not in queue:
        queue[call_id] = (
            lease,
            tool_name,
            time.monotonic() + SESSION_IN_FLIGHT_LEASE_S,
        )
    existing = _SESSION_LEASE_CLEANUP_TASKS.get(queue_key)
    if existing is not None and not existing.done():
        return
    task = asyncio.create_task(_retry_session_tool_cleanups(manager, queue_key=queue_key))
    _SESSION_LEASE_CLEANUP_TASKS[queue_key] = task
    _PENDING_SESSION_LEASE_CLEANUPS.add(task)
    task.add_done_callback(_PENDING_SESSION_LEASE_CLEANUPS.discard)


async def _finish_session_tool_activity(
    manager: Any,
    lease: dict[str, Any] | None,
    event_type: str,
    data: dict[str, Any],
    *,
    tool_name: str,
    call_id: str,
    stage: str,
) -> None:
    try:
        persistence_error = await asyncio.to_thread(
            manager.finish_tool_call, lease, event_type, data=data
        )
    except Exception as exc:  # noqa: BLE001 - activity failures must not mask tool results.
        persistence_error = f"{type(exc).__name__}: {exc}"
    if persistence_error:
        # Completion persistence must never mask the original tool result, but
        # leaving the durable in-flight marker behind can block terminal Session actions for the
        # full stale window. Keep retrying only the lease removal in background.
        with suppress(Exception):
            audit(
                "session_activity_persistence_failed",
                tool=tool_name,
                call_id=call_id,
                stage=stage,
                error=persistence_error,
            )
        if lease is not None:
            _schedule_session_tool_cleanup_retry(
                manager,
                lease,
                tool_name=tool_name,
                call_id=call_id,
            )


async def _await_non_cancellable(awaitable):  # noqa: ANN001, ANN202
    """Keep an already-started side effect running until it actually settles.

    asyncio cancellation does not stop worker threads created by to_thread().
    Shielding the tool coroutine ensures its durable Session lease is held until
    the underlying side effect has really completed, even if the MCP request is
    cancelled or disconnected in the meantime.
    """

    task = asyncio.create_task(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if task.done() and not task.cancelled():
            with suppress(Exception):
                task.result()
        raise


async def _renew_session_tool_lease(
    manager: Any,
    lease: dict[str, Any],
    *,
    tool_name: str,
    call_id: str,
) -> None:
    interval_s = max(60.0, SESSION_IN_FLIGHT_LEASE_S / 3)
    while True:
        await asyncio.sleep(interval_s)
        try:
            renewed = await asyncio.to_thread(manager.renew_tool_call, lease)
        except Exception as exc:  # noqa: BLE001 - a later heartbeat may recover.
            # Renewal telemetry must never terminate the heartbeat loop. The
            # audit sink can fail for the same transient storage outage that
            # caused the renewal attempt to fail.
            with suppress(Exception):
                audit(
                    "session_lease_renewal_failed",
                    tool=tool_name,
                    call_id=call_id,
                    error=f"{type(exc).__name__}: {exc}",
                )
            continue
        if not renewed:
            return


def _install_mcp_tool_watchdogs(mcp: FastMCP, *, agent_dispatch: bool = False) -> None:
    for tool in mcp._tool_manager._tools.values():  # noqa: SLF001
        original = tool.fn
        tool_name = tool.name
        required_scopes: list[str] = []
        for scheme in (tool.meta or {}).get("securitySchemes", []):
            if scheme.get("type") == "oauth2":
                required_scopes.extend(str(scope) for scope in scheme.get("scopes", []))
                break
        # The public MCP contract intentionally asks clients for the entire
        # OAuth scope bundle. First-party Agents instead enforce their frozen
        # actual OAuth grant plus per-machine operation policy at the WebUI
        # dispatch boundary. Do not reject a read-only Agent for lacking
        # unrelated browser/file-share privileges; retain every other native
        # watchdog, preflight, auditing and Worker routing behavior.
        tool_required_scopes = () if agent_dispatch else tuple(dict.fromkeys(required_scopes))
        signature = inspect.signature(original)

        async def wrapped(  # noqa: ANN202
            *args,
            __original=original,
            __signature=signature,
            __tool_name=tool_name,
            __required_scopes=tool_required_scopes,
            **kwargs,
        ):
            require_current_scopes(__required_scopes)
            invoke_kwargs = dict(kwargs)
            explicit_session_tools = {
                "session_manage",
                "plan_manage",
                "workspace_open",
                "open_live_workspace",
                "live_workspace_reconnect",
            }
            injected_session_id = kwargs.get("logical_session_id")
            if __tool_name not in explicit_session_tools:
                invoke_kwargs.pop("logical_session_id", None)
            try:
                bound = __signature.bind_partial(*args, **invoke_kwargs)
                call_arguments = dict(bound.arguments)
            except TypeError:
                call_arguments = dict(invoke_kwargs)
            if __tool_name not in explicit_session_tools and injected_session_id is not None:
                call_arguments["logical_session_id"] = injected_session_id

            if __tool_name in {"plan_manage", "workspace_open", "open_live_workspace"}:
                logical_session_id = call_arguments.get("session_id")
            elif __tool_name in {"live_workspace_reconnect", "session_manage"}:
                logical_session_id = None
            else:
                logical_session_id = injected_session_id
            logical_session_id = (
                str(logical_session_id).strip() if logical_session_id is not None else ""
            ) or None

            local_access_error = _disabled_local_access_error(__tool_name, call_arguments)
            tool_timeout_s = _public_tool_timeout_s(__tool_name, call_arguments)
            if any(call_arguments.get(name) for name in REMOTE_MACHINE_ARGUMENTS):
                require_current_scopes(("remote:use",))
            safe_call_arguments = _safe_audit_call_arguments(__tool_name, call_arguments)
            arguments = {
                "positional_count": len(args),
                "keyword_args": _serialize_audit_value(safe_call_arguments),
            }
            audit_context = {
                name: call_arguments[name]
                for name in REMOTE_MACHINE_ARGUMENTS
                if call_arguments.get(name)
            }
            # Preserve tool-specific session identifiers (shell/browser/etc.) in the
            # established audit field. Logical Session identity is recorded separately.
            if call_arguments.get("session_id"):
                audit_context["session"] = call_arguments["session_id"]
            if logical_session_id:
                audit_context["logical_session"] = logical_session_id
            elif __tool_name == "session_manage" and call_arguments.get("session_id"):
                audit_context["logical_session"] = call_arguments["session_id"]
            call_id = uuid.uuid4().hex
            started_at = time.monotonic()
            live_manager = get_live_channel_manager()
            logical_manager = get_session_runtime_manager()
            principal_subject = _current_session_subject()
            live_arguments = _live_event_arguments(__tool_name, safe_call_arguments)
            logical_lease = None
            normalized_tool_action = str(call_arguments.get("action") or "").strip().lower()
            tracks_session_activity = __tool_name not in {
                "session_manage",
                "workspace_open",
                "open_live_workspace",
                "live_workspace_reconnect",
            } and not (__tool_name == "plan_manage" and normalized_tool_action == "get")
            if tracks_session_activity:
                try:
                    logical_lease = await asyncio.to_thread(
                        logical_manager.begin_tool_call,
                        logical_session_id,
                        call_id,
                        subject=principal_subject,
                        data=live_arguments,
                    )
                except SessionToolLeaseStartPersistenceError as exc:
                    _schedule_session_tool_cleanup_retry(
                        logical_manager,
                        exc.lease,
                        tool_name=__tool_name,
                        call_id=call_id,
                    )
                    raise
            logical_activity_finished = False
            live_lifecycle_channel_id: str | None = None
            lease_heartbeat_task = (
                asyncio.create_task(
                    _renew_session_tool_lease(
                        logical_manager,
                        logical_lease,
                        tool_name=__tool_name,
                        call_id=call_id,
                    )
                )
                if logical_lease is not None
                else None
            )
            preflight_decision: CommandPreflightDecision | None = None
            try:
                if logical_lease and logical_lease.get("persistence_error"):
                    audit(
                        "session_activity_persistence_failed",
                        tool=__tool_name,
                        call_id=call_id,
                        stage="started",
                        error=str(logical_lease["persistence_error"]),
                    )
                # Live Workspace follows the explicit Logical Session id. MCP transport
                # identity is irrelevant, so multiplexed ChatGPT conversations cannot rebind
                # one another's workspace or activity stream.
                if logical_lease and logical_lease.get("session_id"):
                    lifecycle_channel = live_manager.active_for_logical_session(
                        str(logical_lease["session_id"]), subject=principal_subject
                    )
                    if lifecycle_channel is not None:
                        live_lifecycle_channel_id = lifecycle_channel.live_id
                        live_manager.publish_channel(
                            live_lifecycle_channel_id,
                            "tool.started",
                            actor="agent",
                            data={"call_id": call_id, **live_arguments},
                        )
                audit(
                    "mcp_tool_call_start",
                    call_id=call_id,
                    tool=__tool_name,
                    arguments=arguments,
                    **audit_context,
                )
                if __tool_name in {"run_shell", "job_start", "shell_start"}:
                    recent_activity = None
                    if logical_session_id:
                        with suppress(Exception):
                            logical_state = await asyncio.to_thread(
                                logical_manager.get,
                                logical_session_id,
                                subject=principal_subject,
                            )
                            activity = logical_state.get("recent_activity")
                            if isinstance(activity, list):
                                recent_activity = activity
                    preflight_decision = _command_preflight_for_call(
                        __tool_name,
                        call_arguments,
                        settings=get_settings(),
                        recent_activity=recent_activity,
                    )
                    if preflight_decision is not None:
                        audit(
                            "command_preflight",
                            parent_call_id=call_id,
                            tool=__tool_name,
                            action=preflight_decision.action,
                            reason_code=preflight_decision.reason_code,
                            cost_score=preflight_decision.cost_score,
                            effective_timeout_s=preflight_decision.effective_timeout_s,
                            recommended_tool=preflight_decision.recommended_tool,
                            command_fingerprint=preflight_decision.fingerprint,
                            signals=list(preflight_decision.signals),
                            **audit_context,
                        )
            except BaseException as setup_exc:
                if lease_heartbeat_task is not None:
                    lease_heartbeat_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await lease_heartbeat_task
                if live_lifecycle_channel_id is not None:
                    live_manager.publish_channel(
                        live_lifecycle_channel_id,
                        "tool.cancelled"
                        if isinstance(setup_exc, asyncio.CancelledError)
                        else "tool.failed",
                        actor="agent",
                        data={
                            "call_id": call_id,
                            "ok": False,
                            "duration_ms": round((time.monotonic() - started_at) * 1000),
                            "error": (str(setup_exc) or type(setup_exc).__name__)[:500],
                            "error_type": type(setup_exc).__name__,
                            **live_arguments,
                        },
                    )
                if logical_lease is not None:
                    setup_data = {
                        "call_id": call_id,
                        "ok": False,
                        "duration_ms": round((time.monotonic() - started_at) * 1000),
                        "error": (str(setup_exc) or type(setup_exc).__name__)[:500],
                        "error_type": type(setup_exc).__name__,
                        **live_arguments,
                    }
                    await _finish_session_tool_activity(
                        logical_manager,
                        logical_lease,
                        "tool.cancelled"
                        if isinstance(setup_exc, asyncio.CancelledError)
                        else "tool.failed",
                        setup_data,
                        tool_name=__tool_name,
                        call_id=call_id,
                        stage="setup",
                    )
                raise
            try:
                with audit_call_context(call_id) as call_state:
                    if preflight_decision is not None and preflight_decision.action == "block":
                        result = _command_preflight_error_result(preflight_decision)
                    else:
                        if (
                            __tool_name == "run_shell"
                            and preflight_decision is not None
                            and preflight_decision.action == "limit"
                            and preflight_decision.effective_timeout_s is not None
                        ):
                            invoke_kwargs["timeout_s"] = preflight_decision.effective_timeout_s
                        if local_access_error is not None:
                            result = _handled_error(RuntimeError(local_access_error))
                        else:
                            invocation = __original(*args, **invoke_kwargs)
                            if tool_timeout_s is None:
                                result = await _await_non_cancellable(invocation)
                            else:
                                result = await _await_tool_watchdog(
                                    invocation, __tool_name, tool_timeout_s,
                                )
                if __tool_name == "run_shell":
                    result = _annotate_command_preflight_result(result, preflight_decision)
                serialized_result = _safe_audit_result(__tool_name, result)
                call_ok = audit_result_ok(result) and not bool(call_state["failed"])
                failure_context = {}
                if not call_ok and call_state.get("error"):
                    failure_context["error"] = call_state["error"]
                if not call_ok and call_state.get("error_type"):
                    failure_context["error_type"] = call_state["error_type"]
                audit(
                    "mcp_tool_call_end",
                    call_id=call_id,
                    tool=__tool_name,
                    ok=call_ok,
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                    result=serialized_result,
                    **failure_context,
                    **audit_context,
                )
                completion_data = {
                    "call_id": call_id,
                    "ok": call_ok,
                    "duration_ms": round((time.monotonic() - started_at) * 1000),
                    **live_arguments,
                    **_live_result_summary(result),
                }
                if live_lifecycle_channel_id is not None:
                    live_manager.publish_channel(
                        live_lifecycle_channel_id,
                        "tool.completed" if call_ok else "tool.failed",
                        actor="agent",
                        data=completion_data,
                    )
                await _finish_session_tool_activity(
                    logical_manager,
                    logical_lease,
                    "tool.completed" if call_ok else "tool.failed",
                    completion_data,
                    tool_name=__tool_name,
                    call_id=call_id,
                    stage="completed",
                )
                logical_activity_finished = True
                return compact_native_result(__tool_name, call_arguments, result)
            except PublicToolTimeoutError as exc:
                result = _timeout_payload_for_tool(__tool_name, exc)
                audit(
                    "tool_timeout",
                    call_id=call_id,
                    parent_call_id=call_id,
                    tool=__tool_name,
                    timeout_s=tool_timeout_s or PUBLIC_TOOL_TIMEOUT_S,
                )
                audit(
                    "mcp_tool_call_end",
                    call_id=call_id,
                    tool=__tool_name,
                    ok=False,
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                    error=str(exc),
                    error_type=type(exc).__name__,
                    result=_serialize_audit_value(result),
                    **audit_context,
                )
                failure_data = {
                    "call_id": call_id,
                    "ok": False,
                    "duration_ms": round((time.monotonic() - started_at) * 1000),
                    "error_type": type(exc).__name__,
                    **live_arguments,
                }
                if live_lifecycle_channel_id is not None:
                    live_manager.publish_channel(
                        live_lifecycle_channel_id,
                        "tool.failed",
                        actor="agent",
                        data=failure_data,
                    )
                await _finish_session_tool_activity(
                    logical_manager,
                    logical_lease,
                    "tool.failed",
                    failure_data,
                    tool_name=__tool_name,
                    call_id=call_id,
                    stage="timeout",
                )
                logical_activity_finished = True
                return result
            except Exception as exc:
                audit(
                    "mcp_tool_call_end",
                    call_id=call_id,
                    tool=__tool_name,
                    ok=False,
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                    error=str(exc) or type(exc).__name__,
                    error_type=type(exc).__name__,
                    **audit_context,
                )
                failure_data = {
                    "call_id": call_id,
                    "ok": False,
                    "duration_ms": round((time.monotonic() - started_at) * 1000),
                    "error": (str(exc) or type(exc).__name__)[:500],
                    "error_type": type(exc).__name__,
                    **live_arguments,
                }
                if live_lifecycle_channel_id is not None:
                    live_manager.publish_channel(
                        live_lifecycle_channel_id,
                        "tool.failed",
                        actor="agent",
                        data=failure_data,
                    )
                await _finish_session_tool_activity(
                    logical_manager,
                    logical_lease,
                    "tool.failed",
                    failure_data,
                    tool_name=__tool_name,
                    call_id=call_id,
                    stage="failed",
                )
                logical_activity_finished = True
                raise
            finally:
                if lease_heartbeat_task is not None:
                    lease_heartbeat_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await lease_heartbeat_task
                if not logical_activity_finished and logical_lease is not None:
                    cancellation_data = {
                        "call_id": call_id,
                        "ok": False,
                        "duration_ms": round((time.monotonic() - started_at) * 1000),
                        "cancelled": True,
                        **live_arguments,
                    }
                    if live_lifecycle_channel_id is not None:
                        live_manager.publish_channel(
                            live_lifecycle_channel_id,
                            "tool.cancelled",
                            actor="agent",
                            data=cancellation_data,
                        )
                    await _finish_session_tool_activity(
                        logical_manager,
                        logical_lease,
                        "tool.cancelled",
                        cancellation_data,
                        tool_name=__tool_name,
                        call_id=call_id,
                        stage="cancelled",
                    )

        tool.fn = wrapped


LOGICAL_SESSION_TOOL_NAMES = {"session_manage", "plan_manage"}


def _remove_logical_session_tools_when_disabled(mcp: FastMCP) -> None:
    if get_settings().logical_sessions_enabled:
        return
    tools = mcp._tool_manager._tools  # noqa: SLF001
    for name in LOGICAL_SESSION_TOOL_NAMES:
        tools.pop(name, None)


def _remove_remote_tools_when_disabled(mcp: FastMCP) -> None:
    if get_settings().remote_enabled:
        return
    tools = mcp._tool_manager._tools  # noqa: SLF001
    for name in list(tools):
        if name.startswith("remote_"):
            tools.pop(name, None)


MACHINE_CAPABLE_TOOL_NAMES = {
    "environment_get",
    "run_shell",
    "run_python",
    "shell_start",
    "shell_send",
    "shell_read",
    "shell_stop",
    "shell_list",
    "job_start",
    "job_list",
    "job_get",
    "job_tail",
    "job_stop",
    "job_retry",
    "file_list",
    "file_tree",
    "file_glob",
    "file_grep",
    "file_read",
    "image_view",
    "gui_list",
    "gui_state",
    "gui_action",
    "file_write",
    "file_edit",
    "file_delete",
    "file_patch",
    "browser_session",
    "browser_snapshot",
    "browser_act",
    "browser_run_script",
}

LOCAL_ONLY_TOOL_NAMES = {
    "skill_list",
    "skill_load",
    "skill_read",
    "link_create",
    "link_list",
    "link_revoke",
    "secret_scan",
}


def _disabled_local_access_error(tool_name: str, arguments: dict[str, Any]) -> str | None:
    if not get_settings().disable_local:
        return None
    if tool_name in {"job_list", "job_get", "job_tail", "job_stop", "job_retry"} and arguments.get(
        "machine"
    ) in {None, ""}:
        return None
    if tool_name in MACHINE_CAPABLE_TOOL_NAMES and arguments.get("machine") in {None, ""}:
        return "Local access is disabled; specify a remote machine"
    if tool_name == "remote_transfer" and (
        arguments.get("source_machine") in {None, ""}
        or arguments.get("destination_machine") in {None, ""}
    ):
        return "Local access is disabled; remote_transfer requires both remote endpoints"
    return None


def _remove_local_only_tools_when_disabled(mcp: FastMCP) -> None:
    if not get_settings().disable_local:
        return
    tools = mcp._tool_manager._tools  # noqa: SLF001
    for name in LOCAL_ONLY_TOOL_NAMES:
        tools.pop(name, None)


OPEN_WORLD_TOOL_NAMES = {
    *MACHINE_CAPABLE_TOOL_NAMES,
    "link_create",
    "link_revoke",
    "remote_transfer",
    "mcp_manage",
    "mcp_tool_call",
}

READ_ONLY_OPEN_WORLD_TOOL_NAMES = {
    "browser_snapshot",
}

NON_DESTRUCTIVE_MUTATION_TOOL_NAMES = {
    "link_create",
    "workspace_open",
    "open_live_workspace",
}


def _install_tool_annotations(mcp: FastMCP) -> None:
    """Attach conservative, semantically accurate MCP safety annotations."""

    for name, tool in mcp._tool_manager._tools.items():  # noqa: SLF001
        existing_read_only = bool(tool.annotations and tool.annotations.readOnlyHint)
        read_only = existing_read_only or name in READ_ONLY_OPEN_WORLD_TOOL_NAMES
        open_world = name.startswith("remote_") or name in OPEN_WORLD_TOOL_NAMES
        tool.annotations = ToolAnnotations(
            readOnlyHint=read_only,
            destructiveHint=not (read_only or name in NON_DESTRUCTIVE_MUTATION_TOOL_NAMES),
            idempotentHint=read_only,
            openWorldHint=open_world,
        )


def _gitignore_spec(
    directory: Path, cache: dict[Path, GitIgnoreSpec | None]
) -> GitIgnoreSpec | None:
    if directory in cache:
        return cache[directory]
    path = directory / ".gitignore"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        spec = None
    else:
        spec = GitIgnoreSpec.from_lines(lines)
    cache[directory] = spec
    return spec


def _fallback_path_is_ignored(
    path: Path, base: Path, cache: dict[Path, GitIgnoreSpec | None]
) -> bool:
    ignored: bool | None = None
    directories = [base]
    current = base
    for part in path.parent.relative_to(base).parts:
        current = current / part
        directories.append(current)
    for directory in directories:
        spec = _gitignore_spec(directory, cache)
        if spec is None:
            continue
        include = spec.check_file(path.relative_to(directory).as_posix()).include
        if include is not None:
            ignored = bool(include)
    return bool(ignored)


def _secret_scan_candidates(base: Any, glob: str | None = None) -> list[Any]:
    settings = get_settings()
    args = [settings.rg_bin, "--files", "--hidden", "--glob", "!.git/**"]
    ignore_file = base / ".gitignore"
    if ignore_file.is_file():
        args.extend(["--ignore-file", str(ignore_file)])
    if glob:
        args.extend(["--glob", glob])
    try:
        result = subprocess.run(
            args,
            cwd=str(base),
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
            **managed_process_kwargs(),
        )
    except Exception:
        result = None
    if result is not None and result.returncode in {0, 1}:
        return [base / line for line in result.stdout.splitlines() if line.strip()]

    candidates = []
    ignore_cache: dict[Path, GitIgnoreSpec | None] = {}
    for path in base.rglob("*"):
        if ".git" in path.parts or not path.is_file():
            continue
        if _fallback_path_is_ignored(path, base, ignore_cache):
            continue
        if glob and not path.match(glob):
            continue
        candidates.append(path)
    return candidates


def _is_placeholder_secret_match(kind: str, text: str) -> bool:
    if kind != "generic_assignment":
        return False
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "${",
            "dev-",
            "dummy",
            "example",
            "fixture",
            "ci-local-shell-mcp",
            "recent-token",
            "stale-token",
            "lsmcp_wk_",
        )
    )


def _secret_scan_sync(cwd: str = ".", glob: str | None = None, max_results: int = 200) -> dict:
    import re

    settings = get_settings()
    max_results = max(1, min(max_results, settings.max_grep_results))
    base = resolve_path(cwd, must_exist=True)
    findings = []
    truncated_files = 0
    for path in _secret_scan_candidates(base, glob):
        if not path.is_file():
            continue
        try:
            data = read_text(str(path))
        except Exception:
            continue
        if data.get("binary"):
            continue
        if data.get("truncated"):
            truncated_files += 1
        text = data.get("content") or ""
        for name, pattern in SECRET_PATTERNS.items():
            for match in re.finditer(pattern, text):
                if _is_placeholder_secret_match(name, match.group(0)):
                    continue
                line = text.count("\n", 0, match.start()) + 1
                findings.append({"type": name, "path": relative_display(path), "line": line})
                if len(findings) >= max_results:
                    return {
                        "findings": findings,
                        "truncated": True,
                        "truncated_files": truncated_files,
                    }
    return {
        "findings": findings,
        "truncated": truncated_files > 0,
        "truncated_files": truncated_files,
    }


async def _secret_scan(cwd: str = ".", glob: str | None = None, max_results: int = 200) -> dict:
    return await asyncio.to_thread(_secret_scan_sync, cwd, glob, max_results)


class RemoteTransferError(RuntimeError):
    pass


TransferProgress = Callable[[dict[str, Any]], Awaitable[None]]


async def _report_transfer_progress(progress: TransferProgress | None, **fields: Any) -> None:
    if progress is not None:
        await progress(fields)


def _unwrap_remote_transfer_result(result: dict, *, machine: str, tool: str) -> Any:
    if not result.get("ok", False):
        raise RemoteTransferError(f"{tool} on {machine} failed: {result.get('message') or result}")
    data = result.get("data")
    if isinstance(data, dict) and data.get("status") == "error":
        raise RemoteTransferError(
            f"{tool} on {machine} failed: {data.get('error_type', 'remote_error')}: {data.get('message', '')}"
        )
    return data


async def _remote_transfer_data(
    machine: str, tool: str, args: dict, timeout_s: int | None = None
) -> Any:
    result = await remote_manager().call(
        machine, tool, args, timeout_s, lane=REMOTE_WORKER_TRANSFER_LANE
    )
    return _unwrap_remote_transfer_result(result, machine=machine, tool=tool)


async def _remote_worker_data(
    machine: str, tool: str, args: dict, timeout_s: int | None = None
) -> Any:
    result = await remote_manager().call(
        machine, tool, args, timeout_s, lane=REMOTE_WORKER_INTERACTIVE_LANE
    )
    return _unwrap_remote_transfer_result(result, machine=machine, tool=tool)


_REMOTE_STAGED_LEASE_REFRESH_INTERVAL_S = 60.0


async def _refresh_remote_staged_write_lease(machine: str, path: str, transfer_id: str) -> None:
    while True:
        await asyncio.sleep(_REMOTE_STAGED_LEASE_REFRESH_INTERVAL_S)
        result = await remote_manager().call(
            machine,
            "transfer_refresh_stream_write",
            {"path": path, "transfer_id": transfer_id},
            30,
            lane=REMOTE_WORKER_INTERACTIVE_LANE,
        )
        _unwrap_remote_transfer_result(
            result, machine=machine, tool="transfer_refresh_stream_write"
        )


def _controller_relay_staging_path() -> str:
    settings = get_settings()
    root = settings.workspace_root.resolve()
    parent = (root / ".local-shell-mcp").resolve(strict=False)
    try:
        parent.relative_to(root)
    except ValueError as exc:
        raise ValueError("relay staging parent escapes workspace") from exc

    directory = parent / "transfer-relay"
    if directory.is_symlink():
        raise ValueError("relay staging directory must not be a symlink")
    directory.mkdir(parents=True, exist_ok=True)
    resolved_directory = directory.resolve(strict=True)
    try:
        resolved_directory.relative_to(root)
    except ValueError as exc:
        raise ValueError("relay staging directory escapes workspace") from exc
    if resolved_directory != directory:
        raise ValueError("relay staging directory must not resolve through a symlink")
    directory = resolved_directory

    with suppress(OSError):
        directory.chmod(0o700)
    cutoff = time.time() - max(120, 2 * int(settings.remote_job_timeout_s))
    with suppress(OSError):
        for candidate in directory.iterdir():
            if (
                candidate.is_file()
                and candidate.name.lstrip(".").startswith("relay-")
                and candidate.stat().st_mtime < cutoff
            ):
                candidate.unlink(missing_ok=True)
    return relative_display(directory / f"relay-{uuid.uuid4().hex}.bin")


def _controller_gui_staging_path() -> str:
    settings = get_settings()
    root = settings.workspace_root.resolve()
    parent = (root / ".local-shell-mcp").resolve(strict=False)
    try:
        parent.relative_to(root)
    except ValueError as exc:
        raise ValueError("GUI staging parent escapes workspace") from exc

    directory = parent / "gui-relay"
    if directory.is_symlink():
        raise ValueError("GUI staging directory must not be a symlink")
    directory.mkdir(parents=True, exist_ok=True)
    resolved_directory = directory.resolve(strict=True)
    try:
        resolved_directory.relative_to(root)
    except ValueError as exc:
        raise ValueError("GUI staging directory escapes workspace") from exc
    if resolved_directory != directory:
        raise ValueError("GUI staging directory must not resolve through a symlink")
    with suppress(OSError):
        directory.chmod(0o700)
    return str(directory / f"gui-{uuid.uuid4().hex}.png")


async def _stream_remote_file_to_upload_ticket(
    src_machine: str,
    src_path: str,
    total_bytes: int,
    expected_sha256: str | None,
    ticket: dict[str, Any],
    progress: TransferProgress | None = None,
    *,
    chunk_size: int | None = None,
    put_tool: str = "transfer_put_url",
    stat_tool: str = "transfer_stat",
) -> dict[str, Any]:
    timeout_s = get_settings().remote_job_timeout_s
    if put_tool == "transfer_put_url" and total_bytes > 0:
        if expected_sha256 is None:
            raise RemoteTransferError("chunked HTTP upload requires a verified source digest")
        effective_chunk_size = normalize_http_chunk_size(
            DEFAULT_HTTP_TRANSFER_CHUNK_BYTES if chunk_size is None else chunk_size
        )
        offset = 0
        chunks = 0
        await _report_transfer_progress(
            progress,
            phase="transferring",
            bytes_transferred=offset,
            total_bytes=total_bytes,
            chunks=chunks,
            chunk_size=min(effective_chunk_size, total_bytes),
        )
        while offset < total_bytes:
            expected_end = min(total_bytes, offset + effective_chunk_size)
            response: dict[str, Any] | None = None
            for attempt in range(3):
                try:
                    response = await _remote_transfer_data(
                        src_machine,
                        "transfer_upload_url",
                        {
                            "path": src_path,
                            "url": ticket["url"],
                            "expected_bytes": total_bytes,
                            "expected_sha256": expected_sha256,
                            "timeout_s": timeout_s,
                            "offset": offset,
                            "chunk_size": effective_chunk_size,
                            "verify_source_digest": False,
                        },
                        timeout_s,
                    )
                except Exception as exc:
                    try:
                        status = get_upload_ticket_status(ticket["token"])
                    except FileNotFoundError:
                        raise exc from None
                    acknowledged = int(status.get("received_bytes") or 0)
                    if acknowledged == expected_end:
                        response = status
                    elif acknowledged != offset or attempt == 2:
                        raise
                    else:
                        await asyncio.sleep(0.25 * (2**attempt))
                        continue
                assert response is not None
                acknowledged = int(response.get("received_bytes") or 0)
                if acknowledged != expected_end:
                    raise RemoteTransferError(
                        f"upload acknowledged offset {acknowledged}, expected {expected_end}"
                    )
                offset = acknowledged
                chunks += 1
                await _report_transfer_progress(
                    progress,
                    phase="transferring",
                    bytes_transferred=offset,
                    total_bytes=total_bytes,
                    chunks=chunks,
                    chunk_size=min(effective_chunk_size, total_bytes),
                )
                break

        finish = get_upload_ticket_status(ticket["token"])
        if not finish.get("completed"):
            raise RemoteTransferError(f"upload did not complete: {finish}")
        return {
            **finish,
            "chunks": chunks,
            "chunk_size": min(effective_chunk_size, total_bytes),
            "transport": "http-chunks",
        }
    last_error: Exception | None = None
    last_reported = -1

    async def finalize_staged(
        status: dict[str, Any], source_digest: str | None
    ) -> dict[str, Any] | None:
        if expected_sha256 is not None or not status.get("staged"):
            return None
        receiver_digest = str(status.get("sha256") or "")
        if int(status.get("received_bytes") or 0) != total_bytes or not receiver_digest:
            return None
        digest = str(source_digest or "").lower()
        if not digest:
            source_stat = await _remote_transfer_data(
                src_machine,
                stat_tool,
                {"path": src_path, "sha256": True},
                timeout_s,
            )
            if int(source_stat.get("size") or -1) != total_bytes:
                raise RemoteTransferError("source changed after an ambiguous upload")
            digest = str(source_stat.get("sha256") or "").lower()
        if digest != receiver_digest:
            raise RemoteTransferError("source and receiver streamed checksums differ")
        return finalize_upload_ticket(ticket["token"], digest)

    for attempt in range(3):
        task = asyncio.create_task(
            _remote_transfer_data(
                src_machine,
                put_tool,
                {
                    "path": src_path,
                    "url": ticket["url"],
                    "expected_bytes": total_bytes,
                    "expected_sha256": expected_sha256,
                    "timeout_s": timeout_s,
                },
                timeout_s,
            )
        )
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=1.0)
                if task.done():
                    break
                try:
                    status = get_upload_ticket_status(ticket["token"])
                except FileNotFoundError as status_error:
                    try:
                        await task
                    except Exception:
                        raise
                    raise status_error
                received = int(status.get("received_bytes") or 0)
                if received != last_reported:
                    await _report_transfer_progress(
                        progress,
                        phase="transferring",
                        bytes_transferred=received,
                        total_bytes=total_bytes,
                        chunks=0,
                        chunk_size=total_bytes,
                    )
                    last_reported = received
        except BaseException:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
            raise

        try:
            worker_result = await task
        except Exception as exc:
            last_error = exc
            try:
                status = get_upload_ticket_status(ticket["token"])
            except FileNotFoundError:
                raise exc from None
            if status.get("completed"):
                return status
            finalized = await finalize_staged(status, None)
            if finalized is not None:
                return finalized
            if attempt == 2:
                raise
            await asyncio.sleep(0.25 * (2**attempt))
            continue

        status = get_upload_ticket_status(ticket["token"])
        if status.get("completed"):
            return status
        finalized = await finalize_staged(
            status,
            str(worker_result.get("sha256") or "") if isinstance(worker_result, dict) else None,
        )
        if finalized is not None:
            return finalized
        last_error = RemoteTransferError(f"upload did not complete: {status}")
        if attempt < 2:
            await asyncio.sleep(0.25 * (2**attempt))

    assert last_error is not None
    raise last_error


async def _refresh_controller_temp_lease(path: str) -> None:
    source = resolve_path(path, must_exist=True)
    while True:
        await asyncio.to_thread(refresh_temp_file_lease, source, create=False)
        await asyncio.sleep(60.0)


async def _wait_for_download_ticket_completion(token: str) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + 5.0
    while True:
        status = get_download_ticket_status(token)
        if status.get("completed"):
            return status
        if asyncio.get_running_loop().time() >= deadline:
            raise RemoteTransferError("source stream ended before its digest was finalized")
        await asyncio.sleep(0.01)


async def _copy_local_file_to_remote(
    source_path: str,
    dst_machine: str,
    dst_path: str,
    overwrite: bool = True,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    if chunk_size is not None:
        normalize_http_chunk_size(chunk_size)
    ticket = create_stream_download_ticket(source_path)
    total_bytes = int(ticket["bytes"])
    staged_transfer_id: str | None = None
    staged_lease_task: asyncio.Task[None] | None = None
    digest: str | None = None
    finish: dict[str, Any] | None = None
    lease_task = asyncio.create_task(_refresh_controller_temp_lease(source_path))
    try:
        staged = await _remote_transfer_data(
            dst_machine,
            "transfer_download_url",
            {
                "url": ticket["url"],
                "path": dst_path,
                "overwrite": overwrite,
                "expected_bytes": total_bytes,
                "timeout_s": get_settings().remote_job_timeout_s,
                "defer_commit": True,
            },
            get_settings().remote_job_timeout_s,
        )
        staged_transfer_id = str(staged["transfer_id"])
        staged_lease_task = asyncio.create_task(
            _refresh_remote_staged_write_lease(dst_machine, dst_path, staged_transfer_id)
        )
        status = await _wait_for_download_ticket_completion(ticket["token"])
        if not status.get("sha256"):
            raise RemoteTransferError("source stream completed without a verified digest")
        digest = str(status["sha256"])
        finish = await _remote_transfer_data(
            dst_machine,
            "transfer_finish_write",
            {
                "path": dst_path,
                "transfer_id": staged_transfer_id,
                "expected_bytes": total_bytes,
                "expected_sha256": digest,
            },
            get_settings().remote_job_timeout_s,
        )
        staged_transfer_id = None
    finally:
        if staged_lease_task is not None:
            staged_lease_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await staged_lease_task
        if staged_transfer_id is not None:
            with suppress(asyncio.CancelledError, Exception):
                await _remote_transfer_data(
                    dst_machine,
                    "transfer_abort_write",
                    {"path": dst_path, "transfer_id": staged_transfer_id},
                    30,
                )
        lease_task.cancel()
        try:
            with suppress(asyncio.CancelledError, FileNotFoundError):
                await lease_task
        finally:
            revoke_transfer_ticket(ticket["token"])
    assert finish is not None and digest is not None
    await _report_transfer_progress(
        progress,
        phase="transferring",
        bytes_transferred=total_bytes,
        total_bytes=total_bytes,
        chunks=1,
        chunk_size=total_bytes,
    )
    return {
        "source": {"machine": "controller", "path": ticket["path"]},
        "destination": {"machine": dst_machine, "path": finish["path"]},
        "bytes": total_bytes,
        "sha256": digest,
        "chunks": 1,
        "chunk_size": total_bytes,
        "transport": "http-stream",
    }


async def _copy_remote_gui_temp_to_local(
    src_machine: str,
    src_path: str,
    destination_path: str,
) -> dict[str, Any]:
    stat = await _remote_transfer_data(
        src_machine,
        "transfer_gui_temp_stat",
        {"path": src_path, "sha256": False},
    )
    if not isinstance(stat, dict) or stat.get("type") != "file":
        raise RuntimeError(f"Remote GUI temp source is not a file: {src_path}")
    total_bytes = int(stat["size"])
    assert_view_image_size(total_bytes)
    ticket = create_upload_ticket(
        destination_path,
        total_bytes,
        None,
        True,
    )
    try:
        finish = await _stream_remote_file_to_upload_ticket(
            src_machine,
            src_path,
            total_bytes,
            None,
            ticket,
            put_tool="transfer_gui_temp_put_url",
            stat_tool="transfer_gui_temp_stat",
        )
    finally:
        revoke_transfer_ticket(ticket["token"])
    return {
        "source": {"machine": src_machine, "path": stat["path"]},
        "destination": {"machine": "controller", "path": finish["path"]},
        "bytes": total_bytes,
        "sha256": finish.get("sha256"),
        "transport": "http-stream",
    }


async def _copy_remote_file_to_local(
    src_machine: str,
    src_path: str,
    destination_path: str,
    overwrite: bool = True,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    stat = await _remote_transfer_data(
        src_machine, "transfer_stat", {"path": src_path, "sha256": True}
    )
    if stat.get("type") != "file":
        raise ValueError(f"source is not a file: {src_path}")
    total_bytes = int(stat["size"])
    effective_chunk_size = normalize_http_chunk_size(chunk_size)
    ticket = create_upload_ticket(
        destination_path,
        total_bytes,
        str(stat["sha256"]),
        overwrite,
    )
    try:
        finish = await _stream_remote_file_to_upload_ticket(
            src_machine,
            src_path,
            total_bytes,
            str(stat["sha256"]),
            ticket,
            progress,
            chunk_size=effective_chunk_size,
        )
    finally:
        revoke_transfer_ticket(ticket["token"])
    return {
        "source": {"machine": src_machine, "path": stat["path"]},
        "destination": {"machine": "controller", "path": finish["path"]},
        "bytes": total_bytes,
        "sha256": finish.get("sha256"),
        "chunks": int(finish.get("chunks") or 1),
        "chunk_size": int(
            finish.get("chunk_size") or min(effective_chunk_size, max(total_bytes, 1))
        ),
        "transport": str(finish.get("transport") or "http-stream"),
    }


async def _copy_remote_file_via_controller_relay(
    src_machine: str,
    src_path: str,
    dst_machine: str,
    dst_path: str,
    overwrite: bool = True,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    stat = await _remote_transfer_data(
        src_machine, "transfer_stat", {"path": src_path, "sha256": True}
    )
    if stat.get("type") != "file":
        raise ValueError(f"source is not a file: {src_path}")
    total_bytes = int(stat["size"])
    effective_chunk_size = normalize_http_chunk_size(chunk_size)
    staging_path = _controller_relay_staging_path()
    upload_ticket: dict[str, Any] | None = None
    staged_ticket: dict[str, Any] | None = None
    try:
        upload_ticket = create_upload_ticket(
            staging_path,
            total_bytes,
            str(stat["sha256"]),
            True,
        )
        upload_finish = await _stream_remote_file_to_upload_ticket(
            src_machine,
            src_path,
            total_bytes,
            str(stat["sha256"]),
            upload_ticket,
            progress,
            chunk_size=effective_chunk_size,
        )
        digest = str(upload_finish["sha256"])
        revoke_transfer_ticket(upload_ticket["token"])
        staged_ticket = create_stream_download_ticket(
            staging_path,
            total_bytes,
            digest,
            cleanup_source=True,
        )
        finish = await _remote_transfer_data(
            dst_machine,
            "transfer_download_url",
            {
                "path": dst_path,
                "url": staged_ticket["url"],
                "overwrite": overwrite,
                "expected_bytes": total_bytes,
                "expected_sha256": digest,
                "timeout_s": get_settings().remote_job_timeout_s,
            },
            get_settings().remote_job_timeout_s,
        )
        await _report_transfer_progress(
            progress,
            phase="transferring",
            bytes_transferred=total_bytes,
            total_bytes=total_bytes,
            chunks=int(upload_finish.get("chunks") or 1),
            chunk_size=int(
                upload_finish.get("chunk_size") or min(effective_chunk_size, max(total_bytes, 1))
            ),
        )
    finally:
        if upload_ticket is not None:
            revoke_transfer_ticket(upload_ticket["token"])
        if staged_ticket is not None:
            revoke_transfer_ticket(staged_ticket["token"])
        else:
            with suppress(Exception):
                await asyncio.to_thread(delete_path, staging_path, False)
    return {
        "source": {"machine": src_machine, "path": stat["path"]},
        "destination": {"machine": dst_machine, "path": finish["path"]},
        "bytes": total_bytes,
        "sha256": digest,
        "chunks": int(upload_finish.get("chunks") or 1),
        "chunk_size": int(
            upload_finish.get("chunk_size") or min(effective_chunk_size, max(total_bytes, 1))
        ),
        "transport": "controller-http-relay",
    }


async def _copy_remote_file_direct(
    src_machine: str,
    src_path: str,
    dst_machine: str,
    dst_path: str,
    overwrite: bool,
    progress: TransferProgress | None,
) -> dict:
    settings = get_settings()
    if not settings.remote_peer_transfer_enabled:
        raise RuntimeError("direct remote transfer is not enabled")
    stat = await _remote_transfer_data(
        src_machine, "transfer_stat", {"path": src_path, "sha256": True}
    )
    if stat.get("type") != "file":
        raise ValueError(f"source is not a file: {src_path}")
    total_bytes = int(stat["size"])
    receiver = await _remote_transfer_data(
        dst_machine,
        "transfer_open_receiver",
        {
            "path": dst_path,
            "overwrite": overwrite,
            "expected_bytes": total_bytes,
            "expected_sha256": stat["sha256"],
            "bind_host": settings.remote_peer_transfer_bind_host,
            "advertise_host": settings.remote_peer_transfer_advertise_host,
            "port": settings.remote_peer_transfer_port,
            "timeout_s": settings.remote_peer_transfer_timeout_s,
        },
    )
    try:
        await _remote_transfer_data(
            src_machine,
            "transfer_put_url",
            {
                "path": src_path,
                "url": receiver["url"],
                "expected_bytes": total_bytes,
                "expected_sha256": stat["sha256"],
                "timeout_s": settings.remote_peer_transfer_timeout_s,
            },
            settings.remote_peer_transfer_timeout_s,
        )
        finish = await _remote_transfer_data(
            dst_machine, "transfer_stat", {"path": dst_path, "sha256": True}
        )
    except Exception:
        with suppress(Exception):
            await _remote_transfer_data(
                dst_machine,
                "transfer_close_receiver",
                {"receiver_id": receiver["receiver_id"]},
            )
        raise
    if int(finish.get("size", -1)) != total_bytes or finish.get("sha256") != stat["sha256"]:
        raise RemoteTransferError("direct peer transfer verification failed")
    await _report_transfer_progress(
        progress,
        phase="transferring",
        bytes_transferred=total_bytes,
        total_bytes=total_bytes,
        chunks=1,
        chunk_size=total_bytes,
    )
    return {
        "source": {"machine": src_machine, "path": stat["path"]},
        "destination": {"machine": dst_machine, "path": finish["path"]},
        "bytes": total_bytes,
        "sha256": stat.get("sha256"),
        "chunks": 1,
        "chunk_size": total_bytes,
        "transport": "peer-direct",
    }


def _s3_transfer_client():  # noqa: ANN202
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover - optional dependency.
        raise RuntimeError(
            "object-store transfer requires the 'boto3' package; install local-shell-mcp[s3]"
        ) from exc
    settings = get_settings()
    return boto3.client(
        "s3",
        region_name=settings.remote_transfer_s3_region,
        endpoint_url=settings.remote_transfer_s3_endpoint_url,
    )


async def _delete_s3_transfer_object(client: Any, bucket: str, key: str) -> str | None:
    last_error: str | None = None
    for attempt in range(3):
        try:
            await asyncio.to_thread(client.delete_object, Bucket=bucket, Key=key)
            return None
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < 2:
                await asyncio.sleep(0.05 * (2**attempt))
    with suppress(Exception):
        audit(
            "remote_transfer_object_cleanup_failed",
            bucket=bucket,
            key=key,
            error=last_error,
            attempts=3,
        )
    return last_error


async def _copy_remote_file_via_object_store(
    src_machine: str,
    src_path: str,
    dst_machine: str,
    dst_path: str,
    overwrite: bool,
    progress: TransferProgress | None,
) -> dict:
    settings = get_settings()
    bucket = str(settings.remote_transfer_s3_bucket or "").strip()
    if not bucket:
        raise RuntimeError("remote_transfer_s3_bucket is required for object-store transfer")
    stat = await _remote_transfer_data(
        src_machine, "transfer_stat", {"path": src_path, "sha256": True}
    )
    if stat.get("type") != "file":
        raise ValueError(f"source is not a file: {src_path}")
    total_bytes = int(stat["size"])
    prefix = settings.remote_transfer_s3_prefix.strip("/")
    key = "/".join(part for part in (prefix, "transfers", uuid.uuid4().hex) if part)
    client = await asyncio.to_thread(_s3_transfer_client)
    ttl = int(settings.remote_transfer_s3_presign_ttl_s)
    put_url = await asyncio.to_thread(
        client.generate_presigned_url,
        "put_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=ttl,
        HttpMethod="PUT",
    )
    cleanup_error: str | None = None
    try:
        await _remote_transfer_data(
            src_machine,
            "transfer_put_url",
            {
                "path": src_path,
                "url": put_url,
                "expected_bytes": total_bytes,
                "expected_sha256": stat["sha256"],
                "timeout_s": settings.remote_job_timeout_s,
            },
            settings.remote_job_timeout_s,
        )
        get_url = await asyncio.to_thread(
            client.generate_presigned_url,
            "get_object",
            Params={"Bucket": bucket, "Key": key},
            ExpiresIn=ttl,
            HttpMethod="GET",
        )
        finish = await _remote_transfer_data(
            dst_machine,
            "transfer_get_url",
            {
                "url": get_url,
                "path": dst_path,
                "overwrite": overwrite,
                "expected_bytes": total_bytes,
                "expected_sha256": stat["sha256"],
                "timeout_s": settings.remote_job_timeout_s,
            },
            settings.remote_job_timeout_s,
        )
    finally:
        cleanup_error = await _delete_s3_transfer_object(client, bucket, key)
    await _report_transfer_progress(
        progress,
        phase="transferring",
        bytes_transferred=total_bytes,
        total_bytes=total_bytes,
        chunks=1,
        chunk_size=total_bytes,
    )
    result = {
        "source": {"machine": src_machine, "path": stat["path"]},
        "destination": {"machine": dst_machine, "path": finish["path"]},
        "bytes": total_bytes,
        "sha256": stat.get("sha256"),
        "chunks": 1,
        "chunk_size": total_bytes,
        "transport": "s3-presigned",
    }
    if cleanup_error:
        result["cleanup_error"] = cleanup_error
    return result


async def _copy_remote_file_to_remote(
    src_machine: str,
    src_path: str,
    dst_machine: str,
    dst_path: str,
    overwrite: bool = True,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    settings = get_settings()
    strategy = settings.remote_transfer_strategy
    if strategy == "relay":
        return await _copy_remote_file_via_controller_relay(
            src_machine, src_path, dst_machine, dst_path, overwrite, chunk_size, progress
        )
    if strategy == "direct":
        return await _copy_remote_file_direct(
            src_machine, src_path, dst_machine, dst_path, overwrite, progress
        )
    if strategy == "object_store":
        return await _copy_remote_file_via_object_store(
            src_machine, src_path, dst_machine, dst_path, overwrite, progress
        )

    failures: list[str] = []
    if settings.remote_peer_transfer_enabled:
        try:
            return await _copy_remote_file_direct(
                src_machine, src_path, dst_machine, dst_path, overwrite, progress
            )
        except Exception as exc:
            failures.append(f"peer-direct: {type(exc).__name__}: {exc}")
            audit(
                "remote_transfer_fallback",
                transport="peer-direct",
                source_machine=src_machine,
                destination_machine=dst_machine,
                error=type(exc).__name__,
                message=str(exc),
            )
    if settings.remote_transfer_s3_bucket:
        try:
            return await _copy_remote_file_via_object_store(
                src_machine, src_path, dst_machine, dst_path, overwrite, progress
            )
        except Exception as exc:
            failures.append(f"s3-presigned: {type(exc).__name__}: {exc}")
            audit(
                "remote_transfer_fallback",
                transport="s3-presigned",
                source_machine=src_machine,
                destination_machine=dst_machine,
                error=type(exc).__name__,
                message=str(exc),
            )
    result = await _copy_remote_file_via_controller_relay(
        src_machine, src_path, dst_machine, dst_path, overwrite, chunk_size, progress
    )
    if failures:
        result["fallbacks"] = failures
    return result


async def _remote_cleanup_file(machine: str, path: str) -> None:
    with suppress(Exception):
        await _remote_transfer_data(
            machine, "delete_file_or_dir", {"path": path, "recursive": False}
        )


async def _copy_packed_dir_to_remote(
    pack: dict,
    src_machine: str | None,
    dst_machine: str,
    dst_path: str,
    overwrite: bool,
    chunk_size: int | None,
    progress: TransferProgress | None = None,
) -> dict:
    dst_archive = None
    try:
        dst_archive = await _remote_transfer_data(
            dst_machine, "transfer_alloc_temp_path", {"suffix": ".tar.gz"}
        )
        if src_machine:
            copy_result = await _copy_remote_file_to_remote(
                src_machine,
                pack["archive_path"],
                dst_machine,
                dst_archive["path"],
                True,
                chunk_size,
                progress,
            )
        else:
            copy_result = await _copy_local_file_to_remote(
                pack["archive_path"],
                dst_machine,
                dst_archive["path"],
                True,
                chunk_size,
                progress,
            )
        unpack = await _remote_transfer_data(
            dst_machine,
            "transfer_unpack_archive",
            {
                "archive_path": dst_archive["path"],
                "dst_path": dst_path,
                "overwrite": overwrite,
                "cleanup_archive": True,
            },
        )
    except (asyncio.CancelledError, Exception):
        if dst_archive is not None:
            await _remote_cleanup_file(dst_machine, dst_archive.get("path", ""))
        raise
    finally:
        if src_machine:
            await _remote_cleanup_file(src_machine, pack.get("archive_path", ""))
        else:
            with suppress(Exception):
                delete_path(pack.get("archive_path", ""), False)
    return {
        "source": {"machine": src_machine or "controller", "path": pack["path"]},
        "destination": {"machine": dst_machine, "path": unpack["path"]},
        "archive_bytes": pack["bytes"],
        "archive_sha256": pack["sha256"],
        "chunks": copy_result["chunks"],
        "entries": unpack["entries"],
    }


async def _copy_remote_dir_to_remote(
    src_machine: str,
    src_path: str,
    dst_machine: str,
    dst_path: str,
    overwrite: bool = True,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    await _report_transfer_progress(progress, phase="packing", bytes_transferred=0)
    pack = await _remote_transfer_data(
        src_machine, "transfer_pack_dir", {"path": src_path, "compression": "gz"}
    )
    return await _copy_packed_dir_to_remote(
        pack,
        src_machine,
        dst_machine,
        dst_path,
        overwrite,
        chunk_size,
        progress,
    )


async def _copy_remote_dir_to_local(
    src_machine: str,
    src_path: str,
    destination_path: str,
    overwrite: bool = True,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    await _report_transfer_progress(progress, phase="packing", bytes_transferred=0)
    pack = await _remote_transfer_data(
        src_machine, "transfer_pack_dir", {"path": src_path, "compression": "gz"}
    )
    archive = None
    try:
        archive = await asyncio.to_thread(transfer_alloc_temp_path, ".tar.gz")
        copy_result = await _copy_remote_file_to_local(
            src_machine,
            pack["archive_path"],
            archive["path"],
            True,
            chunk_size,
            progress,
        )
        await _report_transfer_progress(
            progress,
            phase="unpacking",
            bytes_transferred=pack["bytes"],
            total_bytes=pack["bytes"],
            chunks=copy_result["chunks"],
        )
        unpack = await transfer_unpack_archive_async(
            archive["path"], destination_path, overwrite, True
        )
    finally:
        if archive is not None:
            with suppress(Exception):
                delete_path(archive.get("path", ""), False)
        await _remote_cleanup_file(src_machine, pack.get("archive_path", ""))
    return {
        "source": {"machine": src_machine, "path": pack["path"]},
        "destination": {"machine": "controller", "path": unpack["path"]},
        "archive_bytes": pack["bytes"],
        "archive_sha256": pack["sha256"],
        "chunks": copy_result["chunks"],
        "entries": unpack["entries"],
    }


async def _copy_local_dir_to_remote(
    source_path: str,
    dst_machine: str,
    dst_path: str,
    overwrite: bool = True,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    await _report_transfer_progress(progress, phase="packing", bytes_transferred=0)
    pack = await transfer_pack_dir_async(source_path, "gz")
    return await _copy_packed_dir_to_remote(
        pack,
        None,
        dst_machine,
        dst_path,
        overwrite,
        chunk_size,
        progress,
    )


async def _execute_transfer_path(
    source_path: str,
    destination_path: str,
    source_machine: str | None = None,
    destination_machine: str | None = None,
    overwrite: bool = False,
    chunk_size: int | None = None,
    progress: TransferProgress | None = None,
) -> dict:
    if not source_machine and not destination_machine:
        raise ValueError("At least one transfer endpoint must be a remote machine")
    if source_machine:
        source_stat = await _remote_transfer_data(
            source_machine,
            "transfer_stat",
            {"path": source_path, "sha256": False},
        )
    else:
        source_stat = await asyncio.to_thread(transfer_stat, source_path, False)

    source_type = source_stat.get("type")
    if source_type not in {"file", "dir"}:
        raise ValueError(f"Unsupported transfer source type: {source_type}")

    if source_machine and destination_machine:
        operation = (
            _copy_remote_dir_to_remote if source_type == "dir" else _copy_remote_file_to_remote
        )
        arguments = (
            source_machine,
            source_path,
            destination_machine,
            destination_path,
        )
    elif source_machine:
        operation = (
            _copy_remote_dir_to_local if source_type == "dir" else _copy_remote_file_to_local
        )
        arguments = (source_machine, source_path, destination_path)
    else:
        assert destination_machine is not None
        operation = (
            _copy_local_dir_to_remote if source_type == "dir" else _copy_local_file_to_remote
        )
        arguments = (source_path, destination_machine, destination_path)

    result = await operation(
        *arguments,
        overwrite,
        chunk_size,
        progress,
    )
    return {"type": source_type, **result}


_transfer_path = _execute_transfer_path


def _transfer_endpoint(machine: str | None, path: str) -> str:
    return f"{machine or 'controller'}:{path}"


async def _run_transfer_job(context: ManagedJobContext, payload: dict[str, Any]) -> dict[str, Any]:
    source_path = str(payload["source_path"])
    destination_path = str(payload["destination_path"])
    source_machine = payload.get("source_machine")
    destination_machine = payload.get("destination_machine")
    source = _transfer_endpoint(source_machine, source_path)
    destination = _transfer_endpoint(destination_machine, destination_path)
    await context.log(f"transfer started: {source} -> {destination}")
    await context.update_progress(phase="preparing", bytes_transferred=0)

    async def report(fields: dict[str, Any]) -> None:
        await context.update_progress(**fields)
        phase = str(fields.get("phase") or "transferring")
        done = fields.get("bytes_transferred")
        total = fields.get("total_bytes")
        chunks = fields.get("chunks")
        if isinstance(done, int) and isinstance(total, int):
            await context.log(
                f"{phase}: {done}/{total} bytes"
                + (f" in {chunks} chunks" if isinstance(chunks, int) else "")
            )
        else:
            await context.log(phase)

    result = await _execute_transfer_path(
        source_path,
        destination_path,
        source_machine,
        destination_machine,
        bool(payload.get("overwrite", False)),
        payload.get("chunk_size"),
        report,
    )
    completed_bytes = result.get("bytes", result.get("archive_bytes"))
    await context.update_progress(
        phase="completed",
        bytes_transferred=completed_bytes,
        total_bytes=completed_bytes,
        chunks=result.get("chunks"),
    )
    await context.log(f"transfer completed: {source} -> {destination}")
    return result


async def _start_transfer_job(
    source_path: str,
    destination_path: str,
    source_machine: str | None = None,
    destination_machine: str | None = None,
    overwrite: bool = False,
    chunk_size: int | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if not source_machine and not destination_machine:
        raise ValueError("At least one transfer endpoint must be a remote machine")
    if chunk_size is not None:
        normalize_http_chunk_size(chunk_size)
    payload = {
        "source_path": source_path,
        "destination_path": destination_path,
        "source_machine": source_machine,
        "destination_machine": destination_machine,
        "overwrite": overwrite,
        "chunk_size": chunk_size,
    }
    source = _transfer_endpoint(source_machine, source_path)
    destination = _transfer_endpoint(destination_machine, destination_path)
    name = f"transfer-{Path(destination_path).name or 'path'}"
    return await start_managed_job(
        "transfer",
        payload,
        name=name,
        command=f"transfer {source} -> {destination}",
        idempotency_key=idempotency_key,
    )


register_managed_job_handler("transfer", _run_transfer_job)


def _view_image_success_result(
    image: ImageFile,
    path: str,
    machine: str | None,
) -> CallToolResult:
    metadata = ViewImageResult(
        ok=True,
        path=path,
        machine=machine,
        mime_type=image.mime_type,
        bytes=image.size,
    )
    return CallToolResult(
        content=[
            ImageContent(
                type="image",
                data=base64.b64encode(image.data).decode("ascii"),
                mimeType=image.mime_type,
            ),
            TextContent(
                type="text",
                text=f"{path} ({image.mime_type}, {image.size} bytes)",
            ),
        ],
        structuredContent=metadata.model_dump(mode="json"),
    )


def _view_image_error_result(
    path: str,
    machine: str | None,
    exc: Exception,
) -> CallToolResult:
    audit("tool_error", error=repr(exc))
    message = f"{type(exc).__name__}: {exc}"
    metadata = ViewImageResult(
        ok=False,
        path=path,
        machine=machine,
        message=message,
        error_type=type(exc).__name__,
    )
    return CallToolResult(
        content=[TextContent(type="text", text=f"Unable to view image: {message}")],
        structuredContent=metadata.model_dump(mode="json"),
        isError=True,
    )


async def load_image_for_machine(
    path: str,
    machine: str | None = None,
) -> tuple[ImageFile, str]:
    display_path = path
    if machine:
        if not get_settings().remote_enabled:
            raise RuntimeError("Remote workers are disabled")
        stat = await _remote_transfer_data(
            machine,
            "transfer_stat",
            {"path": path, "sha256": False},
        )
        if not isinstance(stat, dict) or stat.get("type") != "file":
            raise ValueError(f"source is not a file: {path}")
        assert_view_image_size(int(stat.get("size") or 0))
        temporary = await asyncio.to_thread(transfer_alloc_temp_path, ".bin")
        temporary_path = temporary["path"]
        try:
            await _copy_remote_file_to_local(
                machine,
                path,
                temporary_path,
                True,
            )
            image = await asyncio.to_thread(read_image, temporary_path)
        finally:
            with suppress(Exception):
                await asyncio.to_thread(delete_path, temporary_path, False)
        display_path = str(stat.get("path") or path)
    else:
        image = await asyncio.to_thread(read_image, path)
        display_path = image.path
    return image, display_path


async def _view_image_result(path: str, machine: str | None = None) -> CallToolResult:
    try:
        image, display_path = await load_image_for_machine(path, machine)
        return _view_image_success_result(image, display_path, machine)
    except Exception as exc:
        return _view_image_error_result(path, machine, exc)


def _bounded_gui_elements(elements: list[Any]) -> list[dict[str, Any]]:
    return bounded_records(
        elements, lambda element: bounded_element(element, model_output=True), GUI_MAX_ELEMENTS_TOTAL_BYTES
    )


_GUI_ELEMENT_DELTA_CACHE = GuiElementDeltaCache()


def _format_gui_state_text(metadata: GuiStateResult) -> str:
    if not metadata.ok:
        return f"Unable to observe GUI state: {metadata.message}"
    window = metadata.window or {}
    bounds = window.get("bounds") or {}
    lines = [
        (
            f"GUI state {metadata.state_id} on {metadata.backend}: "
            f"{window.get('app', '')} — {window.get('title', '')}"
        ),
        (
            "window bounds: "
            f"x={bounds.get('x')} y={bounds.get('y')} "
            f"width={bounds.get('width')} height={bounds.get('height')}"
        ),
        "Coordinates for gui_action are window-relative. Prefer element_id when available.",
    ]
    if metadata.element_delta is not None:
        lines.append(
            "Accessibility delta: " + json.dumps(metadata.element_delta, ensure_ascii=False)
        )
        lines.append(
            "Apply changed/new rows by ID, remove listed IDs, retain other rows from the base. "
            "Keep the remaining order and append new IDs unless element_order is supplied. "
            "All element IDs are valid only with the new state_id."
        )
        lines.extend(json.dumps(element, ensure_ascii=False) for element in metadata.elements)
        return "\n".join(lines)
    if metadata.elements:
        lines.append("Accessibility elements:")
        for element in metadata.elements:
            eb = element.get("bounds") or {}
            name = str(element.get("name") or "").replace("\n", " ")
            if len(name) > 160:
                name = name[:157] + "..."
            flags = [
                label for key, label in (
                    ("focused", "focused"), ("editable", "editable"), ("offscreen", "offscreen")
                ) if element.get(key) is True
            ]
            if element.get("enabled") is False:
                flags.append("disabled")
            if element.get("actionable") is False:
                flags.append("not actionable")
            suffix = f" [{', '.join(flags)}]" if flags else ""
            if element.get("actions"):
                suffix += " actions=" + json.dumps(element["actions"], ensure_ascii=False)
            if "depth" in element:
                suffix += f" depth={element['depth']}"
            lines.append(
                f"[{element.get('id')}] {element.get('role', '')} {name!r} "
                f"@({eb.get('x')},{eb.get('y')},{eb.get('width')},{eb.get('height')}){suffix}"
            )
    return "\n".join(lines)


def _gui_state_call_result(
    data: dict[str, Any],
    machine: str | None,
    image: ImageFile | None,
    *,
    delta_scope: tuple[Any, ...] | None = None,
    previous_state_id: str | None = None,
) -> CallToolResult:
    metadata = GuiStateResult(
        ok=True,
        machine=machine,
        backend=str(data.get("backend") or "") or None,
        state_id=str(data.get("state_id") or "") or None,
        state_ttl_s=float(data.get("state_ttl_s") or 0) or None,
        window=bounded_window(data["window"], model_output=True)
        if isinstance(data.get("window"), dict)
        else None,
        elements=_bounded_gui_elements(data.get("elements"))
        if isinstance(data.get("elements"), list)
        else [],
        capabilities=(
            data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {}
        ),
        screenshot=image is not None,
        mime_type=image.mime_type if image is not None else None,
        bytes=image.size if image is not None else None,
    )
    if delta_scope is not None and metadata.state_id and metadata.window is not None:
        scope = (*delta_scope, metadata.backend, metadata.window.get("id"), metadata.window.get("pid"))
        metadata.elements, metadata.element_delta = _GUI_ELEMENT_DELTA_CACHE.observe(
            metadata.state_id, scope, metadata.elements, previous_state_id
        )
    content: list[ImageContent | TextContent] = [
        TextContent(type="text", text=_format_gui_state_text(metadata))
    ]
    if image is not None:
        content.insert(
            0,
            ImageContent(
                type="image",
                data=base64.b64encode(image.data).decode("ascii"),
                mimeType=image.mime_type,
            ),
        )
    return CallToolResult(
        content=content,
        structuredContent=metadata.model_dump(
            mode="json", exclude={"element_delta"} if metadata.element_delta is None else set()
        ),
    )


def _gui_state_error_result(machine: str | None, exc: Exception) -> CallToolResult:
    audit("tool_error", error=repr(exc))
    message = f"{type(exc).__name__}: {exc}"
    metadata = GuiStateResult(
        ok=False,
        machine=machine,
        message=message,
        error_type=type(exc).__name__,
    )
    return CallToolResult(
        content=[TextContent(type="text", text=f"Unable to observe GUI state: {message}")],
        structuredContent=metadata.model_dump(mode="json", exclude={"element_delta"}),
        isError=True,
    )


def _gui_temp_path(path: str, *, must_exist: bool) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = get_settings().workspace_root / candidate
    root = temp_dir().resolve(strict=False)
    parent = candidate.parent.resolve(strict=False)
    if parent != root:
        raise ValueError("GUI screenshot path is outside the internal temp directory")
    resolved = candidate.resolve(strict=must_exist)
    if resolved.parent != root:
        raise ValueError("GUI screenshot path escapes the internal temp directory")
    return resolved


def _read_gui_temp_image(path: str) -> ImageFile:
    resolved = _gui_temp_path(path, must_exist=True)
    if not resolved.is_file():
        raise IsADirectoryError(str(resolved))
    expected_size = resolved.stat().st_size
    assert_view_image_size(expected_size)
    with resolved.open("rb") as handle:
        data = handle.read(MAX_VIEW_IMAGE_BYTES + 1)
    assert_view_image_size(len(data))
    image_format, mime_type = detect_image_type(data[:16])
    return ImageFile(
        path=relative_display(resolved),
        data=data,
        format=image_format,
        mime_type=mime_type,
        size=len(data),
    )


def _delete_gui_temp_file(path: str) -> None:
    candidate = _gui_temp_path(path, must_exist=False)
    try:
        candidate.unlink(missing_ok=True)
    finally:
        release_temp_file_lease(candidate)


def _remote_inline_gui_image(data: dict[str, Any], screenshot_path: str) -> ImageFile | None:
    encoded = data.pop("screenshot_inline_b64", None)
    raw_size = data.pop("screenshot_inline_size", None)
    if encoded is None:
        return None
    if not isinstance(encoded, str):
        raise RuntimeError("Remote GUI screenshot inline payload is invalid")
    try:
        payload = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise RuntimeError("Remote GUI screenshot inline payload is invalid") from exc
    assert_view_image_size(len(payload))
    if raw_size is not None and int(raw_size) != len(payload):
        raise RuntimeError("Remote GUI screenshot inline size does not match payload")
    image_format, mime_type = detect_image_type(payload[:16])
    return ImageFile(
        path=screenshot_path,
        data=payload,
        format=image_format,
        mime_type=mime_type,
        size=len(payload),
    )


async def _gui_frame_data(
    window_id: str,
    machine: str | None,
) -> tuple[dict[str, Any], ImageFile]:
    screenshot_path: str | None = None
    observation_id = ""
    delivered = False

    if machine:
        if not get_settings().remote_enabled:
            raise RuntimeError("Remote workers are disabled")
        data = await _remote_worker_data(
            machine,
            "gui_frame",
            {"window_id": window_id},
            210,
        )
        if not isinstance(data, dict):
            raise RuntimeError("Remote gui_frame returned invalid data")
        screenshot_path = str(data.get("screenshot_path")) if data.get("screenshot_path") else None
        observation_id = str(data.get("observation_id") or "")
        if not screenshot_path:
            if observation_id:
                with suppress(Exception):
                    await _discard_remote_gui_frame_once(
                        machine,
                        window_id,
                        observation_id,
                    )
            raise RuntimeError("Remote gui_frame returned no screenshot")
        if not observation_id:
            with suppress(Exception):
                await _remote_transfer_data(
                    machine,
                    "transfer_gui_temp_delete",
                    {"path": screenshot_path},
                    30,
                )
            raise RuntimeError("Remote gui_frame returned no observation_id")
        keepalive: asyncio.Task[None] | None = None
        try:
            keepalive = asyncio.create_task(
                _refresh_remote_gui_frame_lease(
                    machine,
                    window_id,
                    observation_id,
                )
            )
            image = _remote_inline_gui_image(data, screenshot_path)
            if image is None:
                local_path = await asyncio.to_thread(_controller_gui_staging_path)
                try:
                    await _copy_remote_gui_temp_to_local(machine, screenshot_path, local_path)
                    image = await asyncio.to_thread(read_image, local_path)
                finally:
                    with suppress(Exception):
                        await asyncio.to_thread(delete_path, local_path, False)
            refreshed = await _refresh_remote_gui_frame_once(
                machine,
                window_id,
                observation_id,
            )
            result = dict(data)
            result["observation_ttl_s"] = float(refreshed.get("observation_ttl_s") or 0)
            result.pop("screenshot_path", None)
            delivered = True
            return result, image
        finally:
            if keepalive is not None:
                keepalive.cancel()
                with suppress(BaseException):
                    await keepalive
            if screenshot_path:
                with suppress(Exception):
                    await _remote_transfer_data(
                        machine,
                        "transfer_gui_temp_delete",
                        {"path": screenshot_path},
                        30,
                    )
            if not delivered and observation_id:
                with suppress(Exception):
                    await _discard_remote_gui_frame_once(
                        machine,
                        window_id,
                        observation_id,
                    )

    manager = get_gui_manager()
    data = await manager.frame(window_id)
    screenshot_path = str(data.get("screenshot_path") or "")
    observation_id = str(data.get("observation_id") or "")
    if not screenshot_path:
        if observation_id:
            with suppress(Exception):
                await manager.discard_frame_observation(
                    window_id,
                    observation_id,
                )
        raise RuntimeError("Local gui_frame returned no screenshot")
    if not observation_id:
        with suppress(Exception):
            await asyncio.to_thread(_delete_gui_temp_file, screenshot_path)
        raise RuntimeError("Local gui_frame returned no observation_id")
    try:
        image = await asyncio.to_thread(_read_gui_temp_image, screenshot_path)
        refreshed = await manager.refresh_frame_observation(
            window_id,
            observation_id,
        )
        result = dict(data)
        result["observation_ttl_s"] = float(refreshed.get("observation_ttl_s") or 0)
        result.pop("screenshot_path", None)
        delivered = True
        return result, image
    finally:
        if screenshot_path:
            with suppress(Exception):
                await asyncio.to_thread(_delete_gui_temp_file, screenshot_path)
        if not delivered and observation_id:
            with suppress(Exception):
                await manager.discard_frame_observation(
                    window_id,
                    observation_id,
                )


_REMOTE_GUI_STATE_REFRESH_INTERVAL_S = 10.0


async def _refresh_remote_gui_frame_lease(
    machine: str,
    window_id: str,
    observation_id: str,
) -> None:
    while True:
        await asyncio.sleep(_REMOTE_GUI_STATE_REFRESH_INTERVAL_S)
        refreshed = await _remote_worker_data(
            machine,
            "gui_frame_refresh",
            {"window_id": window_id, "observation_id": observation_id},
            30,
        )
        if not isinstance(refreshed, dict):
            raise RuntimeError("Remote gui_frame_refresh returned invalid data")


async def _refresh_remote_gui_frame_once(
    machine: str,
    window_id: str,
    observation_id: str,
) -> dict[str, Any]:
    refreshed = await _remote_worker_data(
        machine,
        "gui_frame_refresh",
        {"window_id": window_id, "observation_id": observation_id},
        30,
    )
    if not isinstance(refreshed, dict):
        raise RuntimeError("Remote gui_frame_refresh returned invalid data")
    return refreshed


async def _discard_remote_gui_state_once(
    machine: str,
    window_id: str,
    state_id: str,
) -> None:
    discarded = await _remote_worker_data(
        machine,
        "gui_state_discard",
        {"window_id": window_id, "state_id": state_id},
        30,
    )
    if not isinstance(discarded, dict):
        raise RuntimeError("Remote gui_state_discard returned invalid data")


async def _discard_remote_gui_frame_once(
    machine: str,
    window_id: str,
    observation_id: str,
) -> None:
    discarded = await _remote_worker_data(
        machine,
        "gui_frame_discard",
        {"window_id": window_id, "observation_id": observation_id},
        30,
    )
    if not isinstance(discarded, dict):
        raise RuntimeError("Remote gui_frame_discard returned invalid data")


def _gui_handoff_now() -> float:
    return time.monotonic()


async def _gui_state_result(
    window_id: str,
    *,
    screenshot: bool,
    include_elements: bool,
    max_elements: int,
    max_depth: int,
    machine: str | None,
    previous_state_id: str | None = None,
) -> CallToolResult:
    image: ImageFile | None = None
    screenshot_path: str | None = None
    state_id = ""
    delivered = False
    manager = None
    remote_handoff_started: float | None = None
    remote_initial_ttl_s = 0.0
    try:
        args = {
            "window_id": window_id,
            "screenshot": screenshot,
            "include_elements": include_elements,
            "max_elements": max_elements,
            "max_depth": max_depth,
        }
        if machine:
            if not get_settings().remote_enabled:
                raise RuntimeError("Remote workers are disabled")
            data = await _remote_worker_data(machine, "gui_state", args, 210)
            if not isinstance(data, dict):
                raise RuntimeError("Remote gui_state returned invalid data")
            state_id = str(data.get("state_id") or "")
            if not state_id:
                raise RuntimeError("Remote gui_state returned no state_id")
            raw_state_ttl = data.get("state_ttl_s")
            if raw_state_ttl is not None:
                try:
                    remote_initial_ttl_s = float(raw_state_ttl)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError("Remote gui_state returned invalid state_ttl_s") from exc
                if remote_initial_ttl_s <= 0:
                    raise RuntimeError(
                        "Remote GUI state expired before controller handoff; call gui_state again"
                    )
                remote_handoff_started = _gui_handoff_now()
            screenshot_path = (
                str(data.get("screenshot_path")) if data.get("screenshot_path") else None
            )
            if screenshot_path:
                image = _remote_inline_gui_image(data, screenshot_path)
                if image is None:
                    local_path = await asyncio.to_thread(_controller_gui_staging_path)
                    try:
                        await _copy_remote_gui_temp_to_local(machine, screenshot_path, local_path)
                        image = await asyncio.to_thread(read_image, local_path)
                    finally:
                        with suppress(Exception):
                            await asyncio.to_thread(delete_path, local_path, False)
                try:
                    await _remote_transfer_data(
                        machine,
                        "transfer_gui_temp_delete",
                        {"path": screenshot_path},
                        30,
                    )
                except Exception:
                    pass
                else:
                    screenshot_path = None
            if remote_handoff_started is not None:
                handoff_elapsed_s = max(0.0, _gui_handoff_now() - remote_handoff_started)
                remaining_ttl_s = remote_initial_ttl_s - handoff_elapsed_s
                if remaining_ttl_s <= 0:
                    raise RuntimeError(
                        "Remote GUI state expired during controller handoff; call gui_state again"
                    )
                data["state_ttl_s"] = remaining_ttl_s
        else:
            manager = get_gui_manager()
            data = await manager.snapshot(**args)
            state_id = str(data.get("state_id") or "")
            if not state_id:
                raise RuntimeError("Local gui_state returned no state_id")
            screenshot_path = (
                str(data.get("screenshot_path")) if data.get("screenshot_path") else None
            )
            if screenshot_path:
                image = await asyncio.to_thread(_read_gui_temp_image, screenshot_path)
            refreshed = await manager.refresh_state(window_id, state_id)
            data["state_ttl_s"] = float(refreshed.get("state_ttl_s") or 0)

        result_data = dict(data)
        result_data.pop("screenshot_path", None)
        result_data.pop("screenshot_inline_b64", None)
        result_data.pop("screenshot_inline_size", None)
        result = _gui_state_call_result(
            result_data, machine, image,
            delta_scope=(
                _current_principal_subject(), machine, window_id, max_elements, max_depth
            ) if include_elements else None,
            previous_state_id=previous_state_id,
        )
        delivered = True
        return result
    except Exception as exc:
        return _gui_state_error_result(machine, exc)
    finally:
        if machine and screenshot_path:
            with suppress(Exception):
                await _remote_transfer_data(
                    machine,
                    "transfer_gui_temp_delete",
                    {"path": screenshot_path},
                    30,
                )
        elif not machine and screenshot_path:
            with suppress(Exception):
                await asyncio.to_thread(_delete_gui_temp_file, screenshot_path)
        if not delivered and state_id:
            if machine:
                with suppress(Exception):
                    await _discard_remote_gui_state_once(
                        machine,
                        window_id,
                        state_id,
                    )
            elif manager is not None:
                with suppress(Exception):
                    await manager.discard_state(window_id, state_id)


def _read_audit_tail_entries(lines: int = 100) -> dict:
    settings = get_settings()
    line_limit = max(1, min(lines, 1000))
    max_bytes = max(1, settings.max_audit_tail_bytes)
    if settings.state_backend != "file":
        stored = get_state_store().read_bytes("audit.jsonl") or b""
        bytes_read = min(len(stored), max_bytes)
        content_bytes = stored[-bytes_read:]
        if bytes_read < len(stored):
            newline = content_bytes.find(b"\n")
            if newline >= 0:
                content_bytes = content_bytes[newline + 1 :]
        content = content_bytes.decode("utf-8", errors="replace").splitlines()[-line_limit:]
        entries = []
        for line in content:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                entries.append({"raw": line})
        return {
            "entries": entries,
            "bytes_read": bytes_read,
            "truncated_bytes": max(0, len(stored) - bytes_read),
        }

    path = settings.audit_log_path
    if not path.exists():
        return {"entries": []}

    chunks: list[bytes] = []
    bytes_read = 0
    newline_count = 0
    with path.open("rb") as fh:
        fh.seek(0, 2)
        position = fh.tell()
        while position > 0 and bytes_read < max_bytes and newline_count <= line_limit:
            read_size = min(8192, position, max_bytes - bytes_read)
            position -= read_size
            fh.seek(position)
            chunk = fh.read(read_size)
            chunks.append(chunk)
            bytes_read += len(chunk)
            newline_count += chunk.count(b"\n")

    content = (
        b"".join(reversed(chunks)).decode("utf-8", errors="replace").splitlines()[-line_limit:]
    )
    entries = []
    for line in content:
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            entries.append({"raw": line})
    return {
        "entries": entries,
        "bytes_read": bytes_read,
        "truncated_bytes": max(0, path.stat().st_size - bytes_read),
    }


async def _remote_call(
    settings: Any,
    machine: str,
    tool: str,
    args: dict,
    timeout_s: int | None = None,
    *,
    execution_timeout_s: float | None = None,
) -> ToolResult:
    try:
        if not settings.remote_enabled:
            raise RuntimeError("Remote workers are disabled")
        rpc_timeout_s: float | None = None
        if timeout_s is not None:
            rpc_timeout_s = float(timeout_s)
        elif execution_timeout_s is None:
            if tool.startswith("transfer_"):
                rpc_timeout_s = float(settings.remote_peer_transfer_timeout_s)
            elif tool in {"job_start", "job_stop", "job_retry", "shell_start", "shell_send", "shell_kill"}:
                rpc_timeout_s = max(180.0, REMOTE_QUEUE_TIMEOUT_S + REMOTE_RESULT_GRACE_S)
            elif tool.startswith("browser_"):
                rpc_timeout_s = 300.0
            else:
                rpc_timeout_s = min(
                    max(120.0, REMOTE_QUEUE_TIMEOUT_S + REMOTE_RESULT_GRACE_S),
                    float(settings.remote_job_timeout_s),
                )
        result = await remote_manager().call(
            machine,
            tool,
            args,
            execution_timeout_s=execution_timeout_s,
            rpc_timeout_s=rpc_timeout_s,
        )
        data = result.get("data") if isinstance(result, dict) else None
        failed_status = isinstance(data, dict) and data.get("status") in {
            "error",
            "not_found",
            "executable_not_found",
        }
        if not result.get("ok", False) or failed_status:
            if not isinstance(data, dict):
                data = {
                    "status": "error",
                    "error_type": "remote_error",
                    "message": result.get("message", "remote job failed"),
                }
            return _error_call_result(
                data,
                result.get("message") or data.get("message") or "Remote tool failed",
            )
        return result
    except Exception as exc:
        return _handled_error(exc)


def _register_environment_tools(
    mcp: FastMCP, settings: Any, read_only_tool: ToolAnnotations
) -> None:
    shell_read_meta = _oauth_meta(["shell:read"])

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def environment_get(machine: str | None = None, verbose: bool = False) -> ToolResult:
        """Return version, workspace, auth, policy, and environment information locally or on a remote machine. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(settings, machine, "environment_info", {})
        try:
            public_settings = safe_settings_dump(settings)
            public_settings["default_timeout_s"] = PUBLIC_RUN_SHELL_DEFAULT_TIMEOUT_S
            public_settings["max_timeout_s"] = PUBLIC_RUN_SHELL_TIMEOUT_CAP_S
            result = await run_shell(
                environment_probe_command(), cwd=".", timeout_s=ENVIRONMENT_PROBE_TIMEOUT_S
            )
            return _ok(
                {
                    "version": get_version_info(),
                    "settings": public_settings,
                    "persistent_shell": persistent_shell_backend_info(),
                    "probe": result.model_dump(),
                }
            )
        except Exception as exc:
            return _handled_error(exc)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def skill_list(verbose: bool = False) -> ToolResult:
        """List installed agent skills without loading their instructions. The MCP tool surface stays fixed; adding or removing skill directories is reflected on the next call. Use verbose=true to include full diagnostic metadata."""
        return await _tool_call(asyncio.to_thread, list_skills, settings)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def skill_load(name: str, verbose: bool = False) -> ToolResult:
        """Load one installed agent skill by the exact name returned from skill_list. Returns SKILL.md instructions plus related file paths. Use verbose=true to include full diagnostic metadata."""
        return await _tool_call(asyncio.to_thread, load_skill, name, settings)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def skill_read(name: str, path: str) -> ToolResult:
        """Read one related text file from an installed Skill."""
        return await _tool_call(asyncio.to_thread, read_skill, name, path, settings)


def _register_command_tools(mcp: FastMCP, settings: Any) -> None:
    shell_execute_meta = _oauth_meta(["shell:read", "shell:execute"])

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def run_shell(
        command: str,
        cwd: str = ".",
        timeout_s: int | None = None,
        max_output_bytes: int | None = None,
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
        persist_on_timeout: bool = False,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        """Run a shell command locally or remotely for builds, tests, package managers, and Git. For long-running, interactive, or streaming processes, use shell_start or job_start. Optional purpose/explanation fields state why it runs. With persist_on_timeout=true (default false), start one tracked job and wait up to timeout_s; if still running, return its job_id without rerunning the command. Persistent-job output combines stdout and stderr. Absent timed_out, truncated or persisted means false; absent stderr means empty. A successful exit_code=0 implies data.ok=true."""
        _audit_tool_purpose("run_shell", purpose, explanation)
        if machine:
            return await _remote_call(
                settings,
                machine,
                "run_shell_persist_tool" if persist_on_timeout else "run_shell_tool",
                {
                    "command": command,
                    "cwd": cwd,
                    "timeout_s": timeout_s,
                    "max_output_bytes": max_output_bytes,
                    **({"idempotency_key": idempotency_key} if persist_on_timeout and idempotency_key else {}),
                },
                execution_timeout_s=public_run_shell_timeout(timeout_s) + (30 if persist_on_timeout else 0),
            )
        try:
            if persist_on_timeout:
                kwargs = {"idempotency_key": idempotency_key} if idempotency_key else {}
                return _ok(await run_job_with_timeout(command, cwd, timeout_s, max_output_bytes,
                                                      **kwargs))
            return _ok(
                (await public_run_shell(command, cwd, timeout_s, max_output_bytes)).model_dump()
            )
        except Exception as exc:
            return _handled_error(exc)

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def run_python(
        code: str,
        cwd: str = ".",
        timeout_s: int = 60,
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
        persist_on_timeout: bool = False,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        """Write and run Python locally or remotely. persist_on_timeout=true (default false) keeps the same tracked job running and returns job_id when timeout_s expires; query it with job_tail/job_list. Persistent-job output combines stdout and stderr. Absent timed_out, truncated or persisted means false; absent stderr means empty. A successful exit_code=0 implies data.ok=true."""
        _audit_tool_purpose("run_python", purpose, explanation)
        if machine:
            return await _remote_call(
                settings,
                machine,
                "run_python_persist_tool" if persist_on_timeout else "run_python_tool",
                {"code": code, "cwd": cwd, "timeout_s": public_run_shell_timeout(timeout_s),
                 **({"idempotency_key": idempotency_key} if persist_on_timeout and idempotency_key else {})},
                execution_timeout_s=public_run_shell_timeout(timeout_s) + (30 if persist_on_timeout else 0),
            )
        if persist_on_timeout:
            if idempotency_key:
                return await _tool_call(_run_python, code, cwd, timeout_s, True, idempotency_key)
            return await _tool_call(_run_python, code, cwd, timeout_s, True)
        return await _tool_call(_run_python, code, cwd, timeout_s)


def _register_shell_tools(mcp: FastMCP, settings: Any, read_only_tool: ToolAnnotations) -> None:
    shell_read_meta = _oauth_meta(["shell:read"])
    shell_execute_meta = _oauth_meta(["shell:read", "shell:execute"])

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def shell_start(
        cwd: str = ".",
        name: str | None = None,
        command: str | None = None,
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        """Start a persistent interactive shell locally or on a remote machine. Reuse idempotency_key when retrying an ambiguous request."""
        _audit_tool_purpose("shell_start", purpose, explanation)
        if machine:
            return await _remote_call(
                settings,
                machine,
                "shell_start",
                {"cwd": cwd, "name": name, "command": command, "idempotency_key": idempotency_key},
            )
        return await _tool_call(start_shell, cwd, name, command, idempotency_key)

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def shell_send(
        session_id: str,
        input_text: str,
        enter: bool = True,
        machine: str | None = None,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        """Send input to a persistent local or remote shell session. Reuse idempotency_key when retrying an ambiguous request."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "shell_send",
                {"session_id": session_id, "input_text": input_text, "enter": enter, "idempotency_key": idempotency_key},
            )
        return await _tool_call(send_shell, session_id, input_text, enter, idempotency_key)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def shell_read(
        session_id: str,
        lines: int = 200,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Read recent output from a persistent local or remote shell session. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "shell_read",
                {"session_id": session_id, "lines": lines},
            )
        return await _tool_call(read_shell, session_id, lines)

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def shell_stop(
        session_id: str,
        machine: str | None = None,
        idempotency_key: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Terminate a persistent local or remote shell session. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(
                settings, machine, "shell_kill",
                {"session_id": session_id, "idempotency_key": idempotency_key},
            )
        return await _tool_call(kill_shell, session_id, idempotency_key)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def shell_list(machine: str | None = None, verbose: bool = False) -> ToolResult:
        """List persistent shell sessions locally or on a remote machine. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(settings, machine, "shell_list", {})
        return await _tool_call(list_shells)


def _register_job_tools(mcp: FastMCP, settings: Any, read_only_tool: ToolAnnotations) -> None:
    shell_read_meta = _oauth_meta(["shell:read"])
    shell_execute_meta = _oauth_meta(["shell:read", "shell:execute"])

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def job_start(
        command: str,
        cwd: str = ".",
        name: str | None = None,
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        """Start a tracked job. Reuse idempotency_key when retrying an ambiguous request."""
        _audit_tool_purpose("job_start", purpose, explanation)
        if machine:
            return await _remote_call(
                settings,
                machine,
                "job_start",
                {"command": command, "cwd": cwd, "name": name, "idempotency_key": idempotency_key},
            )
        return await _tool_call(start_job, command, cwd, name, idempotency_key)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def job_list(
        include_finished: bool = True,
        limit: int = JOB_LIST_DEFAULT_LIMIT,
        offset: int = 0,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """List compact job summaries, newest active first. Paginate with next_offset; JSON data payload is capped at 32 KiB. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "job_list",
                {"include_finished": include_finished, "limit": limit, "offset": offset},
            )
        return await _tool_call(list_jobs, include_finished, limit, offset)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def job_get(
        job_id: str,
        machine: str | None = None,
    ) -> ToolResult:
        """Get the complete metadata of one tracked job, including full command, progress and result."""
        if machine:
            return await _remote_call(settings, machine, "job_get", {"job_id": job_id})
        return await _tool_call(get_job, job_id)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def job_tail(
        job_id: str,
        lines: int = 200,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Read recent output and status for a tracked job. Use verbose=true or job_get for full metadata; absent log_truncated means false."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "job_tail",
                {"job_id": job_id, "lines": lines},
            )
        return await _tool_call(tail_job, job_id, lines)

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def job_stop(
        job_id: str,
        machine: str | None = None,
    ) -> ToolResult:
        """Stop a tracked local or remote job."""
        if machine:
            return await _remote_call(settings, machine, "job_stop", {"job_id": job_id})
        return await _tool_call(stop_job, job_id)

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def job_retry(
        job_id: str,
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        """Retry a tracked job. Reuse idempotency_key when retrying an ambiguous request."""
        _audit_tool_purpose("job_retry", purpose, explanation)
        if machine:
            return await _remote_call(
                settings, machine, "job_retry",
                {"job_id": job_id, "idempotency_key": idempotency_key},
            )
        return await _tool_call(retry_job, job_id, idempotency_key)


def _register_workspace_read_tools(
    mcp: FastMCP, settings: Any, read_only_tool: ToolAnnotations
) -> None:
    shell_read_meta = _oauth_meta(["shell:read"])

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def file_list(
        path: str = ".",
        recursive: bool = False,
        max_entries: int = 500,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """List files and directories locally or on a remote machine. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "list_files",
                {
                    "path": path,
                    "recursive": recursive,
                    "max_entries": max_entries,
                },
            )
        return await _tool_call(asyncio.to_thread, list_dir, path, recursive, max_entries)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def file_tree(
        cwd: str = ".",
        depth: int = 3,
        max_entries: int = 500,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Return a compact directory tree locally or on a remote machine. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "tree_view",
                {"cwd": cwd, "depth": depth, "max_entries": max_entries},
            )
        return await _tool_call(tree, cwd, depth, max_entries)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def file_glob(
        pattern: str,
        cwd: str = ".",
        max_results: int = 500,
        machine: str | None = None,
    ) -> ToolResult:
        """Find paths by glob locally or on a remote machine."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "glob_search",
                {"pattern": pattern, "cwd": cwd, "max_results": max_results},
            )
        try:
            return _ok({"paths": await asyncio.to_thread(glob_paths, pattern, cwd, max_results)})
        except Exception as exc:
            return _handled_error(exc)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def file_grep(
        query: str,
        cwd: str = ".",
        glob: str | None = None,
        regex: bool = True,
        case_sensitive: bool = True,
        max_results: int | None = None,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Search file contents locally or on a remote machine. Use verbose=true to include full diagnostic metadata."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "grep_search",
                {
                    "query": query,
                    "cwd": cwd,
                    "glob": glob,
                    "regex": regex,
                    "case_sensitive": case_sensitive,
                    "max_results": max_results,
                },
            )
        return await _tool_call(grep, query, cwd, glob, regex, case_sensitive, max_results)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def file_read(
        path: str | list[str],
        start_line: int | None = None,
        end_line: int | None = None,
        binary_preview: str | None = None,
        binary_preview_bytes: int = 256,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Read one file or a list of files locally or on a remote machine. Use verbose=true to include full diagnostic metadata."""
        args = {
            "path": path,
            "start_line": start_line,
            "end_line": end_line,
            "binary_preview": binary_preview,
            "binary_preview_bytes": binary_preview_bytes,
        }
        if machine:
            return await _remote_call(settings, machine, "read_file", args)
        return await _tool_call(
            asyncio.to_thread,
            read_texts,
            path,
            start_line,
            end_line,
            binary_preview,
            binary_preview_bytes,
        )

    @mcp.tool(structured_output=False, annotations=read_only_tool, meta=shell_read_meta)
    async def image_view(
        path: str,
        machine: str | None = None,
    ) -> CallToolResult:
        """View a PNG, JPEG, GIF, or WebP file as native MCP image content locally or on a remote machine. Use this instead of file_read when visual inspection is needed. Remote images reuse the existing file-transfer protocol, so the worker does not need a new image-specific RPC."""
        return await _view_image_result(path, machine)


def _register_gui_tools(
    mcp: FastMCP,
    settings: Any,
) -> None:
    shell_execute_meta = _oauth_meta(["shell:read", "shell:execute"])

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def gui_list(machine: str | None = None) -> ToolResult:
        """List visible desktop application windows and GUI backend capabilities locally or remotely."""
        require_current_scopes(("shell:read", "shell:execute"))
        if machine:
            return await _remote_call(
                settings,
                machine,
                "gui_list",
                {"_allow_dependency_install": True},
                210,
            )
        return await _tool_call(get_gui_manager().list_windows)

    @mcp.tool(structured_output=False, meta=shell_execute_meta)
    async def gui_state(
        window_id: str,
        screenshot: bool = True,
        include_elements: bool = True,
        max_elements: int = 300,
        max_depth: int = 12,
        machine: str | None = None,
        previous_state_id: str | None = None,
    ) -> CallToolResult:
        """Observe one desktop window before acting. Returns its accessibility elements plus an optional native MCP screenshot and a short-lived state_id. Prefer element_id actions; coordinate actions are relative to the observed window and are rejected if the window moved or resized. Pass previous_state_id to request an accessibility delta against a retained observation; if unavailable or not smaller, returns a full observation. Always use the new state_id for actions."""
        require_current_scopes(("shell:read", "shell:execute"))
        return await _gui_state_result(
            window_id,
            screenshot=screenshot,
            include_elements=include_elements,
            max_elements=max_elements,
            max_depth=max_depth,
            machine=machine,
            previous_state_id=previous_state_id,
        )

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def gui_action(
        window_id: str,
        state_id: str,
        actions: list[GuiAction],
        machine: str | None = None,
    ) -> ToolResult:
        """Execute GUI actions against a fresh gui_state observation locally or remotely. The state_id is single-use. Prefer semantic element_id targeting; raw x/y coordinates are window-relative. Supported actions: click, double_click, right_click, move, scroll, drag, type, key, set_value, focus. Element-targeted click prefers native accessibility operations (activation, selection or expansion/collapse). Observe again after interface changes instead of waiting inside an action batch."""
        payload = [action.model_dump(exclude_none=True) for action in actions]
        args = {"window_id": window_id, "state_id": state_id, "actions": payload}
        if machine:
            return await _remote_call(settings, machine, "gui_action", args, 210)
        return await _tool_call(get_gui_manager().act, window_id, state_id, payload)


def _register_download_tools(mcp: FastMCP, read_only_tool: ToolAnnotations) -> None:
    file_share_meta = _oauth_meta(["shell:read", "file:share"])

    @mcp.tool(structured_output=True, meta=file_share_meta)
    async def link_create(
        path: str,
        ttl_s: int | None = None,
        filename: str | None = None,
        max_downloads: int | None = None,
        inline: bool = False,
    ) -> ToolResult:
        """Create a temporary browser-accessible URL for a local file. By default the response is an attachment download; set inline=true when the file should render directly in a browser or Markdown image. Links are public bearer URLs protected by a high-entropy token, TTL, optional download-count limit, and explicit revocation."""
        return await _tool_call(
            asyncio.to_thread,
            create_share_link,
            path,
            ttl_s,
            filename,
            max_downloads,
            inline,
        )

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=file_share_meta)
    async def link_list(include_expired: bool = False) -> ToolResult:
        """List generated local file download URLs."""
        return await _tool_call(asyncio.to_thread, list_share_links, include_expired)

    @mcp.tool(structured_output=True, meta=file_share_meta)
    async def link_revoke(token: str) -> ToolResult:
        """Revoke a generated local file download URL."""
        return await _tool_call(asyncio.to_thread, revoke_share_link, token)


def _register_workspace_write_tools(mcp: FastMCP, settings: Any) -> None:
    shell_write_meta = _oauth_meta(["shell:read", "shell:write"])
    patch_meta = _oauth_meta(["shell:read", "shell:write"])
    transfer_meta = _oauth_meta(["remote:use", "shell:read", "shell:write"])

    @mcp.tool(structured_output=True, meta=shell_write_meta)
    async def file_write(
        path: str,
        content: str,
        overwrite: bool = True,
        encoding: Literal["utf-8", "base64"] = "utf-8",
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
    ) -> ToolResult:
        """Write a UTF-8 text file or base64-encoded binary file locally or remotely."""
        _audit_tool_purpose("file_write", purpose, explanation)
        if machine:
            return await _remote_call(
                settings,
                machine,
                "write_file",
                {
                    "path": path,
                    "content": content,
                    "overwrite": overwrite,
                    "encoding": encoding,
                },
            )
        if encoding == "utf-8":
            return await _tool_call(asyncio.to_thread, write_text, path, content, overwrite)
        return await _tool_call(
            asyncio.to_thread, write_content, path, content, overwrite, None, encoding
        )

    @mcp.tool(structured_output=True, meta=shell_write_meta)
    async def file_edit(
        path: str,
        edits: list[TextEdit],
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
    ) -> ToolResult:
        """Apply one or more exact-text edits to one local or remote file. Each edits entry contains old, new, and optional replace_all; old must match exactly, including whitespace and indentation."""
        _audit_tool_purpose("file_edit", purpose, explanation)
        edit_payloads = [edit.model_dump() for edit in edits]
        if machine:
            return await _remote_call(
                settings,
                machine,
                "edit_file",
                {"path": path, "edits": edit_payloads},
            )
        return await _tool_call(asyncio.to_thread, edit_text, path, edit_payloads)

    @mcp.tool(structured_output=True, meta=shell_write_meta)
    async def file_delete(
        path: str,
        recursive: bool = False,
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
    ) -> ToolResult:
        """Delete a local or remote file or directory. recursive=false deletes files or empty directories; recursive=true is required for non-empty directories and should be used carefully."""
        _audit_tool_purpose("file_delete", purpose, explanation)
        if machine:
            return await _remote_call(
                settings,
                machine,
                "delete_file_or_dir",
                {"path": path, "recursive": recursive},
            )
        return await _tool_call(asyncio.to_thread, delete_path, path, recursive)

    @mcp.tool(structured_output=True, meta=patch_meta)
    async def file_patch(
        patch: str,
        cwd: str = ".",
        purpose: str | None = None,
        explanation: str | None = None,
        machine: str | None = None,
    ) -> ToolResult:
        """Check and apply a unified diff or an apply_patch envelope locally or remotely."""
        _audit_tool_purpose("file_patch", purpose, explanation)
        if machine:
            return await _remote_call(
                settings,
                machine,
                "apply_patch",
                {"patch": patch, "cwd": cwd},
            )
        return await _tool_call(_apply_patch_text, patch, cwd)

    @mcp.tool(structured_output=True, meta=transfer_meta)
    async def remote_transfer(
        source_path: str,
        destination_path: str,
        source_machine: str | None = None,
        destination_machine: str | None = None,
        overwrite: bool = False,
        chunk_size: int | None = None,
        purpose: str | None = None,
        explanation: str | None = None,
        idempotency_key: str | None = None,
    ) -> ToolResult:
        """Start a tracked job that copies a file or directory between the controller and remote machines. Both transfer directions resume after a dropped connection: uploads use resumable raw-binary chunks and downloads continue from the last received byte. Use job_list, job_tail, job_stop, and job_retry to manage the transfer."""
        _audit_tool_purpose("remote_transfer", purpose, explanation)
        return await _tool_call(
            _start_transfer_job,
            source_path,
            destination_path,
            source_machine,
            destination_machine,
            overwrite,
            chunk_size,
            idempotency_key,
        )


def _current_principal_subject() -> str:
    principal = current_principal()
    if principal is None:
        return "local-mcp-client"
    return principal.subject or principal.email or "mcp-client"


def _current_session_subject(*, create: bool = False) -> str | None:
    principal = current_principal()
    if principal is None:
        return _current_principal_subject()
    if principal.claims.get("auth") not in {"native-tui", "local-cli", "localhost-bypass"}:
        return principal.subject or principal.email or "mcp-client"
    if not create:
        # Trusted loopback clients mirror the human UI: an explicitly named
        # Session may belong to any authenticated local principal.
        return None
    settings = get_settings()
    if settings.auth_mode == "none":
        return "anonymous"
    if settings.auth_mode == "oauth":
        return "local-user"
    return "local-mcp-client"


def _register_maintenance_tools(mcp: FastMCP, read_only_tool: ToolAnnotations) -> None:
    shell_read_meta = _oauth_meta(["shell:read"])
    shell_write_meta = _oauth_meta(["shell:read", "shell:write"])

    @mcp.tool(structured_output=True, meta=shell_write_meta)
    async def session_manage(
        action: str,
        session_id: str | None = None,
        label: str | None = None,
        objective: str | None = None,
        summary: str | None = None,
        findings: list[str] | None = None,
        next: str | None = None,
        blockers: list[str] | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Manage one durable Logical Session. Start creates a new task and returns its session_id. Resume continues only the explicit session_id supplied by the user or already present in this conversation. All non-start actions require session_id. Actions: start, resume, get, report, finish, cancel, delete. report accepts summary/findings/next/blockers/objective/label. delete requires a terminal Session. Use verbose=true to include full recent activity. Active Sessions idle for 24 hours become stale on access/list/start (unless a tool call is in flight); stale Sessions are resumable and eligible for oldest-first history pruning."""
        subject = _current_session_subject(create=action.strip().lower() == "start")
        result = await _tool_call(
            asyncio.to_thread,
            get_session_runtime_manager().manage,
            subject,
            action=action,
            session_id=session_id,
            label=label,
            objective=objective,
            summary=summary,
            findings=findings,
            next=next,
            blockers=blockers,
        )
        if isinstance(result, dict) and result.get("ok"):
            data = result.get("data")
            normalized_action = action.strip().lower()
            if isinstance(data, dict):
                changed_session_id = str(data.get("session_id") or session_id or "")
                if changed_session_id and normalized_action == "delete":
                    get_live_channel_manager().detach_logical_session(changed_session_id)
                elif changed_session_id and normalized_action in {
                    "resume",
                    "report",
                    "finish",
                    "cancel",
                }:
                    channel = get_live_channel_manager().active_for_logical_session(
                        changed_session_id, subject=subject
                    )
                    if channel is not None:
                        get_live_channel_manager().publish_channel(
                            channel.live_id,
                            "session.updated",
                            actor="agent",
                            data={"session_id": changed_session_id, "action": normalized_action},
                        )
        return result

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def secret_scan(
        cwd: str = ".",
        glob: str | None = None,
        max_results: int = 200,
    ) -> ToolResult:
        """Scan local workspace text files for common secrets before commit or push. truncated is true when findings hit max_results or any scanned file was only partially read."""
        return await _tool_call(_secret_scan, cwd, glob, max_results)

    @mcp.tool(structured_output=True, meta=shell_write_meta)
    async def plan_manage(
        action: str,
        session_id: str,
        objective: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        step_id: str | None = None,
        status: str | None = None,
        text: str | None = None,
        note: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Manage optional Goal mode for the explicit Logical Session. An active plan enables automatic continuation after 15 minutes without agent activity, capped at 10 continuation attempts. session_id must be the same durable id returned by session_manage. Actions: start, get, update, block, resume, finish, cancel. start requires objective and steps; finish requires every step to be completed or skipped. Use verbose=true to include full diagnostic metadata."""
        return await _tool_call(
            asyncio.to_thread,
            get_session_runtime_manager().manage_plan,
            session_id,
            action=action,
            subject=_current_session_subject(),
            objective=objective,
            steps=steps,
            step_id=step_id,
            status=status,
            text=text,
            note=note,
        )

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def audit_tail(lines: int = 100) -> ToolResult:
        """Read recent local audit log entries."""
        return await _tool_call(asyncio.to_thread, _read_audit_tail_entries, lines)


def _register_dynamic_mcp_tools(
    mcp: FastMCP, settings: Any, read_only_tool: ToolAnnotations
) -> None:
    manager = DynamicMCPManager(settings.state_dir, max_timeout_s=settings.max_timeout_s)
    shell_read_meta = _oauth_meta(["shell:read"])
    shell_execute_meta = _oauth_meta(["shell:read", "shell:execute"])

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def mcp_manage(
        action: str,
        name: str | None = None,
        transport: str | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        cwd: str | None = None,
        url: str | None = None,
        env: dict[str, Any] | None = None,
        headers: dict[str, Any] | None = None,
        enabled: bool = True,
        overwrite: bool = False,
        refresh: bool = True,
        key: str | None = None,
        value: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Register, list, get, enable, disable, refresh, remove, or update the isolated environment/headers of dynamic MCP servers. Use transport=stdio with command/args/cwd, or transport=streamable_http with url. Secret env/header values are persisted privately and are never returned. Use verbose=true to include full diagnostic metadata."""
        return await _tool_call(
            manager.manage,
            action=action,
            name=name,
            transport=transport,
            command=command,
            args=args,
            cwd=cwd,
            url=url,
            env=env,
            headers=headers,
            enabled=enabled,
            overwrite=overwrite,
            refresh=refresh,
            key=key,
            value=value,
        )

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def mcp_tool_search(
        query: str = "", server: str | None = None, limit: int = 20,
        verbose: bool = False,
    ) -> ToolResult:
        """Search cached lightweight tool summaries from enabled dynamic MCP servers. Dynamic tools stay out of this server's tools/list; use the returned <server>:<tool> name with mcp_tool_inspect before calling it. Use verbose=true to include full diagnostic metadata."""
        return await _tool_call(manager.search, query, server=server, limit=limit)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=shell_read_meta)
    async def mcp_tool_inspect(name: str) -> ToolResult:
        """Return the full cached schema for one dynamic MCP tool named <server>:<tool>. The Controller automatically refreshes cached schemas; mcp_manage can force a refresh."""
        return await _tool_call(manager.inspect, name)

    @mcp.tool(structured_output=True, meta=shell_execute_meta)
    async def mcp_tool_call(
        name: str,
        arguments: dict[str, Any] | None = None,
        timeout_s: int | None = None,
    ) -> ToolResult:
        """Call one cached dynamic MCP tool named <server>:<tool>. Discover it with mcp_tool_search and inspect its schema with mcp_tool_inspect first. External MCP connections are opened only for the duration of this call."""
        try:
            result = await manager.call(name, arguments, timeout_s=timeout_s)
        except Exception as exc:
            return _handled_error(exc)
        downstream = result.get("result") if isinstance(result, dict) else None
        if isinstance(downstream, dict) and downstream.get("isError") is True:
            return _error_call_result(result, f"Dynamic MCP tool returned an error: {name}")
        return _ok(result)


def _register_browser_tools(mcp: FastMCP, settings: Any, read_only_tool: ToolAnnotations) -> None:
    browser_meta = _oauth_meta(["browser:use"])
    browser_execute_meta = _oauth_meta(["browser:use", "shell:execute"])
    session_manager = get_browser_session_manager(settings.state_dir)

    @mcp.tool(structured_output=True, meta=browser_meta)
    async def browser_session(
        action: str,
        session_id: str | None = None,
        browser: str = "chromium",
        headless: bool = True,
        width: int = 1440,
        height: int = 1000,
        url: str | None = None,
        wait_until: str = "domcontentloaded",
        profile_id: str | None = None,
        storage_state_path: str | None = None,
        save_storage_state_path: str | None = None,
        machine: str | None = None,
    ) -> ToolResult:
        """Start, list, close, or clean up persistent high-level browser sessions locally or remotely. start can open a URL, reuse a persistent profile_id, or load storage_state_path; close can save storage state."""
        args = {
            "action": action,
            "session_id": session_id,
            "browser": browser,
            "headless": headless,
            "width": width,
            "height": height,
            "url": url,
            "wait_until": wait_until,
            "profile_id": profile_id,
            "storage_state_path": storage_state_path,
            "save_storage_state_path": save_storage_state_path,
        }
        if machine:
            return await _remote_call(settings, machine, "browser_session", args)
        return await _tool_call(session_manager.manage, **args)

    @mcp.tool(structured_output=True, annotations=read_only_tool, meta=browser_meta)
    async def browser_snapshot(
        session_id: str,
        page_id: str | None = None,
        include_text: bool = True,
        screenshot: bool = True,
        full_page: bool = False,
        max_text_chars: int = 100_000,
        max_elements: int = 100,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Capture a persistent browser page: title, URL, bounded visible text, interactive elements with stable short refs such as e1, recent page/network errors, and an optional screenshot path. Use refs directly as browser_act targets until the page navigates or a new snapshot is taken. Use verbose=true to include full diagnostic metadata."""
        args = {
            "session_id": session_id,
            "page_id": page_id,
            "include_text": include_text,
            "screenshot": screenshot,
            "full_page": full_page,
            "max_text_chars": max_text_chars,
            "max_elements": max_elements,
        }
        if machine:
            return await _remote_call(settings, machine, "browser_snapshot", args)
        return await _tool_call(session_manager.snapshot, **args)

    @mcp.tool(structured_output=True, meta=browser_meta)
    async def browser_act(
        session_id: str,
        actions: list[dict[str, Any]],
        page_id: str | None = None,
        timeout_ms: int = 30_000,
        machine: str | None = None,
        verbose: bool = False,
    ) -> ToolResult:
        """Run structured actions in a persistent browser session. Supports navigate, new_page, close_page, click, fill, type, select, press, check, uncheck, hover, wait, wait_for_text, and wait_for_url. target may be a browser_snapshot ref such as e1 or a CSS selector. Use browser_run_script only when these high-level actions are insufficient. Use verbose=true to include full diagnostic metadata."""
        args = {
            "session_id": session_id,
            "actions": actions,
            "page_id": page_id,
            "timeout_ms": timeout_ms,
        }
        if machine:
            return await _remote_call(settings, machine, "browser_act", args)
        return await _tool_call(session_manager.act, **args)

    @mcp.tool(structured_output=True, meta=browser_execute_meta)
    async def browser_run_script(
        script: str,
        cwd: str = ".",
        timeout_s: int = 60,
        machine: str | None = None,
    ) -> ToolResult:
        """Run a full Python Playwright script locally or on a remote machine."""
        if machine:
            return await _remote_call(
                settings,
                machine,
                "browser_run_script",
                {"script": script, "cwd": cwd, "timeout_s": public_run_shell_timeout(timeout_s)},
                execution_timeout_s=public_run_shell_timeout(timeout_s),
            )
        return await _tool_call(playwright_run_script, script, cwd, timeout_s)


def _register_remote_admin_tools(mcp: FastMCP) -> None:
    remote_meta = _oauth_meta(["remote:use"])

    @mcp.tool(structured_output=True, meta=remote_meta, annotations=ToolAnnotations(readOnlyHint=True))
    async def remote_list(verbose: bool = False) -> ToolResult:
        """List registered remote workers, including status and resource usage. Set verbose=true for diagnostic telemetry."""
        return await _tool_call(lambda: remote_manager().list_machines())

    @mcp.tool(structured_output=True, meta=remote_meta)
    async def remote_manage(
        action: str,
        name: str | None = None,
        workdir: str | None = None,
        ttl_s: int | None = None,
        max_uses: int = 1,
        machine: str | None = None,
        new_name: str | None = None,
    ) -> ToolResult:
        """Manage remote workers with action=invite, reset, revoke, or rename. invite accepts name/workdir/ttl_s/max_uses (default 1); reset/revoke require machine; rename requires machine and new_name. reset clears queued and safely cancellable active control-plane requests without disconnecting the worker; already-started protected mutations and persistent-process starts are preserved. Use remote_list to discover workers."""

        async def run() -> Any:
            manager = remote_manager()
            normalized = action.strip().lower()
            if normalized == "invite":
                return await manager.create_invite(name, workdir, ttl_s, max_uses=max_uses)
            if normalized == "reset":
                if not machine:
                    raise ValueError("machine is required for action=reset")
                return manager.reset(machine)
            if normalized == "revoke":
                if not machine:
                    raise ValueError("machine is required for action=revoke")
                return manager.revoke(machine)
            if normalized == "rename":
                if not machine:
                    raise ValueError("machine is required for action=rename")
                if not new_name:
                    raise ValueError("new_name is required for action=rename")
                return manager.rename(machine, new_name)
            raise ValueError("action must be one of: invite, reset, revoke, rename")

        return await _tool_call(run)


def _register_live_workspace_tools(
    mcp: FastMCP,
    settings: Any,
) -> None:
    resource_options = {
        "name": "local-shell-mcp-live-workspace",
        "title": "LSM Live Workspace",
        "description": "Interactive human/agent workspace for local-shell-mcp execution.",
        "mime_type": LIVE_RESOURCE_MIME,
        "meta": _live_workspace_resource_meta(),
    }

    @mcp.resource(
        LIVE_RESOURCE_URI,
        **resource_options,
    )
    def live_workspace_resource() -> str:
        return _live_workspace_html()

    @mcp.resource(
        LIVE_RESOURCE_VERSIONED_URI,
        **resource_options,
    )
    def versioned_live_workspace_resource() -> str:
        return _live_workspace_html()

    for compatibility_uri in LIVE_RESOURCE_COMPAT_URIS:
        mcp.resource(
            compatibility_uri,
            **resource_options,
        )(live_workspace_resource)

    @mcp.resource(
        LIVE_RESOURCE_TEMPLATE_URI,
        **resource_options,
    )
    def cached_live_workspace_resource(version: str) -> str:
        del version
        return _live_workspace_html()

    tool_meta = {
        **_oauth_meta(list(ALL_OAUTH_SCOPES)),
        "ui": {"resourceUri": LIVE_RESOURCE_VERSIONED_URI},
        # Use the content-versioned URI as the render cache key. Keep the stable
        # resource registered as a compatibility alias for direct readers.
        "ui/resourceUri": LIVE_RESOURCE_VERSIONED_URI,
        "openai/outputTemplate": LIVE_RESOURCE_VERSIONED_URI,
        "openai/widgetAccessible": True,
        "openai/toolInvocation/invoking": "Opening live workspace",
        "openai/toolInvocation/invoked": "Live workspace ready",
    }

    async def build_live_channel_result(
        *,
        machine: str | None,
        cwd: str,
        live_id: str | None,
        session_id: str | None = None,
        app_reattach: bool = False,
    ) -> LiveChannelResult:
        principal = current_principal()
        subject = _current_principal_subject()
        scopes = (
            tuple(ALL_OAUTH_SCOPES)
            if principal is None
            else tuple(sorted(principal_scopes(principal))) or tuple(ALL_OAUTH_SCOPES)
        )
        session_manager = get_session_runtime_manager()
        logical_session_id = None
        if session_id:
            try:
                session_subject = _current_session_subject()
                owner_subject = await asyncio.to_thread(
                    session_manager.owner_subject,
                    session_id,
                    subject=session_subject,
                )
            except ValueError as exc:
                if not app_reattach or not str(exc).startswith("Unknown logical session:"):
                    raise
                # A suspended app can reconnect after the Session was deleted.
                get_live_channel_manager().detach_logical_session(session_id)
            else:
                logical_session_id = session_id
                subject = owner_subject
        channel, live_token = get_live_channel_manager().open(
            subject=subject,
            scopes=scopes,
            live_id=live_id,
            logical_session_id=logical_session_id,
            app_reattach=app_reattach,
            machine=machine,
            cwd=cwd,
            parent_expires_at=(
                float(principal.claims["exp"])
                if principal is not None and principal.claims.get("exp") is not None
                else None
            ),
        )
        result = LiveChannelResult(
            live_id=channel.live_id,
            session_id=channel.logical_session_id,
            api_base=_live_workspace_api_base(),
            ui_path=settings.ui_path,
            machine=channel.machine,
            cwd=channel.cwd,
        )
        return cast(
            LiveChannelResult,
            CallToolResult(
                _meta={
                    "local-shell-mcp/live": {
                        "token": live_token,
                        "apiBase": result.api_base,
                        "uiPath": result.ui_path,
                        "liveId": result.live_id,
                    }
                },
                content=[TextContent(type="text", text="Live Workspace channel ready.")],
                structuredContent=result.model_dump(mode="json"),
            ),
        )

    @mcp.tool(
        structured_output=True,
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        meta=tool_meta,
    )
    async def workspace_open(
        session_id: str | None,
        machine: str | None = None,
        cwd: str = ".",
    ) -> LiveChannelResult:
        """Open or reuse a Live Workspace that displays the explicitly supplied Logical Session. Pass the active session_id returned by session_manage. The Workspace never infers task identity from the MCP transport; pass null explicitly when no Logical Session is active."""
        return await build_live_channel_result(
            machine=machine,
            cwd=cwd,
            live_id=None,
            session_id=session_id,
            app_reattach=False,
        )

    @mcp.tool(
        structured_output=True,
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        meta=tool_meta,
    )
    async def open_live_workspace(
        session_id: str | None = None,
        machine: str | None = None,
        cwd: str = ".",
    ) -> LiveChannelResult:
        """Compatibility alias for workspace_open used by cached ChatGPT tool recipients."""
        return await workspace_open(session_id=session_id, machine=machine, cwd=cwd)

    @mcp.tool(
        structured_output=True,
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        ),
        meta={
            **_oauth_meta(list(ALL_OAUTH_SCOPES)),
            "ui": {"visibility": ["app"]},
        },
    )
    async def live_workspace_reconnect(
        machine: str | None = None,
        cwd: str = ".",
        live_id: str | None = None,
        session_id: str | None = None,
    ) -> LiveChannelResult:
        """Internal app-only Live Workspace credential attachment endpoint."""
        return await build_live_channel_result(
            machine=machine,
            cwd=cwd,
            live_id=live_id,
            session_id=session_id,
            app_reattach=True,
        )


def build_mcp(*, agent_dispatch: bool = False) -> FastMCP:
    settings = get_settings()
    mcp = FastMCP(
        "local-shell-mcp",
        instructions=(
            MCP_INSTRUCTIONS if settings.logical_sessions_enabled else MCP_BASE_INSTRUCTIONS
        ),
        website_url="https://fwerkor.github.io/local-shell-mcp/",
        icons=[
            Icon(
                src="https://fwerkor.github.io/local-shell-mcp/assets/logo.svg",
                mimeType="image/svg+xml",
                sizes=["any"],
            )
        ],
        transport_security=_transport_security_settings(),
    )
    # FastMCP currently leaves the low-level server version unset, which makes
    # the MCP SDK advertise its own package version during initialize. Report
    # the local-shell-mcp version instead.
    mcp._mcp_server.version = __version__
    read_only_tool = ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )

    if settings.ui_enabled and settings.live_workspace_enabled and settings.mode != "stdio":
        _register_live_workspace_tools(mcp, settings)
    _register_environment_tools(mcp, settings, read_only_tool)
    _register_command_tools(mcp, settings)
    _register_shell_tools(mcp, settings, read_only_tool)
    _register_job_tools(mcp, settings, read_only_tool)
    _register_workspace_read_tools(mcp, settings, read_only_tool)
    _register_gui_tools(mcp, settings)
    _register_download_tools(mcp, read_only_tool)
    _register_workspace_write_tools(mcp, settings)
    _register_maintenance_tools(mcp, read_only_tool)
    _register_dynamic_mcp_tools(mcp, settings, read_only_tool)
    _register_browser_tools(mcp, settings, read_only_tool)
    _register_remote_admin_tools(mcp)

    _remove_remote_tools_when_disabled(mcp)
    _remove_local_only_tools_when_disabled(mcp)
    _remove_logical_session_tools_when_disabled(mcp)
    _install_tool_annotations(mcp)
    if settings.logical_sessions_enabled:
        _install_logical_session_arguments(mcp)
    _install_mcp_tool_watchdogs(mcp, agent_dispatch=agent_dispatch)
    return mcp
