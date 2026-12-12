from __future__ import annotations

import errno
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_shell_mcp import remote_worker_service as service


def _configure(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PATH", "/usr/bin")


def test_install_and_manage_systemd_service(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(service, "service_kind", lambda: "systemd")

    def fake_run(command, *, check=True):
        calls.append((command, check))
        output = "active\n" if "is-active" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(service, "_run", fake_run)
    result = service.install_service(start=True)
    assert result["kind"] == "systemd"
    assert service._systemd_unit_path().exists()  # noqa: SLF001
    assert "Environment=LOCAL_SHELL_MCP_WORKER_MANAGED=1" in service._systemd_unit_path().read_text()
    assert any(command[:3] == ["systemctl", "--user", "enable"] for command, _ in calls)
    assert any(command[:3] == ["systemctl", "--user", "restart"] for command, _ in calls)
    assert not any("--now" in command for command, _ in calls)

    status = service.service_status()
    assert status["installed"] is True
    assert status["running"] is True
    service.stop_service()
    service.start_service()
    removed = service.uninstall_service()
    assert removed["uninstalled"] is True
    assert not service._systemd_unit_path().exists()  # noqa: SLF001


def test_systemd_install_enables_linger_noninteractively(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("USER", "alice")
    monkeypatch.setattr(service, "service_kind", lambda: "systemd")
    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"loginctl", "sudo"} else None,
    )
    calls = []

    def fake_run(command, *, check=True):
        calls.append((command, check))
        if "show-user" in command:
            return subprocess.CompletedProcess(command, 0, stdout="no\n", stderr="")
        if "enable-linger" in command and command[0].endswith("loginctl"):
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="authentication required")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(service, "_run", fake_run)
    result = service.install_service(start=False)
    assert result["linger_enabled"] is True
    assert result["boot_persistent"] is True
    assert any(
        command[:3] == ["/usr/bin/sudo", "-n", "/usr/bin/loginctl"]
        and command[-2:] == ["enable-linger", "alice"]
        for command, _ in calls
    )


def test_systemd_install_reports_disabled_linger(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("USER", "alice")
    monkeypatch.setattr(service, "service_kind", lambda: "systemd")
    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: "/usr/bin/loginctl" if name == "loginctl" else None,
    )

    def fake_run(command, *, check=True):
        if "show-user" in command:
            return subprocess.CompletedProcess(command, 0, stdout="no\n", stderr="")
        if "enable-linger" in command:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="access denied")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(service, "_run", fake_run)
    result = service.install_service(start=False)
    assert result["linger_enabled"] is False
    assert result["boot_persistent"] is False
    assert "sudo loginctl enable-linger alice" in result["warning"]


def test_systemd_install_attempts_linger_when_status_is_unknown(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("USER", "alice")
    monkeypatch.setattr(service, "service_kind", lambda: "systemd")
    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"loginctl", "sudo"} else None,
    )
    calls = []

    def fake_run(command, *, check=True):
        calls.append((command, check))
        if "show-user" in command:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="user lookup failed")
        if "enable-linger" in command and command[0].endswith("loginctl"):
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="authentication required")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(service, "_run", fake_run)
    result = service.install_service(start=False)
    assert result["linger_enabled"] is True
    assert result["boot_persistent"] is True
    assert any(
        command[:3] == ["/usr/bin/sudo", "-n", "/usr/bin/loginctl"]
        and command[-2:] == ["enable-linger", "alice"]
        for command, _ in calls
    )


def test_systemd_install_warns_when_loginctl_is_unavailable(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("USER", "alice")
    monkeypatch.setattr(service, "service_kind", lambda: "systemd")
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=True: subprocess.CompletedProcess(
            command, 0, stdout="", stderr=""
        ),
    )

    result = service.install_service(start=False)
    assert result["linger_enabled"] is None
    assert result["boot_persistent"] is False
    assert "loginctl is unavailable" in result["warning"]


def test_systemd_detection_requires_a_working_user_manager(monkeypatch):
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=False: subprocess.CompletedProcess(command, 1, stdout="", stderr="no bus"),
    )
    assert service.service_kind() == "process"


def test_service_kind_detects_launchd_and_process(monkeypatch):
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/bin/launchctl")
    assert service.service_kind() == "launchd"
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    assert service.service_kind() == "process"


def test_service_kind_detects_windows_scheduled_task(monkeypatch):
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service, "_powershell_executable", lambda: "powershell.exe")
    assert service.service_kind() == "scheduled-task"
    monkeypatch.setattr(service, "_powershell_executable", lambda: None)
    assert service.service_kind() == "process"


