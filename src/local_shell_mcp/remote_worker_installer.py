from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import __version__
from .process_utils import managed_process_kwargs
from .remote_worker_state import (
    read_worker_config,
    update_runtime_metadata,
    worker_runtime_dir,
    worker_state_dir,
)

_WORKER_MANIFEST_PATH = "/remote/worker-bundle.tgz?manifest=1"
_WINDOWS_PTY_REQUIREMENT = "pywinpty>=2.0.13"
_GUI_DEPENDENCY_LOCK = threading.Lock()
_GUI_DEPENDENCY_FAILURE_RETRY_S = 300.0
_GUI_DEPENDENCY_FAILURES: dict[str, tuple[float, dict[str, Any]]] = {}
_GUI_REQUIREMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "desktop-stream": (("httpx", "httpx>=0.27.0,<1"),),
    "win32": (("uiautomation", "uiautomation>=2.0.29,<3"),),
    "darwin": (
        ("ApplicationServices", "pyobjc-framework-ApplicationServices>=11.1,<13"),
        ("Quartz", "pyobjc-framework-Quartz>=11.1,<13"),
    ),
    "linux-x11": (("Xlib", "python-xlib>=0.33,<1"),),
    "linux-wayland": (("dbus_next", "dbus-next>=0.2.3,<1"),),
}
_DESKTOP_STREAM_REQUIREMENTS = (
    ("httpx", "httpx>=0.27,<1"),
    ("PIL", "pillow>=10.3,<13"),
)
_SIMPLE_REQUIREMENT_RE = re.compile(
    r"^(?P<distribution>[A-Za-z0-9_.-]+)>=(?P<minimum>\d+(?:\.\d+)*),<(?P<maximum>\d+(?:\.\d+)*)$"
)


def _gui_requirement_key(session_type: str | None) -> str | None:
    if sys.platform == "linux":
        normalized = str(session_type or "").strip().lower()
        if normalized in {"x11", "wayland"}:
            return f"linux-{normalized}"
        return None
    return sys.platform


def _version_release(value: str) -> tuple[int, ...] | None:
    match = re.match(r"^(\d+(?:\.\d+)*)", str(value).strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _release_compare(left: tuple[int, ...], right: tuple[int, ...]) -> int:
    length = max(len(left), len(right))
    normalized_left = left + (0,) * (length - len(left))
    normalized_right = right + (0,) * (length - len(right))
    return (normalized_left > normalized_right) - (normalized_left < normalized_right)


def _gui_requirement_satisfied(module_name: str, requirement: str) -> bool:
    try:
        importlib.import_module(module_name)
    except (ImportError, OSError):
        return False
    match = _SIMPLE_REQUIREMENT_RE.fullmatch(requirement)
    if match is None:
        return False
    try:
        installed = importlib.metadata.version(match.group("distribution"))
    except importlib.metadata.PackageNotFoundError:
        return False
    installed_release = _version_release(installed)
    minimum = _version_release(match.group("minimum"))
    maximum = _version_release(match.group("maximum"))
    if installed_release is None or minimum is None or maximum is None:
        return False
    return (
        _release_compare(installed_release, minimum) >= 0
        and _release_compare(installed_release, maximum) < 0
    )



def worker_dependency_dir() -> Path:
    python_tag = f"py{sys.version_info.major}{sys.version_info.minor}"
    return worker_state_dir() / "dependencies" / python_tag


def _activate_worker_dependency_dir(path: Path) -> None:
    value = str(path.resolve())
    if value not in sys.path:
        sys.path.insert(0, value)
    current = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry]
    if value not in current:
        os.environ["PYTHONPATH"] = os.pathsep.join([value, *current])


def ensure_platform_dependencies() -> dict[str, Any]:
    path = worker_dependency_dir()
    _activate_worker_dependency_dir(path)
    if sys.platform != "win32":
        return {"available": True, "installed": False, "path": str(path)}
    try:
        module = importlib.import_module("winpty")
    except (ImportError, OSError):
        module = None
    if module is not None and hasattr(module, "PtyProcess"):
        return {"available": True, "installed": False, "path": str(path)}

    path.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
        "--retries",
        "1",
        "--timeout",
        "5",
        "--target",
        str(path),
        _WINDOWS_PTY_REQUIREMENT,
    ]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            **managed_process_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "available": False,
            "installed": False,
            "path": str(path),
            "error": str(exc),
        }
    importlib.invalidate_caches()
    try:
        module = importlib.import_module("winpty")
    except (ImportError, OSError):
        module = None
    available = module is not None and hasattr(module, "PtyProcess")
    result: dict[str, Any] = {
        "available": available,
        "installed": available and completed.returncode == 0,
        "path": str(path),
    }
    if not available:
        result["error"] = (
            completed.stderr.strip()
            or completed.stdout.strip()
            or f"pip exited with code {completed.returncode}"
        )
    return result


