from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_shell_mcp import remote_worker_installer as installer
from local_shell_mcp import remote_worker_state as state


def _bundle() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        payloads = {
            "__init__.py": b'__version__ = "3.0.1"\n',
            "remote_worker.py": b"def main(argv=None): pass\n",
            "remote_worker_cli.py": b"def run_worker_cli(argv=None): pass\n",
            "settings.py": (
                b"from types import SimpleNamespace\n"
                b"def get_settings(): return SimpleNamespace(state_backend='file')\n"
            ),
            "example.py": b"value = 1\n",
        }
        for name, content in payloads.items():
            info = tarfile.TarInfo("local_shell_mcp/" + name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _configure(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_STATE_DIR", str(tmp_path / "state"))
    state.write_worker_config(server="https://example.test", name="worker", workdir=str(tmp_path))


def test_install_update_and_cache_runtime(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    payload = _bundle()
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(
        installer,
        "fetch_manifest",
        lambda server: {
            "schema_version": 1,
            "sha256": digest,
            "bundle_version": "3.0.1",
            "url": "https://example.test/bundle.tgz",
        },
    )
    monkeypatch.setattr(installer, "_fetch_bytes", lambda url, timeout=60: payload)

    result = installer.install_or_update_runtime("https://example.test")
    assert result["updated"] is True
    assert (state.worker_runtime_dir() / "local_shell_mcp" / "example.py").exists()
    assert state.read_worker_config()["runtime_digest"] == digest

    monkeypatch.setattr(installer, "_fetch_bytes", lambda *args, **kwargs: pytest.fail("downloaded"))
    cached = installer.install_or_update_runtime("https://example.test")
    assert cached["updated"] is False


def test_runtime_checksum_and_archive_validation(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    payload = _bundle()
    monkeypatch.setattr(
        installer,
        "fetch_manifest",
        lambda server: {
            "schema_version": 1,
            "sha256": "0" * 64,
            "bundle_version": "3.0.1",
            "url": "https://example.test/bundle.tgz",
        },
    )
    monkeypatch.setattr(installer, "_fetch_bytes", lambda url, timeout=60: payload)
    with pytest.raises(ValueError, match="checksum mismatch"):
        installer.install_or_update_runtime("https://example.test")

    archive = tmp_path / "unsafe.tgz"
    with tarfile.open(archive, mode="w:gz") as tar:
        info = tarfile.TarInfo("../escape")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="unsafe worker bundle path"):
        installer._safe_extract(archive, tmp_path / "extract")  # noqa: SLF001

    link_archive = tmp_path / "link.tgz"
    with tarfile.open(link_archive, mode="w:gz") as tar:
        info = tarfile.TarInfo("local_shell_mcp/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "target"
        tar.addfile(info)
    with pytest.raises(ValueError, match="links are not supported"):
        installer._safe_extract(link_archive, tmp_path / "extract-links")  # noqa: SLF001


def test_fetch_manifest_validation(monkeypatch):
    valid = {
        "schema_version": 1,
        "sha256": "a" * 64,
        "bundle_version": "3.0.0",
        "url": "/remote/worker-bundle.tgz",
    }
    requested = []

    def fetch(url):
        requested.append(url)
        return json.dumps(valid).encode()

    monkeypatch.setattr(installer, "_fetch_bytes", fetch)
    result = installer.fetch_manifest("https://example.test/base")
    assert requested == ["https://example.test/base/remote/worker-bundle.tgz?manifest=1"]
    assert result["url"] == "https://example.test/remote/worker-bundle.tgz"

    monkeypatch.setattr(installer, "_fetch_bytes", lambda url: b"{}")
    with pytest.raises(ValueError, match="invalid remote worker manifest"):
        installer.fetch_manifest("https://example.test")

    incomplete = {"schema_version": 1, "sha256": "short", "url": ""}
    monkeypatch.setattr(installer, "_fetch_bytes", lambda url: json.dumps(incomplete).encode())
    with pytest.raises(ValueError, match="manifest is incomplete"):
        installer.fetch_manifest("https://example.test")


def test_fetch_bytes_uses_urlopen_when_curl_is_unavailable(monkeypatch):
    # Windows normally prefers curl; force its absence to exercise urllib
    # instead of invoking the real curl executable against example.test.
    monkeypatch.setattr(installer.shutil, "which", lambda name: None)

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, size=-1):
            return b"payload"
    captured = []
    monkeypatch.setattr(
        installer.urllib.request,
        "urlopen",
        lambda request, timeout=60: captured.append((request, timeout)) or Response(),
    )
    assert installer._fetch_bytes("https://example.test/file", timeout=7) == b"payload"  # noqa: SLF001
    request, timeout = captured[0]
    assert request.full_url == "https://example.test/file"
    assert request.headers["Cache-control"] == "no-cache"
    assert request.headers["Pragma"] == "no-cache"
    assert request.headers["User-agent"] == f"local-shell-mcp-worker/{installer.__version__}"
    assert timeout == 7


def test_install_without_existing_config_rejects_incomplete_bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_STATE_DIR", str(tmp_path / "state"))
    payload_buffer = io.BytesIO()
    with tarfile.open(fileobj=payload_buffer, mode="w:gz") as tar:
        content = b"not a package"
        info = tarfile.TarInfo("other.txt")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    payload = payload_buffer.getvalue()
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(
        installer,
        "fetch_manifest",
        lambda server: {"sha256": digest, "bundle_version": "v", "url": "https://s/b.tgz"},
    )
    monkeypatch.setattr(installer, "_fetch_bytes", lambda *args, **kwargs: payload)
    with pytest.raises(ValueError, match="does not contain local_shell_mcp"):
        installer.install_or_update_runtime("https://s")



def test_worker_dependency_bootstrap_is_noop_off_windows(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")

    result = installer.ensure_platform_dependencies()

    assert result["available"] is True
    assert result["installed"] is False
    assert str(installer.worker_dependency_dir().resolve()) in installer.sys.path


def test_windows_worker_reuses_existing_pywinpty(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(
        installer.importlib,
        "import_module",
        lambda name: SimpleNamespace(PtyProcess=object()),
    )
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("pip should not run when pywinpty is available"),
    )

    result = installer.ensure_platform_dependencies()

    assert result["available"] is True
    assert result["installed"] is False


def test_windows_worker_reports_failed_import_after_successful_pip(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(installer.importlib, "import_module", missing)
    monkeypatch.setattr(installer.importlib, "invalidate_caches", lambda: None)
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 0, stdout="installed but unavailable", stderr=""
        ),
    )

    result = installer.ensure_platform_dependencies()

    assert result["available"] is False
    assert result["installed"] is False
    assert result["error"] == "installed but unavailable"

def test_windows_worker_installs_pywinpty_into_state_dir(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    imports = []

    def import_module(name):
        imports.append(name)
        if len(imports) == 1:
            raise ImportError(name)
        return SimpleNamespace(PtyProcess=object())

    captured = {}

    def run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="installed", stderr="")

    monkeypatch.setattr(installer.importlib, "import_module", import_module)
    monkeypatch.setattr(installer.importlib, "invalidate_caches", lambda: None)
    monkeypatch.setattr(installer.subprocess, "run", run)

    result = installer.ensure_platform_dependencies()

    target = installer.worker_dependency_dir()
    assert result["available"] is True
    assert result["installed"] is True
    assert captured["argv"][-1] == "pywinpty>=2.0.13"
    assert captured["argv"][captured["argv"].index("--target") + 1] == str(target)
    assert str(target.resolve()) in installer.sys.path
    assert captured["kwargs"]["timeout"] == 60


def test_windows_worker_falls_back_when_pywinpty_install_fails(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")

    def missing(name):
        raise ImportError(name)

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 60)

    monkeypatch.setattr(installer.importlib, "import_module", missing)
    monkeypatch.setattr(installer.subprocess, "run", timeout)

    result = installer.ensure_platform_dependencies()

    assert result["available"] is False
    assert result["installed"] is False
    assert "timed out" in result["error"]


def test_gui_dependency_bootstrap_reuses_available_modules(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    imported = []

    def import_module(name):
        imported.append(name)
        return SimpleNamespace()

    monkeypatch.setattr(installer.importlib, "import_module", import_module)
    monkeypatch.setattr(
        installer.importlib.metadata,
        "version",
        lambda name: {
            "python-xlib": "0.33",
            "dbus-next": "0.2.3",
        }[name],
    )
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("pip should not run when GUI deps are available"),
    )

    result = installer.ensure_gui_dependencies("x11")

    assert result["available"] is True
    assert result["installed"] is False
    assert result["missing"] == []
    assert imported == ["Xlib"]

    imported.clear()
    result = installer.ensure_gui_dependencies("wayland")
    assert result["available"] is True
    assert result["missing"] == []
    assert imported == ["dbus_next"]


def test_gui_dependency_bootstrap_installs_missing_modules(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    installed = False
    captured = {}

    def import_module(name):
        if not installed:
            raise ImportError(name)
        return SimpleNamespace()

    def run(argv, **kwargs):
        nonlocal installed
        installed = True
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, stdout="installed", stderr="")

    monkeypatch.setattr(installer.importlib, "import_module", import_module)
    monkeypatch.setattr(installer.importlib, "invalidate_caches", lambda: None)
    monkeypatch.setattr(installer.importlib.metadata, "version", lambda _name: "2.0.29")
    monkeypatch.setattr(installer.subprocess, "run", run)

    result = installer.ensure_gui_dependencies()

    assert result["available"] is True
    assert result["installed"] is True
    assert result["missing"] == []
    assert "uiautomation>=2.0.29,<3" in captured["argv"]
    assert captured["kwargs"]["timeout"] == 180


def test_gui_dependency_read_only_check_never_installs_missing_modules(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")

    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(installer.importlib, "import_module", missing)
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail(
            "read-only dependency checks must not invoke pip"
        ),
    )

    result = installer.ensure_gui_dependencies(install_missing=False)

    assert result["available"] is False
    assert result["installed"] is False
    assert result["missing"] == ["uiautomation"]
    assert "execute-authorized" in result["error"]
    assert not installer.worker_dependency_dir().exists()


def test_gui_dependency_bootstrap_rejects_importable_unsupported_version(
    tmp_path,
    monkeypatch,
):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    installed = False
    runs = []

    monkeypatch.setattr(installer.importlib, "import_module", lambda _name: SimpleNamespace())
    monkeypatch.setattr(
        installer.importlib.metadata,
        "version",
        lambda _name: "0.32" if not installed else "0.33",
    )
    monkeypatch.setattr(installer.importlib, "invalidate_caches", lambda: None)

    def run(argv, **_kwargs):
        nonlocal installed
        installed = True
        runs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="installed", stderr="")

    monkeypatch.setattr(installer.subprocess, "run", run)
    result = installer.ensure_gui_dependencies("x11")

    assert result["available"] is True
    assert result["installed"] is True
    assert len(runs) == 1
    assert "--upgrade" in runs[0]
    assert "python-xlib>=0.33,<1" in runs[0]


def test_gui_dependency_read_only_rejects_unsupported_version_without_install(
    tmp_path,
    monkeypatch,
):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(installer.importlib, "import_module", lambda _name: SimpleNamespace())
    monkeypatch.setattr(installer.importlib.metadata, "version", lambda _name: "0.32")
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("read-only version checks must not run pip"),
    )

    result = installer.ensure_gui_dependencies("x11", install_missing=False)

    assert result["available"] is False
    assert result["missing"] == ["Xlib"]
    assert "execute-authorized" in result["error"]


def test_gui_dependency_bootstrap_failure_is_nonfatal_status(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "darwin")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")

    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(installer.importlib, "import_module", missing)
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(args[0], 180)
        ),
    )

    result = installer.ensure_gui_dependencies()

    assert result["available"] is False
    assert result["installed"] is False
    assert result["missing"] == ["ApplicationServices", "Quartz"]
    assert "timed out" in result["error"]