def test_run_powershell_uses_available_shell_and_requires_one(monkeypatch):
    calls = []
    monkeypatch.setattr(service, "_powershell_executable", lambda: "powershell.exe")
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=True: calls.append((command, check))
        or subprocess.CompletedProcess(command, 0, stdout="ok", stderr=""),
    )
    result = service._run_powershell("Write-Output ok", check=False)  # noqa: SLF001
    assert result.stdout == "ok"
    assert calls == [
        (["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Write-Output ok"], False)
    ]

    monkeypatch.setattr(service, "_powershell_executable", lambda: None)
    with pytest.raises(RuntimeError, match="PowerShell is required"):
        service._run_powershell("Write-Output ok")  # noqa: SLF001


def test_install_and_manage_windows_scheduled_task(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    launcher = tmp_path / "bin" / "local-shell-mcp.cmd"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setattr(service, "install_launcher", lambda: launcher)
    monkeypatch.setattr(service, "ensure_user_bin_on_path", lambda: [])
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service, "service_kind", lambda: "scheduled-task")
    monkeypatch.setattr(service, "_powershell_executable", lambda: "powershell.exe")
    pythonw = tmp_path / "pythonw.exe"
    pythonw.write_bytes(b"")
    monkeypatch.setattr(service, "_windows_pythonw_executable", lambda: pythonw)
    state = {"installed": False, "value": 3}
    scripts = []

    def fake_status():
        if not state["installed"]:
            return None
        name = "Running" if state["value"] == 4 else "Ready"
        return {"state": state["value"], "state_name": name}

    def fake_powershell(script, *, check=True):
        scripts.append((script, check))
        if "Unregister-ScheduledTask" in script:
            state["installed"] = False
        elif "Register-ScheduledTask" in script:
            state["installed"] = True
            state["value"] = 3
        elif "Start-ScheduledTask" in script:
            state["value"] = 4
        elif "Stop-ScheduledTask" in script:
            state["value"] = 3
        return subprocess.CompletedProcess(["powershell"], 0, stdout="", stderr="")

    monkeypatch.setattr(service, "_windows_task_status", fake_status)
    monkeypatch.setattr(service, "_run_powershell", fake_powershell)

    result = service.install_service(start=True)
    service_file = service._windows_task_launcher_path()  # noqa: SLF001
    assert result["kind"] == "scheduled-task"
    assert result["service_file"] == str(service_file)
    assert service_file.exists()
    launcher_text = service_file.read_text(encoding="utf-8")
    assert "os.environ['LOCAL_SHELL_MCP_WORKER_MANAGED'] = \"1\"" in launcher_text
    assert 'os.environ["LOCAL_SHELL_MCP_WORKER_STATE_DIR"] = STATE_DIR' in launcher_text
    assert 'runpy.run_path(' in launcher_text
    assert 'open(LOG_PATH, "a", encoding="utf-8", buffering=1)' in launcher_text
    registration = next(script for script, _ in scripts if "Register-ScheduledTask" in script)
    assert "New-ScheduledTaskTrigger -AtLogOn -User $user" in registration
    assert "-LogonType Interactive -RunLevel Limited" in registration
    assert "-RestartCount 999" in registration
    assert str(pythonw) in registration
    assert "New-ScheduledTaskAction -Execute $env:ComSpec" not in registration
    assert service.service_status()["running"] is True

    assert service.stop_service()["running"] is False
    assert service.start_service()["running"] is True
    assert service.uninstall_service()["uninstalled"] is True
    assert state["installed"] is False
    assert not service_file.exists()


def test_windows_task_status_parses_state_and_handles_missing_task(monkeypatch):
    monkeypatch.setattr(
        service,
        "_run_powershell",
        lambda script, check=False: subprocess.CompletedProcess(
            ["powershell"], 0, stdout='{"state":4,"state_name":"Running"}', stderr=""
        ),
    )
    assert service._windows_task_status() == {"state": 4, "state_name": "Running"}  # noqa: SLF001

    monkeypatch.setattr(
        service,
        "_run_powershell",
        lambda script, check=False: subprocess.CompletedProcess(
            ["powershell"], 3, stdout="", stderr="missing"
        ),
    )
    assert service._windows_task_status() is None  # noqa: SLF001

    monkeypatch.setattr(
        service,
        "_run_powershell",
        lambda script, check=False: subprocess.CompletedProcess(
            ["powershell"], 0, stdout="unexpected output", stderr=""
        ),
    )
    with pytest.raises(RuntimeError, match="invalid status data"):
        service._windows_task_status()  # noqa: SLF001

    monkeypatch.setattr(
        service,
        "_run_powershell",
        lambda script, check=False: subprocess.CompletedProcess(
            ["powershell"], 1, stdout="", stderr="access denied"
        ),
    )
    with pytest.raises(RuntimeError, match="access denied"):
        service._windows_task_status()  # noqa: SLF001