def _ensure_gui_dependencies_unlocked(
    key: str | None,
    *,
    install_missing: bool = True,
    desktop_stream: bool = False,
) -> dict[str, Any]:
    path = worker_dependency_dir()
    _activate_worker_dependency_dir(path)
    required = _GUI_REQUIREMENTS.get(key or "", ())
    if key == "darwin" and sys.version_info < (3, 9):  # noqa: UP036
        required = (
            ("ApplicationServices", "pyobjc-framework-ApplicationServices>=10.3,<11"),
            ("Quartz", "pyobjc-framework-Quartz>=10.3,<11"),
        )
    if desktop_stream:
        required += _DESKTOP_STREAM_REQUIREMENTS
        # Stream dependencies have their own retry cache.
        key = f"{key or 'unknown'}:desktop-stream"
    if not required:
        return {
            "available": True,
            "installed": False,
            "path": str(path),
            "missing": [],
        }

    missing: list[tuple[str, str]] = []
    for module_name, requirement in required:
        if not _gui_requirement_satisfied(module_name, requirement):
            missing.append((module_name, requirement))
    if not missing:
        if key:
            _GUI_DEPENDENCY_FAILURES.pop(key, None)
        return {
            "available": True,
            "installed": False,
            "path": str(path),
            "missing": [],
        }

    if not install_missing:
        return {
            "available": False,
            "installed": False,
            "path": str(path),
            "missing": [module for module, _requirement in missing],
            "error": (
                "GUI dependencies are not installed; an execute-authorized GUI "
                "operation is required to install them"
            ),
        }

    if key:
        cached = _GUI_DEPENDENCY_FAILURES.get(key)
        if cached is not None:
            retry_at, cached_result = cached
            if time.monotonic() < retry_at:
                return dict(cached_result)
            _GUI_DEPENDENCY_FAILURES.pop(key, None)

    path.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
        "--retries",
        "1",
        "--timeout",
        "10",
        "--target",
        str(path),
        "--upgrade",
        *[requirement for _module_name, requirement in missing],
    ]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
            **managed_process_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result = {
            "available": False,
            "installed": False,
            "path": str(path),
            "missing": [module for module, _requirement in missing],
            "error": str(exc),
        }
        if key:
            _GUI_DEPENDENCY_FAILURES[key] = (
                time.monotonic() + _GUI_DEPENDENCY_FAILURE_RETRY_S,
                dict(result),
            )
        return result

    importlib.invalidate_caches()
    still_missing: list[str] = []
    for module_name, requirement in missing:
        sys.modules.pop(module_name, None)
        if not _gui_requirement_satisfied(module_name, requirement):
            still_missing.append(module_name)
    available = not still_missing
    result: dict[str, Any] = {
        "available": available,
        "installed": available and completed.returncode == 0,
        "path": str(path),
        "missing": still_missing,
    }
    if not available:
        result["error"] = (
            completed.stderr.strip()
            or completed.stdout.strip()
            or f"pip exited with code {completed.returncode}"
        )
        if key:
            _GUI_DEPENDENCY_FAILURES[key] = (
                time.monotonic() + _GUI_DEPENDENCY_FAILURE_RETRY_S,
                dict(result),
            )
    elif key:
        _GUI_DEPENDENCY_FAILURES.pop(key, None)
    return result


def ensure_gui_dependencies(
    session_type: str | None = None,
    *,
    install_missing: bool = True,
    desktop_stream: bool = False,
) -> dict[str, Any]:
    with _GUI_DEPENDENCY_LOCK:
        return _ensure_gui_dependencies_unlocked(
            _gui_requirement_key(session_type),
            install_missing=install_missing,
            desktop_stream=desktop_stream,
        )


def ensure_desktop_stream_dependencies() -> dict[str, Any]:
    """Install the optional pooled transport only when a desktop stream is requested."""
    with _GUI_DEPENDENCY_LOCK:
        return _ensure_gui_dependencies_unlocked("desktop-stream")


_MAX_WORKER_DOWNLOAD_BYTES = 32 * 1024 * 1024