def test_gui_dependency_failure_is_cached_between_polling_requests(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "darwin")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(installer, "_GUI_DEPENDENCY_FAILURES", {})

    installed = False
    runs = []

    def import_module(name):
        if not installed:
            raise ImportError(name)
        return SimpleNamespace()

    def run(*_args, **_kwargs):
        runs.append(True)
        return subprocess.CompletedProcess([], 1, stdout="", stderr="offline")

    monkeypatch.setattr(installer.importlib, "import_module", import_module)
    monkeypatch.setattr(installer.importlib, "invalidate_caches", lambda: None)
    monkeypatch.setattr(installer.importlib.metadata, "version", lambda _name: "11.1")
    monkeypatch.setattr(installer.subprocess, "run", run)

    first = installer.ensure_gui_dependencies()
    second = installer.ensure_gui_dependencies()
    assert first["available"] is False
    assert second == first
    assert len(runs) == 1

    installed = True
    third = installer.ensure_gui_dependencies()
    assert third["available"] is True
    assert len(runs) == 1


def test_gui_dependency_bootstrap_serializes_inflight_install(tmp_path, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")

    installed = False
    started = threading.Event()
    release = threading.Event()
    run_calls = []

    def import_module(name):
        if not installed:
            raise ImportError(name)
        return SimpleNamespace()

    def run(argv, **kwargs):
        nonlocal installed
        run_calls.append(argv)
        started.set()
        assert release.wait(timeout=2)
        installed = True
        return subprocess.CompletedProcess(argv, 0, stdout="installed", stderr="")

    monkeypatch.setattr(installer.importlib, "import_module", import_module)
    monkeypatch.setattr(installer.importlib, "invalidate_caches", lambda: None)
    monkeypatch.setattr(installer.importlib.metadata, "version", lambda _name: "2.0.29")
    monkeypatch.setattr(installer.subprocess, "run", run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(installer.ensure_gui_dependencies)
        assert started.wait(timeout=1)
        second = pool.submit(installer.ensure_gui_dependencies)
        time.sleep(0.05)
        assert len(run_calls) == 1
        release.set()
        first_result = first.result(timeout=2)
        second_result = second.result(timeout=2)

    assert first_result["available"] is True
    assert second_result["available"] is True
    assert len(run_calls) == 1


def test_gui_dependency_bootstrap_unknown_linux_session_is_noop(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail(
            "unknown/headless Linux session must not install GUI packages"
        ),
    )

    result = installer.ensure_gui_dependencies("unknown")

    assert result["available"] is True
    assert result["installed"] is False
    assert result["missing"] == []


def test_gui_dependency_bootstrap_unknown_platform_is_noop(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "plan9")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")

    result = installer.ensure_gui_dependencies()

    assert result["available"] is True
    assert result["installed"] is False
    assert result["missing"] == []


def test_windows_fetch_uses_curl_with_retry_and_tls_verification(monkeypatch):
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.shutil, "which", lambda name: "curl.exe" if name == "curl.exe" else None)
    invoked = []

    def run(command, **kwargs):
        invoked.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout=b"payload", stderr=b"")

    monkeypatch.setattr(installer.subprocess, "run", run)
    assert installer._fetch_bytes("https://example.test/worker", timeout=20) == b"payload"  # noqa: SLF001
    command, kwargs = invoked[0]
    assert command[0] == "curl.exe"
    assert "--retry" in command and "--retry-max-time" in command
    assert "--fail" in command and "--location" in command
    assert "--insecure" not in command and "-k" not in command
    assert kwargs["timeout"] == 35