def test_windows_service_refresh_and_process_fallback(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    service._write_windows_task_launcher()  # noqa: SLF001
    monkeypatch.setattr(service, "service_kind", lambda: "scheduled-task")
    registrations = []
    monkeypatch.setattr(
        service,
        "_register_windows_task",
        lambda service_file: registrations.append(service_file),
    )
    monkeypatch.setattr(
        service,
        "_windows_task_status",
        lambda: {"state": 3, "state_name": "Ready"},
    )
    refreshed = service.refresh_installed_service_definition()
    assert refreshed == service._windows_task_launcher_path()  # noqa: SLF001
    assert refreshed.exists()
    assert 'runpy.run_path(' in refreshed.read_text(encoding="utf-8")
    assert registrations == [refreshed]

    monkeypatch.setattr(service, "_windows_task_status", lambda: None)
    monkeypatch.setattr(service, "_read_pid", lambda: 42)
    status = service.service_status()
    assert status["kind"] == "process"
    assert status["pid"] == 42
    assert status["running"] is True


def test_launchd_install_start_and_status(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(service, "service_kind", lambda: "launchd")
    monkeypatch.setattr(service.os, "getuid", lambda: 501, raising=False)

    def fake_run(command, *, check=True):
        calls.append((command, check))
        return subprocess.CompletedProcess(command, 0, stdout="loaded", stderr="")

    monkeypatch.setattr(service, "_run", fake_run)
    service.install_service(start=True)
    plist_path = service._launchd_plist_path()  # noqa: SLF001
    assert plist_path.exists()
    environment = plistlib.loads(plist_path.read_bytes())["EnvironmentVariables"]
    assert environment["LOCAL_SHELL_MCP_WORKER_MANAGED"] == "1"
    assert environment["PATH"] == ":".join(
        [
            str(service.worker_launcher_path().parent),
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/local/sbin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )
    assert service.service_status()["running"] is True
    service.start_service()
    service.stop_service()
    assert any(command[1] == "bootstrap" for command, _ in calls if command[0] == "launchctl")


def test_launchd_plist_path_does_not_inherit_installer_environment(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    first = service._write_launchd_plist().read_bytes()  # noqa: SLF001
    monkeypatch.setenv("PATH", "/tmp/transient-bin:/usr/bin")
    second = service._write_launchd_plist().read_bytes()  # noqa: SLF001

    assert second == first
    path = plistlib.loads(second)["EnvironmentVariables"]["PATH"]
    assert "/tmp/transient-bin" not in path


def test_launchd_path_preserves_sanitized_session_entries(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/bin/launchctl")

    def fake_run(command, *, check=True):
        assert command == ["launchctl", "getenv", "PATH"]
        assert check is False
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="/nix/var/nix/profiles/default/bin:relative::/opt/local/bin:/usr/bin\n",
            stderr="",
        )

    monkeypatch.setattr(service, "_run", fake_run)
    assert service._launchd_path() == ":".join(  # noqa: SLF001
        [
            str(service.worker_launcher_path().parent),
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/local/sbin",
            "/nix/var/nix/profiles/default/bin",
            "/opt/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )


def test_prepare_launchd_worker_environment_preserves_custom_launcher(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    custom_launcher = tmp_path / "custom-bin" / "local-shell-mcp"
    plist_path = service._launchd_plist_path()  # noqa: SLF001
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.fwerkor.local-shell-mcp-worker",
                "ProgramArguments": [str(custom_launcher), "worker", "run"],
            }
        )
    )
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service, "service_kind", lambda: "launchd")
    monkeypatch.setattr(service, "_current_worker_is_managed", lambda: True)
    monkeypatch.setattr(
        service, "_launchd_session_path_entries", lambda: ("/opt/local/bin",)
    )

    assert service.prepare_worker_service_environment() == plist_path
    expected_path = [
        str(custom_launcher.parent),
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        "/usr/local/sbin",
        "/opt/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    assert os.environ["PATH"] == ":".join(expected_path)
    payload = plistlib.loads(plist_path.read_bytes())
    assert payload["ProgramArguments"][0] == str(custom_launcher)
    assert payload["EnvironmentVariables"]["PATH"] == ":".join(expected_path)


def test_prepare_worker_environment_ignores_darwin_process_fallback(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", "/custom/bin:/usr/bin")
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service, "service_kind", lambda: "process")
    monkeypatch.setattr(service, "_current_worker_is_managed", lambda: True)

    assert service.prepare_worker_service_environment() is None
    assert os.environ["PATH"] == "/custom/bin:/usr/bin"


def test_process_fallback_start_stop_and_stale_pid(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "service_kind", lambda: "process")
    process = SimpleNamespace(pid=123, terminate=lambda: None)
    popen_calls = []

    def fake_popen(*args, **kwargs):
        popen_calls.append((args, kwargs))
        return process

    monkeypatch.setattr(service.subprocess, "Popen", fake_popen)
    running = {123: True}
    monkeypatch.setattr(service, "_pid_is_running", lambda pid: running.get(pid, False))
    monkeypatch.setattr(
        service,
        "_process_identity",
        lambda pid: "worker-identity" if running.get(pid, False) else None,
    )
    signals = []

    def fake_kill(pid, sig):
        signals.append((pid, sig))
        running[pid] = False

    monkeypatch.setattr(service.os, "kill", fake_kill)
    service.install_service(start=True)
    record = json.loads(service.worker_pid_path().read_text(encoding="utf-8"))
    assert record == {"identity": "worker-identity", "pid": 123, "version": 1}
    assert popen_calls[0][0][0][-1] == str(service.worker_bootstrap_path())
    assert "PYTHONPATH" in popen_calls[0][1]["env"]
    assert service.service_status()["running"] is True
    if os.name == "nt":
        def fake_taskkill(command, **kwargs):
            assert command[1:] == ["/PID", "123", "/T", "/F"]
            signals.append((123, "taskkill"))
            running[123] = False

        monkeypatch.setattr(service, "_run", fake_taskkill)
        monkeypatch.setattr(service, "_wait_for_windows_worker_unlock", lambda: None)
    service.stop_service()
    assert signals
    assert not service.worker_pid_path().exists()

    service.worker_pid_path().write_text(
        json.dumps({"version": 1, "pid": 999, "identity": "old"}), encoding="utf-8"
    )
    monkeypatch.setattr(service, "_process_identity", lambda pid: "different")
    assert service.service_status()["pid"] is None
    assert not service.worker_pid_path().exists()


def test_worker_run_lock_rejects_duplicate_and_reports_owner(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)

    with (
        service.worker_run_lock(),
        pytest.raises(service.WorkerAlreadyRunningError, match="already running"),
        service.worker_run_lock(),
    ):
        pass

    assert service.worker_lock_path().exists()
    with service.worker_run_lock():
        pass


def test_managed_worker_waits_for_existing_lock(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_MANAGED", "1")
    attempts = 0
    sleeps = []

    def fake_lock(handle):  # noqa: ANN001, ARG001
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise BlockingIOError

    monkeypatch.setattr(service, "_lock_worker_file", fake_lock)
    monkeypatch.setattr(service, "_unlock_worker_file", lambda handle: None)
    monkeypatch.setattr(service.time, "sleep", sleeps.append)

    with service.worker_run_lock():
        pass

    assert attempts == 2
    assert sleeps == [5.0]


@pytest.mark.parametrize(
    ("system", "command_output"),
    [
        ("Linux", "123\n"),
        ("Darwin", "service = {\n    pid = 123\n}\n"),
    ],
)
def test_legacy_managed_service_is_identified_by_pid(
    tmp_path, monkeypatch, system, command_output
):
    _configure(tmp_path, monkeypatch)
    monkeypatch.delenv("LOCAL_SHELL_MCP_WORKER_MANAGED", raising=False)
    monkeypatch.setattr(service.platform, "system", lambda: system)
    monkeypatch.setattr(service.os, "getpid", lambda: 123)
    monkeypatch.setattr(service.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(service.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=False: subprocess.CompletedProcess(
            command, 0, stdout=command_output, stderr=""
        ),
    )
    if system == "Linux":
        service._systemd_unit_path().parent.mkdir(parents=True, exist_ok=True)  # noqa: SLF001
        service._systemd_unit_path().touch()  # noqa: SLF001
    else:
        service._launchd_plist_path().parent.mkdir(parents=True, exist_ok=True)  # noqa: SLF001
        service._launchd_plist_path().touch()  # noqa: SLF001

    assert service._current_worker_is_managed() is True  # noqa: SLF001


def test_manual_worker_is_not_mistaken_for_managed_service(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.delenv("LOCAL_SHELL_MCP_WORKER_MANAGED", raising=False)
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    monkeypatch.setattr(service.os, "getpid", lambda: 456)
    monkeypatch.setattr(service.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=False: subprocess.CompletedProcess(
            command, 0, stdout="123\n", stderr=""
        ),
    )
    service._systemd_unit_path().parent.mkdir(parents=True, exist_ok=True)  # noqa: SLF001
    service._systemd_unit_path().touch()  # noqa: SLF001

    assert service._current_worker_is_managed() is False  # noqa: SLF001


def test_worker_run_lock_propagates_non_contention_errors(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_MANAGED", "1")
    monkeypatch.setattr(
        service,
        "_lock_worker_file",
        lambda handle: (_ for _ in ()).throw(OSError(errno.EIO, "lock unavailable")),
    )
    monkeypatch.setattr(service.time, "sleep", lambda delay: pytest.fail("retried lock error"))

    with pytest.raises(OSError, match="lock unavailable"), service.worker_run_lock():
        pass


def test_worker_run_lock_recovers_after_process_exit(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    environment = os.environ.copy()
    source_root = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source_root, environment.get("PYTHONPATH", "")) if part
    )
    code = """
import os
from local_shell_mcp.remote_worker_service import worker_run_lock

lock = worker_run_lock()
lock.__enter__()
os._exit(0)
"""
    completed = subprocess.run(
        [sys.executable, "-c", code],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr

    with service.worker_run_lock():
        pass


@pytest.mark.skipif(os.name == "nt", reason="POSIX flock inheritance; Windows restarts via supervisor")
def test_worker_run_lock_survives_reexec(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    script = tmp_path / "reexec-lock.py"
    script.write_text(
        """
import os
import subprocess
import sys

from local_shell_mcp.remote_worker_service import (
    WorkerAlreadyRunningError,
    prepare_worker_lock_reexec,
    worker_run_lock,
)

if len(sys.argv) > 1 and sys.argv[1] == "probe":
    try:
        with worker_run_lock():
            raise SystemExit(0)
    except WorkerAlreadyRunningError:
        raise SystemExit(2)

if os.environ.get("LSM_LOCK_REEXEC_STAGE") == "2":
    with worker_run_lock():
        probe = subprocess.run([sys.executable, __file__, "probe"], check=False)
        if probe.returncode != 2:
            raise SystemExit(f"competing worker acquired inherited lock: {probe.returncode}")
        print("lock inherited", flush=True)
else:
    with worker_run_lock():
        os.environ["LSM_LOCK_REEXEC_STAGE"] = "2"
        prepare_worker_lock_reexec()
        os.execv(sys.executable, [sys.executable, __file__])
""",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    source_root = str(Path(__file__).resolve().parents[1] / "src")
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source_root, environment.get("PYTHONPATH", "")) if part
    )

    completed = subprocess.run(
        [sys.executable, str(script)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "lock inherited"


def test_process_environment_scrubs_inherited_worker_scope(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", "/stale/workspace")
    monkeypatch.setenv("LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER", "false")
    env = service._process_environment()  # noqa: SLF001
    assert "LOCAL_SHELL_MCP_WORKSPACE_ROOT" not in env
    assert "LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER" not in env
    assert env["LOCAL_SHELL_MCP_WORKER_STATE_DIR"] == str((tmp_path / "state").resolve())
    assert env["LOCAL_SHELL_MCP_WORKER_MANAGED"] == "1"


def test_process_fallback_is_reported_without_native_service_file(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    service.install_launcher()
    monkeypatch.setattr(service, "service_kind", lambda: "systemd")
    monkeypatch.setattr(service, "_read_pid", lambda: 77)
    status = service.service_status()
    assert status["kind"] == "process"
    assert status["installed"] is True
    assert status["running"] is True
    assert status["pid"] == 77


def test_legacy_pid_is_migrated_only_after_identity_verification(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    service.worker_pid_path().parent.mkdir(parents=True)
    service.worker_pid_path().write_text("42\n", encoding="utf-8")
    monkeypatch.setattr(service, "_process_identity", lambda pid: "verified")
    assert service._read_pid() == 42  # noqa: SLF001
    record = json.loads(service.worker_pid_path().read_text(encoding="utf-8"))
    assert record["identity"] == "verified"


def test_process_identity_helpers(monkeypatch):
    monkeypatch.setattr(service, "_is_worker_command", lambda command: True)
    if service.Path("/proc").is_dir():
        identity = service._linux_process_identity(os.getpid())  # noqa: SLF001
        assert identity and identity.startswith("linux:")

    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=False: subprocess.CompletedProcess(
            command,
            0,
            stdout="Mon Jul 16 12:00:00 2026 python -m local_shell_mcp.main worker run\n",
            stderr="",
        ),
    )
    assert service._posix_process_identity(10).startswith("posix:")  # noqa: SLF001

    monkeypatch.setattr(service.shutil, "which", lambda name: "powershell")
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=False: subprocess.CompletedProcess(
            command,
            0,
            stdout="20260716120000|python -m local_shell_mcp.main worker run\n",
            stderr="",
        ),
    )
    assert service._windows_process_identity(10).startswith("windows:")  # noqa: SLF001


def test_process_identity_dispatch_and_rejections(monkeypatch):
    monkeypatch.setattr(service, "_pid_is_running", lambda pid: False)
    assert service._process_identity(1) is None  # noqa: SLF001
    monkeypatch.setattr(service, "_pid_is_running", lambda pid: True)
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    monkeypatch.setattr(service, "_windows_process_identity", lambda pid: "windows-id")
    assert service._process_identity(1) == "windows-id"  # noqa: SLF001
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service, "_posix_process_identity", lambda pid: "posix-id")
    assert service._process_identity(1) == "posix-id"  # noqa: SLF001


def test_start_process_rejects_unverifiable_child(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    terminated = []
    process = SimpleNamespace(pid=55, terminate=lambda: terminated.append(True))
    monkeypatch.setattr(service, "_read_pid", lambda: None)
    monkeypatch.setattr(service.subprocess, "Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr(service, "_process_identity", lambda pid: None)
    monkeypatch.setattr(service.time, "sleep", lambda delay: None)
    with pytest.raises(RuntimeError, match="could not be verified"):
        service._start_process()  # noqa: SLF001
    assert terminated


def test_low_level_service_helpers(monkeypatch):
    captured = []
    monkeypatch.setattr(
        service.subprocess,
        "run",
        lambda command, **kwargs: captured.append((command, kwargs))
        or subprocess.CompletedProcess(command, 0, stdout="ok", stderr=""),
    )
    assert service._run(["tool"]).stdout == "ok"  # noqa: SLF001
    assert captured[0][1]["capture_output"] is True

    monkeypatch.delattr(service.os, "getuid", raising=False)
    assert service._user_id() == 0  # noqa: SLF001
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    assert service._systemd_user_available() is False  # noqa: SLF001

    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    monkeypatch.setattr(service, "_systemd_user_available", lambda: True)
    assert service.service_kind() == "systemd"


def test_pid_and_command_validation(monkeypatch):
    assert service._pid_is_running(0) is False  # noqa: SLF001
    monkeypatch.setattr(service.os, "name", "posix")
    monkeypatch.setattr(service.os, "kill", lambda pid, sig: None)
    assert service._pid_is_running(3) is True  # noqa: SLF001
    monkeypatch.setattr(service.os, "kill", lambda pid, sig: (_ for _ in ()).throw(OSError()))
    assert service._pid_is_running(3) is False  # noqa: SLF001

    assert service._is_worker_command("python -m local_shell_mcp.main worker run") is True  # noqa: SLF001
    assert service._is_worker_command("python -m local_shell_mcp.remote_worker run") is True  # noqa: SLF001
    assert service._is_worker_command("python something else") is False  # noqa: SLF001


def test_process_identity_failure_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "Path", lambda value: tmp_path / str(value).lstrip("/"))
    assert service._linux_process_identity(1) is None  # noqa: SLF001

    proc = tmp_path / "proc" / "2"
    proc.mkdir(parents=True)
    (proc / "stat").write_text("invalid", encoding="utf-8")
    (proc / "cmdline").write_bytes(b"not-worker\0")
    assert service._linux_process_identity(2) is None  # noqa: SLF001

    (proc / "stat").write_text("2 (worker) S short", encoding="utf-8")
    (proc / "cmdline").write_bytes(b"python\0-m\0local_shell_mcp.main\0worker\0run\0")
    assert service._linux_process_identity(2) is None  # noqa: SLF001

    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    assert service._windows_process_identity(1) is None  # noqa: SLF001
    monkeypatch.setattr(service.shutil, "which", lambda name: "powershell")
    monkeypatch.setattr(
        service,
        "_run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 1, stdout="", stderr="bad"),
    )
    assert service._windows_process_identity(1) is None  # noqa: SLF001
    monkeypatch.setattr(
        service,
        "_run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, stdout="|not-worker", stderr=""),
    )
    assert service._windows_process_identity(1) is None  # noqa: SLF001
    assert service._posix_process_identity(1) is None  # noqa: SLF001


def test_read_pid_missing_and_malformed(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    assert service._read_pid() is None  # noqa: SLF001
    service.worker_pid_path().parent.mkdir(parents=True)
    service.worker_pid_path().write_text("not-json-or-pid", encoding="utf-8")
    assert service._read_pid() is None  # noqa: SLF001
    assert not service.worker_pid_path().exists()


def test_start_process_returns_when_already_running(monkeypatch):
    monkeypatch.setattr(service, "_read_pid", lambda: 99)
    monkeypatch.setattr(service.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("spawned"))
    service._start_process()  # noqa: SLF001


def test_windows_process_start_branch(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    process = SimpleNamespace(pid=77, terminate=lambda: None)
    captured = []
    monkeypatch.setattr(service, "_read_pid", lambda: None)
    monkeypatch.setattr(
        service,
        "os",
        SimpleNamespace(name="nt", environ=os.environ, pathsep=os.pathsep),
    )
    monkeypatch.setattr(service.subprocess, "CREATE_NEW_PROCESS_GROUP", 1, raising=False)
    monkeypatch.setattr(service.subprocess, "DETACHED_PROCESS", 2, raising=False)
    monkeypatch.setattr(
        service.subprocess,
        "Popen",
        lambda *args, **kwargs: captured.append(kwargs) or process,
    )
    monkeypatch.setattr(service, "_process_identity", lambda pid: "verified")
    written = []
    monkeypatch.setattr(service, "_write_pid", lambda pid, identity: written.append((pid, identity)))
    service._start_process()  # noqa: SLF001
    assert captured[0]["creationflags"] == 3
    assert "start_new_session" not in captured[0]
    assert written == [(77, "verified")]


@pytest.mark.skipif(os.name == "nt", reason="POSIX termination path")
def test_stop_process_force_kills_only_verified_pid(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "_read_pid", lambda: 42)
    monkeypatch.setattr(service, "_pid_is_running", lambda pid: True)
    monkeypatch.setattr(service.time, "sleep", lambda delay: None)
    signals = []
    monkeypatch.setattr(service.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    service._stop_process()  # noqa: SLF001
    assert len(signals) == 2


def test_install_without_start_and_launchd_retry_paths(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "install_launcher", lambda: tmp_path / "launcher")
    monkeypatch.setattr(service, "ensure_user_bin_on_path", lambda: [])
    monkeypatch.setattr(service, "_stop_process", lambda: None)
    calls = []
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, check=True: calls.append((command, check))
        or subprocess.CompletedProcess(command, 1 if "kickstart" in command else 0, stdout="", stderr=""),
    )

    monkeypatch.setattr(service, "service_kind", lambda: "systemd")
    result = service.install_service(start=False)
    assert result["started"] is False
    assert not any("--now" in command for command, _ in calls)

    monkeypatch.setattr(service, "service_kind", lambda: "launchd")
    service._write_launchd_plist()  # noqa: SLF001
    service.start_service()
    assert any(command[1] == "bootstrap" for command, _ in calls if command[0] == "launchctl")


def test_uninstall_removes_launchd_plist(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "service_kind", lambda: "process")
    monkeypatch.setattr(service, "stop_service", lambda: {})
    plist = service._write_launchd_plist()  # noqa: SLF001
    assert plist.exists()
    service.uninstall_service()
    assert not plist.exists()



def test_windows_refresh_does_not_replace_running_scheduled_task(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "service_kind", lambda: "scheduled-task")
    monkeypatch.setattr(service, "_windows_task_status", lambda: {"state": 4})
    launcher = tmp_path / "worker-service.pyw"
    monkeypatch.setattr(service, "_write_windows_task_launcher", lambda: launcher)
    monkeypatch.setattr(
        service, "_register_windows_task",
        lambda path: pytest.fail("replaced a running Windows scheduled task"),
    )
    assert service.refresh_installed_service_definition(register_task=False) == launcher



def test_windows_task_bootstrap_rolls_back_unstartable_new_runtime(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    from local_shell_mcp.remote_worker_state import worker_state_dir

    root = worker_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    broken = root / "runtime" / "local_shell_mcp"
    broken.mkdir(parents=True)
    (broken / "__init__.py").write_text("raise RuntimeError('cannot import new worker')\n")
    previous = root / "runtime.previous" / "local_shell_mcp"
    previous.mkdir(parents=True)
    (previous / "__init__.py").write_text("")
    (previous / "remote_worker.py").write_text("def main(argv=None): pass\n")
    (root / "runtime.pending.json").write_text(json.dumps({
        "previous_digest": "original", "previous_version": "6.0.0", "candidate_digest": "broken"
    }))
    (root / "config.json").write_text(json.dumps({
        "version": 1, "server": "https://s", "name": "worker-a",
        "workdir": str(tmp_path), "runtime_digest": "broken", "runtime_version": "6.0.1"
    }))
    from local_shell_mcp.remote_worker_state import install_launcher

    install_launcher()
    launcher = service._write_windows_task_launcher()  # noqa: SLF001
    result = subprocess.run(
        [sys.executable, str(launcher)],
        cwd=tmp_path, capture_output=True, text=True, timeout=12, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (root / "runtime" / "local_shell_mcp" / "remote_worker.py").is_file()
    assert json.loads((root / "config.json").read_text())["runtime_digest"] == "original"
    assert not (root / "runtime.pending.json").exists()
    assert "rolled back; reconnecting" in (root / "worker.log").read_text()


def test_managed_lock_contention_is_bounded_and_reports_owner(tmp_path, monkeypatch, capsys):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKER_MANAGED", "1")
    monkeypatch.setattr(service, "_WORKER_LOCK_WAIT_S", 0.01)
    with service.worker_run_lock():
        with pytest.raises(
            service.WorkerAlreadyRunningError, match=f"holder PID {os.getpid()}"
        ), service.worker_run_lock():
            pytest.fail("second worker acquired lock")
        assert str(os.getpid()) in capsys.readouterr().err
        assert json.loads(service._lock_owner_path().read_text())["pid"] == os.getpid()
    assert not service._lock_owner_path().exists()


def test_windows_service_refuses_restart_while_old_lock_survives(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "_run_powershell", lambda *args, **kwargs: None)
    with service.worker_run_lock():
        ticks = iter([0, 11])
        monkeypatch.setattr(service.time, "monotonic", lambda: next(ticks))
        with pytest.raises(service.WorkerAlreadyRunningError, match="still holds its lock"):
            service._stop_windows_task()


@pytest.mark.skipif(os.name != "nt", reason="requires Windows process APIs")
def test_windows_liveness_probe_does_not_kill_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert service._pid_is_running(child.pid)
        assert child.poll() is None
    finally:
        child.terminate()
        child.wait(timeout=10)
    assert not service._pid_is_running(child.pid)


def test_windows_stop_process_targets_only_verified_worker_tree(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(service, "_read_pid", lambda: 42)
    monkeypatch.setattr(service, "_pid_is_running", lambda pid: False)
    calls = []
    monkeypatch.setattr(service, "_run", lambda cmd, **kwargs: calls.append(cmd))
    monkeypatch.setattr(service, "_wait_for_windows_worker_unlock", lambda: calls.append("unlock"))
    service._stop_process()
    assert calls[0][-4:] == ["/PID", "42", "/T", "/F"]
    assert calls[1] == "unlock"


def test_systemd_install_restarts_active_service_when_start_true(tmp_path, monkeypatch):
    _configure(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "service_kind", lambda: "systemd")
    monkeypatch.setattr(service, "_ensure_systemd_linger", lambda: (True, None))
    unit = f"{service._SERVICE_NAME}.service"  # noqa: SLF001

    calls: list[list[str]] = []
    monkeypatch.setattr(
        service,
        "_run",
        lambda command, *, check=True: calls.append(list(command))
        or subprocess.CompletedProcess(command, 0, stdout="", stderr=""),
    )

    service.install_service(start=True)
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", unit],
        ["systemctl", "--user", "restart", unit],
    ]

    calls.clear()
    service.install_service(start=False)
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", unit],
    ]