def _fetch_bytes(url: str, timeout: float = 60) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        raise ValueError("worker bundle URL must use HTTP(S)")

    # On Windows the Worker uses curl for its long-poll transport.  Reuse that
    # TLS/proxy stack for upgrades; urllib was repeatedly timing out during
    # TLS handshakes on Windows machines even when their curl poll succeeded.
    curl = (shutil.which("curl.exe") or shutil.which("curl")) if sys.platform == "win32" else None
    if curl:
        command = [
            curl,
            "--fail", "--silent", "--show-error", "--location",
            "--connect-timeout", "10",
            "--max-time", str(max(1, int(timeout))),
            "--retry", "3", "--retry-delay", "2", "--retry-connrefused",
            "--retry-max-time", str(max(1, int(timeout))),
            "--max-filesize", str(_MAX_WORKER_DOWNLOAD_BYTES),
            "--header", "Cache-Control: no-cache",
            "--header", "Pragma: no-cache",
            "--user-agent", f"local-shell-mcp-worker/{__version__}",
            url,
        ]
        try:
            result = subprocess.run(  # noqa: S603
                command,
                capture_output=True,
                check=False,
                timeout=timeout + 15,
                **managed_process_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("Windows worker download timed out") from exc
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"Windows worker download failed (curl exit {result.returncode}): "
                f"{detail[:240]}"
            )
        if len(result.stdout) > _MAX_WORKER_DOWNLOAD_BYTES:
            raise ValueError("worker download exceeded maximum bundle size")
        return result.stdout

    request = urllib.request.Request(
        url,
        headers={
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": f"local-shell-mcp-worker/{__version__}",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        data = response.read(_MAX_WORKER_DOWNLOAD_BYTES + 1)
        if len(data) > _MAX_WORKER_DOWNLOAD_BYTES:
            raise ValueError("worker download exceeded maximum bundle size")
        return data


def fetch_manifest(server: str) -> dict[str, Any]:
    url = server.rstrip("/") + _WORKER_MANIFEST_PATH
    data = json.loads(_fetch_bytes(url).decode("utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("invalid remote worker manifest")
    digest = str(data.get("sha256") or "")
    bundle_url = str(data.get("url") or "")
    if len(digest) != 64 or not bundle_url:
        raise ValueError("remote worker manifest is incomplete")
    # Controller manifests historically contain the public OAuth origin.
    # For the standard bundled runtime route, fetch through the same ingress
    # as the manifest so an old public origin is not required after migration.
    parsed = urllib.parse.urlsplit(bundle_url)
    if parsed.path == "/remote/worker-bundle.tgz" and not parsed.fragment:
        bundle_url = urllib.parse.urlunsplit(("", "", parsed.path, parsed.query, ""))
    data["url"] = urllib.parse.urljoin(server.rstrip("/") + "/", bundle_url)
    return data


def _safe_extract(archive: Path, destination: Path) -> None:
    destination_resolved = destination.resolve()
    with tarfile.open(archive, mode="r:gz") as tar:
        for member in tar.getmembers():
            target = (destination / member.name).resolve()
            if target != destination_resolved and destination_resolved not in target.parents:
                raise ValueError(f"unsafe worker bundle path: {member.name}")
            if member.issym() or member.islnk():
                raise ValueError(f"worker bundle links are not supported: {member.name}")
        tar.extractall(destination)  # noqa: S202


def _preflight_runtime(extracted: Path, scratch: Path) -> None:
    """Exercise the isolated Worker import chain before replacing a working runtime."""
    package = extracted / "local_shell_mcp"
    required = ("__init__.py", "remote_worker.py", "remote_worker_cli.py", "settings.py")
    missing = [name for name in required if not (package / name).is_file()]
    if missing:
        raise ValueError(f"worker bundle is missing required modules: {', '.join(missing)}")

    python = Path(sys.executable)
    if sys.platform == "win32" and python.name.lower() == "pythonw.exe":
        candidate = python.with_name("python.exe")
        if not candidate.is_file():
            raise RuntimeError(f"python.exe is required to validate Windows Worker: {candidate}")
        python = candidate

    env = os.environ.copy()
    env.update(
        PYTHONPATH=str(extracted),
        LOCAL_SHELL_MCP_STATE_BACKEND="file",
        LOCAL_SHELL_MCP_AUTH_MODE="none",
        LOCAL_SHELL_MCP_WORKSPACE_ROOT=str(scratch),
        LOCAL_SHELL_MCP_STATE_DIR=str(scratch / "state"),
        LOCAL_SHELL_MCP_WORKER_STATE_DIR=str(scratch / "worker-state"),
        LOCAL_SHELL_MCP_CONFIG="",
    )
    script = """
import sys
sys.path.insert(0, sys.argv[1])
import local_shell_mcp.remote_worker
import local_shell_mcp.remote_worker_cli
from local_shell_mcp.settings import get_settings
assert get_settings().state_backend == 'file'
"""
    try:
        result = subprocess.run(  # noqa: S603
            [str(python), "-c", script, str(extracted)],
            env=env,
            cwd=scratch,
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
            **managed_process_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("new Worker runtime failed preflight: startup timed out") from exc
    if result.returncode:
        details = (result.stderr or result.stdout or "").strip()[-1200:]
        raise RuntimeError(f"new Worker runtime failed preflight: {details}")


def rollback_pending_runtime() -> bool:
    """Restore the proven worker after an unsuccessful candidate startup."""
    from .remote_worker_bootstrap import _rollback

    state = worker_state_dir()
    if not (state / "runtime.pending.json").exists():
        return False
    return _rollback(state)


def confirm_runtime_healthy() -> None:
    """Commit a candidate only after the controller accepts an actual poll."""
    state = worker_state_dir()
    pending = state / "runtime.pending.json"
    if not pending.exists():
        return
    journal = json.loads(pending.read_text(encoding="utf-8"))
    # A host interruption can occur between swapping the runtime and writing
    # its digest; finish that metadata commit before deleting the journal.
    if journal.get("candidate_digest"):
        update_runtime_metadata(
            str(journal["candidate_digest"]), str(journal.get("candidate_version") or "")
        )
    pending.unlink()
    (state / "runtime.attempted").unlink(missing_ok=True)
    shutil.rmtree(state / "runtime.previous", ignore_errors=True)
    if sys.platform == "win32":
        from .remote_worker_state import refresh_worker_bootstrap

        # The old runtime prepared its own bootstrap before the upgrade.
        # Publish the now-proven supervisor for the next service restart.
        refresh_worker_bootstrap()


def install_or_update_runtime(server: str, *, force: bool = False) -> dict[str, Any]:
    manifest = fetch_manifest(server)
    digest = str(manifest["sha256"])
    version = str(manifest.get("bundle_version") or "")
    runtime = worker_runtime_dir()
    state_dir = worker_state_dir()
    pending = state_dir / "runtime.pending.json"
    backup = state_dir / "runtime.previous"
    try:
        current = read_worker_config()
    except (FileNotFoundError, ValueError):
        current = {}
    if not force and runtime.is_dir() and current.get("runtime_digest") == digest:
        return {"updated": False, "sha256": digest, "version": version, "runtime": str(runtime)}
    if pending.exists():
        raise RuntimeError("worker runtime upgrade is already awaiting startup verification")

    state_dir.mkdir(parents=True, exist_ok=True)
    payload = _fetch_bytes(str(manifest["url"]), timeout=120)
    actual = hashlib.sha256(payload).hexdigest()
    if actual != digest:
        raise ValueError(f"worker bundle checksum mismatch: expected {digest}, got {actual}")

    with tempfile.TemporaryDirectory(prefix="runtime-install-", dir=state_dir) as temporary:
        temporary_path = Path(temporary)
        archive = temporary_path / "worker.tgz"
        extracted = temporary_path / "runtime"
        archive.write_bytes(payload)
        extracted.mkdir()
        _safe_extract(archive, extracted)
        if not (extracted / "local_shell_mcp").is_dir():
            raise ValueError("worker bundle does not contain local_shell_mcp")
        _preflight_runtime(extracted, temporary_path)

        staged = state_dir / f"runtime.next.{os.getpid()}"
        shutil.rmtree(staged, ignore_errors=True)
        shutil.copytree(extracted, staged)
        try:
            # A stale backup without a journal is left by a completed upgrade.
            if backup.exists():
                shutil.rmtree(backup)
            if runtime.exists():
                journal = {
                    "previous_digest": str(current.get("runtime_digest") or ""),
                    "previous_version": str(current.get("runtime_version") or ""),
                    "candidate_digest": digest,
                    "candidate_version": version,
                }
                journal_file = state_dir / f"runtime.pending.{os.getpid()}.tmp"
                journal_file.write_text(json.dumps(journal, sort_keys=True), encoding="utf-8")
                journal_file.replace(pending)
                runtime.replace(backup)
            staged.replace(runtime)
            if current:
                update_runtime_metadata(digest, version)
        except Exception:
            if pending.exists():
                rollback_pending_runtime()
            raise
        finally:
            shutil.rmtree(staged, ignore_errors=True)

    return {"updated": True, "sha256": digest, "version": version, "runtime": str(runtime)}