def test_windows_fetch_rejects_bad_response_and_timeout(monkeypatch):
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.shutil, "which", lambda name: "curl.exe" if name == "curl.exe" else None)
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 22, stdout=b"<html>error</html>", stderr=b"HTTP 530"
        ),
    )
    with pytest.raises(RuntimeError, match="curl exit 22"):
        installer._fetch_bytes("https://example.test/worker")  # noqa: SLF001

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 30)

    monkeypatch.setattr(installer.subprocess, "run", timeout)
    with pytest.raises(TimeoutError, match="download timed out"):
        installer._fetch_bytes("https://example.test/worker", timeout=15)  # noqa: SLF001


def test_preflight_fails_closed_before_overwriting_existing_worker(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    original = state.worker_runtime_dir() / "local_shell_mcp"
    original.mkdir(parents=True)
    (original / "marker").write_text("original")
    before = state.read_worker_config()
    payload = _bundle()
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(
        installer,
        "fetch_manifest",
        lambda server: {"sha256": digest, "bundle_version": "bad", "url": "https://s/b.tgz"},
    )
    monkeypatch.setattr(installer, "_fetch_bytes", lambda *args, **kwargs: payload)
    monkeypatch.setattr(
        installer,
        "_preflight_runtime",
        lambda *args: (_ for _ in ()).throw(RuntimeError("invalid new worker")),
    )

    with pytest.raises(RuntimeError, match="invalid new worker"):
        installer.install_or_update_runtime("https://s")
    assert (original / "marker").read_text() == "original"
    assert state.read_worker_config() == before


def test_preflight_of_actual_worker_bundle(tmp_path):
    from local_shell_mcp.remote_worker_routes import worker_bundle_bytes

    with tarfile.open(fileobj=io.BytesIO(worker_bundle_bytes()), mode="r:gz") as archive:
        archive.extractall(tmp_path / "runtime", filter="data")

    installer._preflight_runtime(tmp_path / "runtime", tmp_path)  # noqa: SLF001


def test_preflight_rejects_missing_worker_dependency(tmp_path):
    package = tmp_path / "runtime" / "local_shell_mcp"
    package.mkdir(parents=True)
    for name in ("__init__.py", "remote_worker.py", "remote_worker_cli.py", "settings.py"):
        (package / name).write_text("")
    (package / "remote_worker_cli.py").write_text("import local_shell_mcp.missing_dependency")
    with pytest.raises(RuntimeError, match="failed preflight"):
        installer._preflight_runtime(tmp_path / "runtime", tmp_path)  # noqa: SLF001



def test_windows_upgrade_retains_previous_runtime_until_healthy_poll(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    original = state.worker_runtime_dir() / "local_shell_mcp"
    original.mkdir(parents=True)
    (original / "marker").write_text("prior runtime")
    monkeypatch.setattr(installer.sys, "platform", "win32")
    payload = _bundle()
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(
        installer,
        "fetch_manifest",
        lambda server: {"sha256": digest, "bundle_version": "3.0.1", "url": "https://s/b.tgz"},
    )
    monkeypatch.setattr(installer, "_fetch_bytes", lambda *args, **kwargs: payload)

    result = installer.install_or_update_runtime("https://s")
    assert result["updated"] is True
    prior = state.worker_state_dir() / "runtime.previous"
    pending = state.worker_state_dir() / "runtime.pending.json"
    assert (prior / "local_shell_mcp" / "marker").read_text() == "prior runtime"
    assert pending.is_file()
    assert state.read_worker_config()["runtime_digest"] == digest

    monkeypatch.setattr(
        installer,
        "fetch_manifest",
        lambda server: {"sha256": "1" * 64, "bundle_version": "4.0.0", "url": "https://s/b.tgz"},
    )
    with pytest.raises(RuntimeError, match="already awaiting startup verification"):
        installer.install_or_update_runtime("https://s", force=True)

    installer.confirm_runtime_healthy()
    assert not prior.exists()
    assert not pending.exists()
    assert state.read_worker_config()["runtime_digest"] == digest


@pytest.mark.parametrize("requirement,version", [
    ("unversioned", "1.0"),
    ("demo>=1.0,<2", None),
    ("demo>=1.0,<2", "unknown"),
])
def test_gui_requirement_rejects_unverifiable_distribution(monkeypatch, requirement, version):
    monkeypatch.setattr(installer.importlib, "import_module", lambda name: object())
    def distribution_version(name):
        if version is None:
            raise installer.importlib.metadata.PackageNotFoundError(name)
        return version
    monkeypatch.setattr(installer.importlib.metadata, "version", distribution_version)
    assert not installer._gui_requirement_satisfied("demo", requirement)  # noqa: SLF001


@pytest.mark.parametrize("url", ["file:///tmp/bundle", "https:///missing-host"])
def test_download_rejects_non_network_sources(url):
    with pytest.raises(ValueError, match="HTTP"):
        installer._fetch_bytes(url)  # noqa: SLF001


def test_urllib_download_rejects_oversized_response(monkeypatch):
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer, "_MAX_WORKER_DOWNLOAD_BYTES", 3)
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, size):
            assert size == 4
            return b"abcd"
    monkeypatch.setattr(installer.urllib.request, "urlopen", lambda *a, **kw: Response())
    with pytest.raises(ValueError, match="maximum bundle size"):
        installer._fetch_bytes("https://example.test/bundle")  # noqa: SLF001


