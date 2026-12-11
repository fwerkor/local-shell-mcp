from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import sys
import threading
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

try:
    from typing import Annotated
except ImportError:  # Python 3.8: annotations are postponed in the worker.
    Annotated = None

try:
    import yaml
except Exception:  # pragma: no cover - dependency-light worker bootstrap.
    yaml = None

try:
    if sys.version_info < (3, 10):  # noqa: UP036 - worker supports Python 3.8
        raise ImportError("Use dependency-light settings on legacy Python")
    from pydantic import Field, field_validator, model_validator
    from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
except Exception:  # pragma: no cover - exercised when vendored native deps do not match Python ABI.
    Field = None  # type: ignore[assignment]
    field_validator = None  # type: ignore[assignment]
    model_validator = None  # type: ignore[assignment]
    BaseSettings = object  # type: ignore[assignment]
    NoDecode = object  # type: ignore[assignment]
    SettingsConfigDict = None  # type: ignore[assignment]
    _PYDANTIC_AVAILABLE = False
else:
    _PYDANTIC_AVAILABLE = True

def _default_workspace_root() -> Path:
    """Keep frozen Controller output next to its one-file executable.

    Source installations retain their historical /workspace behavior. The
    configured workspace/state directories always take precedence.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path("/workspace")


DEFAULT_WORKSPACE_ROOT = _default_workspace_root()
DEFAULT_STATE_DIR = DEFAULT_WORKSPACE_ROOT / ".local-shell-mcp"
DEFAULT_AUDIT_LOG_PATH = DEFAULT_STATE_DIR / "audit.jsonl"
DEFAULT_AGENT_CONFIG_DIR = DEFAULT_STATE_DIR / "agent_config"
OAUTH_JWT_SECRET_FILE_NAME = "oauth-jwt-secret"
_WEAK_OAUTH_SECRET_VALUES = {
    "",
    "dev-" + "change-me",
    "change-me-64-hex-random-secret",
}
_OAUTH_SECRET_THREAD_LOCK = threading.Lock()

_POSITIVE_INTEGER_SETTINGS = (
    "port",
    "default_timeout_s",
    "max_timeout_s",
    "max_output_bytes",
    "max_file_read_bytes",
    "max_file_write_bytes",
    "max_grep_results",
    "max_directory_entries",
    "max_glob_results",
    "max_tree_entries",
    "max_skills",
    "max_skill_related_files",
    "max_skill_scan_entries",
    "max_skill_path_bytes",
    "max_read_many_files",
    "max_read_many_total_bytes",
    "max_http_request_bytes",
    "max_job_log_bytes",
    "max_audit_tail_bytes",
    "max_audit_log_bytes",
    "max_tmp_files",
    "max_tmp_bytes",
    "max_transfer_archive_entries",
    "max_transfer_unpacked_bytes",
    "max_concurrent_commands",
    "max_tmux_sessions",
    "shell_preflight_expensive_timeout_s",
    "shell_preflight_repeat_failure_window_s",
    "ui_terminal_idle_timeout_s",
    "ui_terminal_max_sessions",
    "ui_remote_request_timeout_s",
    "file_download_default_ttl_s",
    "file_download_max_ttl_s",
    "remote_invite_ttl_s",
    "remote_poll_timeout_s",
    "remote_job_timeout_s",
    "remote_peer_transfer_timeout_s",
    "remote_transfer_s3_presign_ttl_s",
    "remote_max_pending_jobs",
    "remote_cancelled_job_ttl_s",
    "mcp_session_idle_timeout_s",
    "mcp_max_sessions",
    "oauth_code_ttl_s",
)

_NONNEGATIVE_INTEGER_SETTINGS = (
    "max_jobs",
    "max_audit_archive_bytes",
    "file_download_default_max_downloads",
    "file_download_max_file_bytes",
    "oauth_access_token_ttl_s",
    "oauth_refresh_replay_grace_s",
    "remote_peer_transfer_port",
    "shell_preflight_repeat_failure_limit",
)


def _validate_numeric_settings(settings: Settings) -> None:
    for name in _POSITIVE_INTEGER_SETTINGS:
        value = int(getattr(settings, name))
        if value <= 0:
            raise ValueError(f"{name} must be greater than zero")
    for name in _NONNEGATIVE_INTEGER_SETTINGS:
        value = int(getattr(settings, name))
        if value < 0:
            raise ValueError(f"{name} must be greater than or equal to zero")
    if int(settings.port) > 65535:
        raise ValueError("port must be <= 65535")
    if int(settings.remote_peer_transfer_port) > 65535:
        raise ValueError("remote_peer_transfer_port must be <= 65535")
    if settings.max_timeout_s < settings.default_timeout_s:
        raise ValueError("max_timeout_s must be >= default_timeout_s")
    if settings.file_download_max_ttl_s < settings.file_download_default_ttl_s:
        raise ValueError("file_download_max_ttl_s must be >= file_download_default_ttl_s")


def _apply_common_settings_constraints(settings: Settings) -> None:
    if settings.remote_worker_migration_url:
        from .remote_worker_endpoint import https_origin

        settings.remote_worker_migration_url = https_origin(settings.remote_worker_migration_url)
    _validate_numeric_settings(settings)
    if settings.stateless_controller:
        settings.disable_local = True
        if settings.state_backend in {"file", "sqlite"}:
            settings.state_backend = "memory"
        settings.file_download_enabled = False
        settings.ui_wallpaper = "none"
    if settings.state_backend == "redis" and not settings.state_backend_url:
        raise ValueError("state_backend_url is required when state_backend=redis")
    if settings.allow_full_container:
        settings.command_denylist = []
        settings.path_denylist = []


def _matches_default_path(value: Path, default: Path) -> bool:
    """Match a default path before or after platform-specific normalization."""
    if value == default:
        return True
    try:
        return value == default.resolve()
    except (OSError, RuntimeError):
        return False


def default_shell_executable() -> str:
    if os.name == "nt":
        return "power" + "shell.exe"
    for candidate in ("/bin/bash", "/usr/bin/bash", "/bin/sh", "bash", "sh"):
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    return "/bin/sh"


def default_python_executable() -> str:
    return "python.exe" if os.name == "nt" else "python3"


def _replace_settings(settings: Settings, **updates: Any) -> Settings:
    if hasattr(settings, "model_copy"):
        return settings.model_copy(update=updates)
    from dataclasses import replace

    return replace(settings, **updates)


def _read_oauth_secret(path: Path) -> str | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = handle.read().strip()
    except OSError:
        return None
    return value if len(value.encode("utf-8")) >= 32 else None


@contextlib.contextmanager
def _oauth_secret_file_lock(state_dir: Path):  # noqa: ANN201
    lock_path = state_dir / f"{OAUTH_JWT_SECRET_FILE_NAME}.lock"
    with lock_path.open("a+b") as handle:
        with contextlib.suppress(OSError):
            lock_path.chmod(0o600)
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _get_or_create_oauth_secret(state_dir: Path) -> str:
    path = state_dir / OAUTH_JWT_SECRET_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with _OAUTH_SECRET_THREAD_LOCK, _oauth_secret_file_lock(state_dir):
        existing = _read_oauth_secret(path)
        if existing:
            return existing
        if path.exists():
            raise RuntimeError(
                f"OAuth secret file exists but is invalid: {path}. "
                "Remove it or replace it with at least 32 bytes of random data."
            )

        generated = secrets.token_urlsafe(48)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(generated)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except Exception:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise
        with contextlib.suppress(OSError):
            path.chmod(0o600)
        return generated


def _ensure_oauth_jwt_secret(settings: Settings) -> Settings:
    if settings.auth_mode != "oauth":
        return settings
    current = str(settings.oauth_jwt_secret or "")
    if settings.stateless_controller and (
        current in _WEAK_OAUTH_SECRET_VALUES or len(current.encode("utf-8")) < 32
    ):
        raise RuntimeError(
            "LOCAL_SHELL_MCP_OAUTH_JWT_SECRET must be explicitly configured with at least "
            "32 bytes when stateless_controller=true"
        )
    if current not in _WEAK_OAUTH_SECRET_VALUES:
        return settings
    if settings.state_backend == "sqlite":
        from .sqlite_store import SQLiteDatabase

        database = SQLiteDatabase(settings.state_dir)
        with database.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM state WHERE key=?", (OAUTH_JWT_SECRET_FILE_NAME,)).fetchone()
            if row:
                stored = bytes(row[0]).decode("utf-8").strip()
            else:
                legacy_path = settings.state_dir / OAUTH_JWT_SECRET_FILE_NAME
                legacy = _read_oauth_secret(legacy_path)
                if legacy_path.exists() and not legacy:
                    raise RuntimeError(f"OAuth secret file exists but is invalid: {legacy_path}")
                stored = legacy or secrets.token_urlsafe(48)
                db.execute("INSERT INTO state(key, value) VALUES(?,?)", (OAUTH_JWT_SECRET_FILE_NAME, stored.encode()))
            if len(stored.encode("utf-8")) < 32:
                raise RuntimeError("OAuth secret file exists but is invalid (migrated to SQLite)")
        return _replace_settings(settings, oauth_jwt_secret=stored)
    return _replace_settings(
        settings,
        oauth_jwt_secret=_get_or_create_oauth_secret(settings.state_dir),
    )


_RESERVED_UI_PATHS = {
    "/",
    "/api",
    "/mcp",
    "/oauth",
    "/.well-known",
    "/download",
    "/remote",
    "/join",
    "/healthz",
    "/readyz",
    "/docs",
    "/openapi.json",
}


def normalize_ui_path(value: str) -> str:
    raw = str(value or "").strip()
    if not raw.startswith("/"):
        raise ValueError("ui_path must start with '/'")
    if any(character in raw for character in ("?", "#", "\\")):
        raise ValueError("ui_path must be a plain URL path")
    parts = [part for part in raw.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValueError("ui_path must identify a non-root path without dot segments")
    normalized = "/" + "/".join(parts)
    for reserved in _RESERVED_UI_PATHS:
        if normalized == reserved or normalized.startswith(reserved + "/"):
            raise ValueError(f"ui_path conflicts with reserved service path: {reserved}")
    return normalized


SENSITIVE_SETTING_KEYS = {
    "cf_access_audience",
    "cf_access_allowed_emails",
    "cf_access_allowed_email_domains",
    "oauth_admin_pin",
    "oauth_jwt_secret",
    "state_backend_url",
}


def _split_csv(value: str | list[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [x.strip() for x in value.split(",") if x.strip()]


def _flatten_yaml(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise RuntimeError("PyYAML is required to load LOCAL_SHELL_MCP_CONFIG")
    if not path.exists():
        raise FileNotFoundError(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML configuration: {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"configuration must be a YAML mapping: {path}")
    flat: dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str):
            raise ValueError(f"configuration keys must be strings: {path}")
        if isinstance(value, dict):
            for child_key, child_value in value.items():
                if not isinstance(child_key, str):
                    raise ValueError(f"configuration keys must be strings: {path}")
                flat[f"{key}_{child_key}"] = child_value
        else:
            flat[key] = value
    return flat


def _without_environment_overrides(values: dict[str, Any]) -> dict[str, Any]:
    """Drop YAML values that have an explicit LOCAL_SHELL_MCP_* override."""

    environment_names = {name.casefold() for name in os.environ}
    return {
        key: value
        for key, value in values.items()
        if f"LOCAL_SHELL_MCP_{key}".casefold() not in environment_names
    }


def _setting_factory(*, default_factory: Any) -> Any:
    if _PYDANTIC_AVAILABLE:
        return Field(default_factory=default_factory)
    from dataclasses import field

    return field(default_factory=default_factory)


class _SettingsFields:
    host: str = "0.0.0.0"
    port: int = 8765
    forwarded_allow_ips: str = "127.0.0.1"
    mode: Literal["mcp", "http", "both", "stdio"] = "mcp"

    workspace_root: Path = DEFAULT_WORKSPACE_ROOT
    audit_log_path: Path = DEFAULT_AUDIT_LOG_PATH
    state_dir: Path = DEFAULT_STATE_DIR
    agent_config_dir: Path = DEFAULT_AGENT_CONFIG_DIR

    # By default, tools are limited to workspace_root. Set true only inside a disposable container.
    allow_full_container: bool = False
    # Disable the controller host as an execution/workspace target while keeping
    # remote workers and control-plane services available.
    disable_local: bool = False
    # Run the controller without persistent local state. This implies disable_local
    # and defaults the state backend to process memory unless Redis is configured.
    stateless_controller: bool = False
    state_backend: Literal["sqlite", "file", "memory", "redis"] = "sqlite"
    state_backend_url: str | None = None
    state_backend_prefix: str = "local-shell-mcp"

    default_timeout_s: int = 60
    max_timeout_s: int = 3600
    max_output_bytes: int = 200_000
    max_file_read_bytes: int = 512_000
    max_file_write_bytes: int = 5_000_000
    max_grep_results: int = 200
    max_directory_entries: int = 5_000
    max_glob_results: int = 5_000
    max_tree_entries: int = 5_000
    max_skills: int = 256
    max_skill_related_files: int = 1_000
    max_skill_scan_entries: int = 5_000
    max_skill_path_bytes: int = 200_000
    max_read_many_files: int = 100
    max_read_many_total_bytes: int = 5_000_000
    max_http_request_bytes: int = 16_000_000
    max_job_log_bytes: int = 10_000_000
    max_jobs: int = 1_000
    max_audit_tail_bytes: int = 1_000_000
    max_audit_log_bytes: int = 20_000_000
    max_audit_archive_bytes: int = 1_000_000_000
    max_tmp_files: int = 500
    max_tmp_bytes: int = 50_000_000
    max_transfer_archive_entries: int = 100_000
    max_transfer_unpacked_bytes: int = 10_000_000_000
    max_concurrent_commands: int = 4
    max_tmux_sessions: int = 16

    # Durable Logical Sessions and optional Goal plans exposed through MCP.
    logical_sessions_enabled: bool = True
    # Human-facing OpenTUI/WebUI. The browser interface is mounted on the same
    # ASGI service and launches the exact same TUI executable as the local CLI.
    ui_enabled: bool = True
    # MCP App Live Workspace. This can be disabled independently of the native UI.
    live_workspace_enabled: bool = True
    ui_path: str = "/ui"
    ui_tui_command: str | None = None
    ui_wallpaper: Literal["bing", "aurora", "none"] = "bing"
    ui_terminal_idle_timeout_s: int = 3600
    ui_terminal_max_sessions: int = 8
    ui_remote_request_timeout_s: int = 30

    # Skills use a fixed tool surface and are merged from workspace-level
    # .agents/skills, agent_config_dir/skills, and the global universal directory.

    file_download_enabled: bool = True
    file_download_default_ttl_s: int = 3600
    file_download_max_ttl_s: int = 604800
    file_download_default_max_downloads: int = 0
    file_download_max_file_bytes: int = 0

    # Remote worker mode is enabled by default. Remote machines join with one-time
    # invites, poll for jobs over outbound HTTP(S), and expose near-parity tools.
    remote_enabled: bool = True
    remote_invite_ttl_s: int = 7200
    remote_poll_timeout_s: int = 25
    remote_worker_migration_url: str | None = None
    remote_job_timeout_s: int = 3600
    remote_max_pending_jobs: int = 256
    remote_cancelled_job_ttl_s: int = 3600
    remote_transfer_strategy: Literal["auto", "relay", "direct", "object_store"] = "auto"
    remote_peer_transfer_enabled: bool = False
    remote_peer_transfer_bind_host: str = "0.0.0.0"
    remote_peer_transfer_advertise_host: str | None = None
    remote_peer_transfer_port: int = 0
    remote_peer_transfer_timeout_s: int = 3600
    remote_transfer_s3_bucket: str | None = None
    remote_transfer_s3_prefix: str = "local-shell-mcp"
    remote_transfer_s3_region: str | None = None
    remote_transfer_s3_endpoint_url: str | None = None
    remote_transfer_s3_presign_ttl_s: int = 3600

    shell_executable: str = _setting_factory(default_factory=default_shell_executable)
    shell_env_blocklist: Annotated[list[str], NoDecode] = _setting_factory(
        default_factory=lambda: ["CLOUDFLARE_TUNNEL_TOKEN"]
    )
    shell_env_blocked_prefixes: Annotated[list[str], NoDecode] = _setting_factory(
        default_factory=lambda: ["LOCAL_SHELL_MCP_", "DOCKER_"]
    )
    # Guard expensive recursive filesystem discovery before shell execution.
    shell_preflight_enabled: bool = True
    shell_preflight_expensive_timeout_s: int = 15
    shell_preflight_repeat_failure_window_s: int = 900
    shell_preflight_repeat_failure_limit: int = 1
    tmux_bin: str = "tmux"
    rg_bin: str = "rg"
    git_bin: str = "git"
    python_bin: str = _setting_factory(default_factory=default_python_executable)

    # Authentication. OAuth is the default for ChatGPT custom connectors.
    auth_mode: Literal["none", "oauth"] = "oauth"
    auth_bypass_localhost: bool = True
    require_auth_for_mcp_discovery: bool = True
    mcp_session_idle_timeout_s: int = 180
    mcp_max_sessions: int = 1024

    # Built-in OAuth 2.1 authorization server for ChatGPT MCP connectors.
    # Set public_base_url to the externally reachable HTTPS origin, e.g. https://local-shell-mcp.example.com
    public_base_url: str | None = None
    oauth_issuer: str | None = None
    oauth_resource: str | None = None
    oauth_admin_pin: str | None = None
    oauth_jwt_secret: str = _setting_factory(
        default_factory=lambda: os.getenv("LOCAL_SHELL_MCP_OAUTH_JWT_SECRET") or "dev-change-me"
    )
    # 0 preserves legacy/internal token behavior; refreshable connector tokens default to 1h.
    oauth_access_token_ttl_s: int = 0
    oauth_code_ttl_s: int = 300
    # Seconds during which a refresh token that was just rotated away is still
    # accepted. Multi-instance MCP clients refresh concurrently and the loser of
    # that race presents a superseded token; 0 keeps strict reuse detection.
    oauth_refresh_replay_grace_s: int = 0

    # Command policy. Set denylist empty if this container is intentionally disposable.
    command_denylist: Annotated[list[str], NoDecode] = _setting_factory(
        default_factory=lambda: [
            "docker.sock",
            "/var/run/docker.sock",
            "mkfs",
            "mount ",
            "umount ",
            "shutdown",
            "reboot",
            "systemctl ",
            "iptables",
            "nft ",
        ]
    )
    path_denylist: Annotated[list[str], NoDecode] = _setting_factory(
        default_factory=lambda: [
            ".ssh/id_rsa",
            ".ssh/id_ed25519",
            ".env",
            "secrets",
            "credentials",
            ".git/config",
        ]
    )

    def with_workspace_relative_defaults(self) -> Settings:
        updates = {}
        workspace_is_default = _matches_default_path(self.workspace_root, DEFAULT_WORKSPACE_ROOT)
        state_is_default = _matches_default_path(self.state_dir, DEFAULT_STATE_DIR)
        if state_is_default and not workspace_is_default:
            updates["state_dir"] = self.workspace_root / ".local-shell-mcp"
        state_dir = updates.get("state_dir", self.state_dir)
        if _matches_default_path(self.audit_log_path, DEFAULT_AUDIT_LOG_PATH):
            updates["audit_log_path"] = state_dir / "audit.jsonl"
        if _matches_default_path(self.agent_config_dir, DEFAULT_AGENT_CONFIG_DIR):
            updates["agent_config_dir"] = state_dir / "agent_config"
        return self.model_copy(update=updates) if updates else self


if not _PYDANTIC_AVAILABLE:
    from dataclasses import dataclass

    dataclass(_SettingsFields)


if _PYDANTIC_AVAILABLE:

    class Settings(_SettingsFields, BaseSettings):
        """Runtime settings.

        Environment variables use the LOCAL_SHELL_MCP_ prefix.
        YAML config values can be supplied with LOCAL_SHELL_MCP_CONFIG.
        """

        model_config = SettingsConfigDict(env_prefix="LOCAL_SHELL_MCP_", extra="ignore")

        @field_validator("ui_path", mode="before")
        @classmethod
        def validate_ui_path(cls, value: str) -> str:
            return normalize_ui_path(value)

        @field_validator(
            "workspace_root", "audit_log_path", "state_dir", "agent_config_dir", mode="before"
        )
        @classmethod
        def expand_path(cls, value: str | Path) -> Path:
            return Path(os.path.expandvars(os.path.expanduser(str(value)))).resolve()

        @field_validator(
            "command_denylist",
            "path_denylist",
            "shell_env_blocklist",
            "shell_env_blocked_prefixes",
            mode="before",
        )
        @classmethod
        def split_csv_fields(cls, value):  # noqa: ANN001
            return _split_csv(value)

        @model_validator(mode="after")
        def disable_builtin_restrictions_in_full_container_mode(self) -> Settings:
            _apply_common_settings_constraints(self)
            return self

        def apply_yaml(self, path: Path, *, preserve_environment: bool = False) -> Settings:
            flat = _flatten_yaml(path)
            if preserve_environment:
                flat = _without_environment_overrides(flat)
            merged = self.model_dump()
            merged.update(flat)
            return Settings(**merged)


else:
    from dataclasses import InitVar, asdict, dataclass, fields, replace

    def _env_bool(value: str) -> bool:
        return value.strip().lower() in {"1", "true", "yes", "on"}

    def _coerce_env_value(value: str, current: Any) -> Any:
        if isinstance(current, bool):
            return _env_bool(value)
        if isinstance(current, int) and not isinstance(current, bool):
            return int(value)
        if isinstance(current, float):
            return float(value)
        if isinstance(current, Path):
            return Path(os.path.expandvars(os.path.expanduser(value))).resolve()
        if isinstance(current, list):
            return _split_csv(value)
        if current is None:
            return value or None
        return value

    @dataclass
    class Settings(_SettingsFields):
        """Dependency-light fallback settings for remote worker bootstraps."""

        _load_environment: InitVar[bool] = True

        def __post_init__(self, _load_environment: bool) -> None:
            if _load_environment:
                environment = {name.casefold(): value for name, value in os.environ.items()}
                for item in fields(self):
                    env_name = "LOCAL_SHELL_MCP_" + item.name
                    env_value = environment.get(env_name.casefold())
                    if env_value is not None:
                        setattr(
                            self,
                            item.name,
                            _coerce_env_value(env_value, getattr(self, item.name)),
                        )
            for attr in ("workspace_root", "audit_log_path", "state_dir", "agent_config_dir"):
                setattr(
                    self,
                    attr,
                    Path(
                        os.path.expandvars(os.path.expanduser(str(getattr(self, attr))))
                    ).resolve(),
                )
            self.ui_path = normalize_ui_path(self.ui_path)
            _apply_common_settings_constraints(self)

        def model_dump(self, mode: str | None = None) -> dict[str, Any]:
            data = asdict(self)
            if mode == "json":
                for key, value in list(data.items()):
                    if isinstance(value, Path):
                        data[key] = str(value)
            return data

        def model_copy(self, update: dict[str, Any] | None = None) -> Settings:
            return replace(self, _load_environment=False, **(update or {}))

        def apply_yaml(self, path: Path, *, preserve_environment: bool = False) -> Settings:
            flat = _flatten_yaml(path)
            if preserve_environment:
                flat = _without_environment_overrides(flat)
            merged = self.model_dump()
            merged.update(flat)
            return Settings(**merged, _load_environment=False)


def controller_config_path(environment: Mapping[str, str] | None = None) -> Path:
    """Find controller YAML without prematurely changing dependent Settings defaults."""
    values = os.environ if environment is None else environment

    def expand(value: str | Path) -> Path:
        return Path(os.path.expandvars(os.path.expanduser(str(value))))

    explicit = values.get("LOCAL_SHELL_MCP_CONFIG", "").strip()
    if explicit:
        return expand(explicit)
    workspace = expand(values.get("LOCAL_SHELL_MCP_WORKSPACE_ROOT") or DEFAULT_WORKSPACE_ROOT).resolve()
    state_dir = expand(values.get("LOCAL_SHELL_MCP_STATE_DIR") or DEFAULT_STATE_DIR).resolve()
    if _matches_default_path(state_dir, DEFAULT_STATE_DIR) and not _matches_default_path(workspace, DEFAULT_WORKSPACE_ROOT):
        state_dir = workspace / ".local-shell-mcp"
    return state_dir / "config.yaml"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    config = os.getenv("LOCAL_SHELL_MCP_CONFIG")
    config_path = controller_config_path()
    if config or config_path.is_file():
        settings = settings.apply_yaml(config_path, preserve_environment=True)
    settings = settings.with_workspace_relative_defaults()
    if not settings.stateless_controller:
        settings.workspace_root.mkdir(parents=True, exist_ok=True)
    if settings.state_backend in {"file", "sqlite"}:
        settings.state_dir.mkdir(parents=True, exist_ok=True)
    if settings.state_backend == "sqlite":
        # Import legacy identity and operation state before consulting OAuth.
        # Both SQLite and its migration use the standard library only.
        from .sqlite_store import SQLiteStateStore

        SQLiteStateStore(settings.state_dir)
    settings = _ensure_oauth_jwt_secret(settings)
    if settings.state_backend in {"file", "sqlite"}:
        settings.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        settings.agent_config_dir.mkdir(parents=True, exist_ok=True)
    return settings


def controller_base_url() -> str:
    """Advertised Controller URL, or its configured local listening address."""
    settings = get_settings()
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    host = settings.host
    if host in {"", "0.0.0.0", "::"}:
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{settings.port}"


def safe_settings_dump(settings: Settings | None = None) -> dict:
    """Return settings for diagnostics without exposing credentials or auth secrets."""

    data = (settings or get_settings()).model_dump(mode="json")
    for key in SENSITIVE_SETTING_KEYS:
        if key in data:
            value = data[key]
            if value in (None, "", []):
                data[key] = value
            else:
                data[key] = "<redacted>"
    return data


def validate_public_oauth_configuration(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    if settings.auth_mode != "oauth":
        return
    if (
        settings.oauth_jwt_secret in _WEAK_OAUTH_SECRET_VALUES
        or len(settings.oauth_jwt_secret.encode("utf-8")) < 32
    ):
        raise RuntimeError(
            "LOCAL_SHELL_MCP_OAUTH_JWT_SECRET must be at least 32 bytes of strong random data "
            "when OAuth authentication is enabled."
        )
    if not settings.public_base_url:
        return
    pin = (settings.oauth_admin_pin or "").strip()
    weak_pin_values = {"", "change-me", "change-me-long-random-pin"}
    if pin in weak_pin_values or len(pin) < 8:
        raise RuntimeError(
            "LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN must be set to a non-placeholder value of at least 8 characters "
            "when LOCAL_SHELL_MCP_PUBLIC_BASE_URL is configured."
        )
