from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shlex
import stat
import sys
from pathlib import Path
from typing import Any

from .remote_worker_endpoint import https_origin

_CONFIG_FILE_NAME = "config.json"
_PATH_MARKER = "# local-shell-mcp"


def _is_windows() -> bool:
    return os.name == "nt"


def user_home() -> Path:
    configured = os.getenv("HOME") or os.getenv("USERPROFILE")
    return Path(configured).expanduser() if configured else Path.home()


def worker_state_dir() -> Path:
    configured = os.getenv("LOCAL_SHELL_MCP_WORKER_STATE_DIR")
    if configured:
        return Path(configured).expanduser()
    xdg_state_home = os.getenv("XDG_STATE_HOME")
    if xdg_state_home:
        return Path(xdg_state_home).expanduser() / "local-shell-mcp-worker"
    return user_home() / ".local" / "state" / "local-shell-mcp-worker"


def worker_runtime_dir() -> Path:
    return worker_state_dir() / "runtime"


def worker_bootstrap_path() -> Path:
    return worker_state_dir() / "worker-bootstrap.py"


def worker_config_path() -> Path:
    return worker_state_dir() / _CONFIG_FILE_NAME


def worker_log_path() -> Path:
    return worker_state_dir() / "worker.log"


def worker_pid_path() -> Path:
    return worker_state_dir() / "worker.pid"


def worker_lock_path() -> Path:
    return worker_state_dir() / "worker.lock"


def worker_launcher_path() -> Path:
    configured = os.getenv("LOCAL_SHELL_MCP_WORKER_BIN_DIR")
    root = Path(configured).expanduser() if configured else user_home() / ".local" / "bin"
    name = "local-shell-mcp.cmd" if _is_windows() else "local-shell-mcp"
    return root / name


def _atomic_write_text(
    path: Path,
    content: str,
    mode: int = 0o600,
    *,
    preserve_existing_mode: bool = False,
    durable: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    effective_mode = mode
    if preserve_existing_mode:
        with contextlib.suppress(OSError):
            effective_mode = stat.S_IMODE(path.stat().st_mode)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        if durable and os.name != "nt":
            temporary.chmod(effective_mode)
        else:
            with contextlib.suppress(OSError):
                temporary.chmod(effective_mode)
        handle.write(content)
        if durable:
            handle.flush()
            os.fsync(handle.fileno())
    temporary.replace(path)
    if durable and os.name != "nt":
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def read_worker_config() -> dict[str, Any]:
    path = worker_config_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"unsupported or invalid worker config: {path}")
    if not str(data.get("server") or ""):
        raise ValueError(f"worker config does not contain a server: {path}")
    return data


def worker_endpoint_migration_path() -> Path:
    return worker_state_dir() / "endpoint-migration.json"


def _endpoint_identity() -> tuple[Path, dict[str, Any]]:
    path = worker_state_dir() / "identity.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("access"), str) or not data["access"]:
        raise ValueError("worker endpoint migration requires an enrolled identity")
    return path, data


def _endpoint_identity_fingerprint(identity: dict[str, Any]) -> str:
    return hashlib.sha256(identity["access"].encode("utf-8")).hexdigest()


def read_worker_endpoint_migration() -> dict[str, Any] | None:
    try:
        migration = json.loads(worker_endpoint_migration_path().read_text(encoding="utf-8"))
        _, identity = _endpoint_identity()
    except FileNotFoundError:
        return None
    if not isinstance(migration, dict) or migration.get("version") != 1:
        raise ValueError("invalid worker endpoint migration record")
    if migration.get("identity") != _endpoint_identity_fingerprint(identity):
        return None
    source, target = migration.get("source"), migration.get("target")
    if (
        not isinstance(source, str) or not isinstance(target, str)
        or https_origin(source) == https_origin(target)
        or migration.get("selected") not in {source, target}
        or not isinstance(migration.get("retry_after"), (int, float))
        or not math.isfinite(migration["retry_after"])
    ):
        raise ValueError("invalid worker endpoint migration record")
    endpoints = {source, target}
    if identity.get("server") not in endpoints or read_worker_config()["server"] not in endpoints:
        return None
    return migration


def _write_endpoint_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n", durable=True)


def recover_worker_endpoint_migration() -> dict[str, Any] | None:
    migration = read_worker_endpoint_migration()
    if migration is None:
        return None
    config = read_worker_config()
    identity_path, identity = _endpoint_identity()
    endpoints = {migration["source"], migration["target"]}
    if config["server"] not in endpoints or identity.get("server") not in endpoints:
        # An explicit re-enrollment or manual change supersedes an old record.
        return None
    selected = migration["selected"]
    if identity["server"] != selected:
        _write_endpoint_json(identity_path, {**identity, "server": selected})
    if config["server"] != selected:
        _write_endpoint_json(worker_config_path(), {**config, "server": selected})
    return migration


def select_worker_endpoint(
    source: str, target: str, selected: str, *, retry_after: float = 0,
) -> dict[str, Any]:
    if https_origin(source) == https_origin(target) or selected not in {source, target}:
        raise ValueError("invalid worker endpoint selection")
    config = read_worker_config()
    _, identity = _endpoint_identity()
    if config["server"] not in {source, target} or identity.get("server") not in {source, target}:
        raise ValueError("worker configuration does not match the migration endpoints")
    migration = {
        "version": 1, "identity": _endpoint_identity_fingerprint(identity),
        "source": source, "target": target, "selected": selected, "retry_after": retry_after,
    }
    # The durable decision is published before either of the two existing files.
    # An interrupted write is repaired from this record at the next startup.
    _write_endpoint_json(worker_endpoint_migration_path(), migration)
    recovered = recover_worker_endpoint_migration()
    if recovered is None:
        raise RuntimeError("could not recover worker endpoint migration")
    return recovered