def test_preflight_pythonw_requires_console_interpreter(tmp_path, monkeypatch):
    package = tmp_path / "local_shell_mcp"
    package.mkdir()
    for name in ("__init__.py", "remote_worker.py", "remote_worker_cli.py", "settings.py"):
        (package / name).write_text("")
    monkeypatch.setattr(installer.sys, "platform", "win32")
    monkeypatch.setattr(installer.sys, "executable", str(tmp_path / "pythonw.exe"))
    with pytest.raises(RuntimeError, match="python.exe is required"):
        installer._preflight_runtime(tmp_path, tmp_path)  # noqa: SLF001
    (tmp_path / "python.exe").touch()
    def timeout(argv, **kwargs):
        assert argv[0] == str(tmp_path / "python.exe")
        assert kwargs["env"]["LOCAL_SHELL_MCP_STATE_BACKEND"] == "file"
        raise subprocess.TimeoutExpired(argv, 20)
    monkeypatch.setattr(installer.subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="startup timed out"):
        installer._preflight_runtime(tmp_path, tmp_path)  # noqa: SLF001


def test_runtime_transaction_recovers_failed_swap(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    runtime = state.worker_runtime_dir()
    runtime.mkdir(parents=True)
    (runtime / "known-good").write_text("original")
    state.update_runtime_metadata("old-digest", "old-version")
    backup = state.worker_state_dir() / "runtime.previous"
    backup.mkdir()
    (backup / "stale").touch()
    payload = _bundle()
    monkeypatch.setattr(installer, "fetch_manifest", lambda server: {
        "sha256": hashlib.sha256(payload).hexdigest(), "bundle_version": "3.0.1",
        "url": "https://example.test/bundle",
    })
    monkeypatch.setattr(installer, "_fetch_bytes", lambda *args, **kwargs: payload)
    replace = Path.replace
    def fail_candidate(path, target):
        if path.name.startswith("runtime.next."):
            raise OSError("disk failure installing candidate")
        return replace(path, target)
    monkeypatch.setattr(Path, "replace", fail_candidate)
    with pytest.raises(OSError, match="disk failure"):
        installer.install_or_update_runtime("https://example.test")
    assert (runtime / "known-good").read_text() == "original"
    assert state.read_worker_config()["runtime_digest"] == "old-digest"
    assert not (state.worker_state_dir() / "runtime.pending.json").exists()
    assert not backup.exists()
    assert not list(state.worker_state_dir().glob("runtime.next.*"))
    assert installer.rollback_pending_runtime() is False
    installer.confirm_runtime_healthy()


@pytest.mark.parametrize("pip_succeeds", [True, False])
def test_desktop_transport_installed_only_on_demand(tmp_path, monkeypatch, pip_succeeds):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(installer.sys, "platform", "linux")
    monkeypatch.setattr(installer.sys, "path", list(installer.sys.path))
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setattr(installer, "_GUI_DEPENDENCY_FAILURES", {})
    calls = []
    installed = False

    def satisfied(module, requirement):
        assert module == "httpx"
        assert requirement == "httpx>=0.27.0,<1"
        return installed

    def run(argv, **kwargs):
        nonlocal installed
        calls.append(argv)
        installed = pip_succeeds
        return subprocess.CompletedProcess(argv, 0 if installed else 1, stdout="", stderr="offline")

    monkeypatch.setattr(installer, "_gui_requirement_satisfied", satisfied)
    monkeypatch.setattr(installer.subprocess, "run", run)
    monkeypatch.setattr(installer.importlib, "invalidate_caches", lambda: None)
    # The installer invalidates failed imports, not the test suite's real httpx.
    monkeypatch.setattr(installer.sys, "modules", dict(installer.sys.modules))

    assert installer.ensure_platform_dependencies()["available"]
    assert calls == []
    first = installer.ensure_desktop_stream_dependencies()
    assert first["available"] is pip_succeeds
    assert first["installed"] is pip_succeeds
    assert len(calls) == 1
    assert calls[0][-1] == "httpx>=0.27.0,<1"
    assert calls[0][calls[0].index("--target") + 1] == str(installer.worker_dependency_dir())
    second = installer.ensure_desktop_stream_dependencies()
    assert second["available"] is pip_succeeds
    assert len(calls) == 1
    if not pip_succeeds:
        assert second["error"] == "offline"