def clear_worker_endpoint_migration() -> None:
    worker_endpoint_migration_path().unlink(missing_ok=True)


def write_worker_config(
    *,
    server: str,
    name: str,
    workdir: str,
    runtime_digest: str = "",
    runtime_version: str = "",
) -> dict[str, Any]:
    data = {
        "version": 1,
        "server": server.rstrip("/"),
        "name": name,
        "workdir": workdir,
        "runtime_digest": runtime_digest,
        "runtime_version": runtime_version,
    }
    _atomic_write_text(worker_config_path(), json.dumps(data, indent=2, sort_keys=True) + "\n")
    return data


def update_runtime_metadata(digest: str, version: str) -> dict[str, Any]:
    data = read_worker_config()
    data["runtime_digest"] = digest
    data["runtime_version"] = version
    _atomic_write_text(worker_config_path(), json.dumps(data, indent=2, sort_keys=True) + "\n")
    return data


def refresh_worker_bootstrap() -> Path:
    bootstrap = worker_bootstrap_path()
    # Keep the proven supervisor during a trial upgrade. A broken new bundle
    # must not be allowed to overwrite its own recovery mechanism.
    if not (worker_state_dir() / "runtime.pending.json").exists() or not bootstrap.is_file():
        source = Path(__file__).with_name("remote_worker_bootstrap.py")
        _atomic_write_text(bootstrap, source.read_text(encoding="utf-8"))
    return bootstrap


def install_launcher() -> Path:
    launcher = worker_launcher_path()
    bootstrap = refresh_worker_bootstrap()
    state_home = str(worker_state_dir().resolve())
    python = str(Path(sys.executable).resolve())
    if _is_windows():
        script = f'''@echo off
setlocal
set "STATE_HOME={state_home}"
set "RUNTIME=%STATE_HOME%\\runtime"
if /I "%~1"=="worker" if /I "%~2"=="run" (
  "{python}" "{bootstrap}"
  exit /b %ERRORLEVEL%
)
set "PYTHONPATH=%RUNTIME%;%PYTHONPATH%"
"{python}" -m local_shell_mcp.remote_worker %*
exit /b %ERRORLEVEL%
'''
    else:
        script = f'''#!/bin/sh
set -eu
STATE_HOME={shlex.quote(state_home)}
RUNTIME="$STATE_HOME/runtime"
if [ "$#" -eq 2 ] && [ "$1" = worker ] && [ "$2" = run ]; then
  exec {shlex.quote(python)} {shlex.quote(str(bootstrap))}
fi
export PYTHONPATH="$RUNTIME${{PYTHONPATH:+:$PYTHONPATH}}"
exec {shlex.quote(python)} -m local_shell_mcp.remote_worker "$@"
'''
    _atomic_write_text(launcher, script, 0o755)
    return launcher


def _append_path_line(path: Path, line: str) -> bool:
    try:
        existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    if _PATH_MARKER in existing:
        return False
    separator = "" if not existing or existing.endswith("\n") else "\n"
    _atomic_write_text(
        path,
        existing + separator + line + "\n",
        0o644,
        preserve_existing_mode=True,
    )
    return True


def _ensure_windows_user_path(bin_dir: Path) -> None:
    import winreg

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        "Environment",
        0,
        winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
    ) as key:
        try:
            value, value_type = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            value, value_type = "", winreg.REG_EXPAND_SZ
        entries = [entry for entry in str(value).split(os.pathsep) if entry]
        normalized = {os.path.normcase(os.path.normpath(entry)) for entry in entries}
        candidate = str(bin_dir)
        if os.path.normcase(os.path.normpath(candidate)) not in normalized:
            entries.insert(0, candidate)
            winreg.SetValueEx(key, "Path", 0, value_type, os.pathsep.join(entries))


def ensure_user_bin_on_path(shell: str | None = None) -> list[Path]:
    bin_dir = worker_launcher_path().parent
    current = os.environ.get("PATH", "").split(os.pathsep)
    if str(bin_dir) not in current:
        os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")

    if _is_windows():
        _ensure_windows_user_path(bin_dir)
        return []

    home = user_home()
    default_bin = home / ".local" / "bin"
    posix_bin = '"$HOME/.local/bin"' if bin_dir == default_bin else shlex.quote(str(bin_dir))
    fish_bin = '"$HOME/.local/bin"' if bin_dir == default_bin else shlex.quote(str(bin_dir))
    shell_name = Path(shell or os.getenv("SHELL") or "sh").name
    targets: list[tuple[Path, str]] = [
        (home / ".profile", f"export PATH={posix_bin}:$PATH {_PATH_MARKER}")
    ]
    if shell_name == "bash":
        targets.append((home / ".bashrc", f"export PATH={posix_bin}:$PATH {_PATH_MARKER}"))
    elif shell_name == "zsh":
        targets.append((home / ".zshrc", f"export PATH={posix_bin}:$PATH {_PATH_MARKER}"))
    elif shell_name == "fish":
        targets.append(
            (
                home / ".config" / "fish" / "config.fish",
                f"fish_add_path --prepend {fish_bin} {_PATH_MARKER}",
            )
        )

    changed = []
    for path, line in targets:
        if _append_path_line(path, line):
            changed.append(path)
    return changed
