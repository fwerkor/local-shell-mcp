from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from edge_case_support import _FakeHandle, _MemoryStateStore

import local_shell_mcp.jobs as jobs_module


def test_jobs_nonfile_store_recovers_and_rejects_invalid_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_module, "audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        jobs_module, "get_settings", lambda: SimpleNamespace(state_backend="memory")
    )
    valid = (
        '{"version":' + str(jobs_module.JOB_STORE_VERSION) + ',"jobs":[{"job_id":"ok"}]}'
    ).encode()

    store = _MemoryStateStore(
        {
            jobs_module.JOB_STORE_FILE_NAME: b"[]",
            jobs_module.JOB_STORE_BACKUP_FILE_NAME: valid,
        }
    )
    monkeypatch.setattr(jobs_module, "get_state_store", lambda: store)
    assert jobs_module._load_store()["jobs"] == [{"job_id": "ok"}]

    store.values = {
        jobs_module.JOB_STORE_FILE_NAME: b'{"version":999,"jobs":[]}',
        jobs_module.JOB_STORE_BACKUP_FILE_NAME: (
            '{"version":' + str(jobs_module.JOB_STORE_VERSION) + ',"jobs":"bad"}'
        ).encode(),
    }
    with pytest.raises(RuntimeError, match="unreadable"):
        jobs_module._load_store()

    store.values = {
        jobs_module.JOB_STORE_FILE_NAME: None,
        jobs_module.JOB_STORE_BACKUP_FILE_NAME: valid,
    }
    assert jobs_module._load_store()["jobs"] == [{"job_id": "ok"}]

def test_jobs_remove_attempt_files_stateless_keeps_requested_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _MemoryStateStore(
        {
            "job-logs/job_x/1.log": b"1",
            "job-logs/job_x/2.log": b"2",
            "job-logs/job_x/3.log": b"3",
        }
    )
    monkeypatch.setattr(
        jobs_module, "get_settings", lambda: SimpleNamespace(stateless_controller=True)
    )
    monkeypatch.setattr(jobs_module, "get_state_store", lambda: store)
    jobs_module._remove_attempt_files("job_x", keep_attempt=2)
    assert store.deleted == ["job-logs/job_x/1.log", "job-logs/job_x/3.log"]

def test_jobs_windows_lock_helpers_and_contention(monkeypatch: pytest.MonkeyPatch) -> None:
    modes: list[int] = []

    class FakeMsvcrt:
        LK_NBLCK = 3
        LK_UNLCK = 4

        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            assert (fd, count) == (7, 1)
            modes.append(mode)

    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
    monkeypatch.setattr(jobs_module.os, "name", "nt")
    handle = _FakeHandle()
    assert jobs_module._try_lock_store_file(handle) is True
    jobs_module._unlock_store_file(handle)
    assert modes == [3, 4]

    class ContendedMsvcrt(FakeMsvcrt):
        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            raise OSError(11, "busy")

    monkeypatch.setitem(sys.modules, "msvcrt", ContendedMsvcrt)
    assert jobs_module._try_lock_store_file(handle) is False

    class BrokenMsvcrt(FakeMsvcrt):
        @staticmethod
        def locking(fd: int, mode: int, count: int) -> None:
            raise OSError(5, "broken")

    monkeypatch.setitem(sys.modules, "msvcrt", BrokenMsvcrt)
    with pytest.raises(OSError):
        jobs_module._try_lock_store_file(handle)

def test_jobs_idempotency_scans_malformed_and_conflicting_records() -> None:
    fingerprint = "fp"
    key_hash = jobs_module._idempotency_key_hash("key")
    job = {
        "job_id": "j",
        "idempotency_requests": [
            "bad",
            {"action": "other", "key_hash": key_hash, "fingerprint": fingerprint},
            {"action": "retry", "key_hash": key_hash, "fingerprint": fingerprint},
        ],
    }
    store = {"jobs": [{"job_id": "skip", "idempotency_requests": "bad"}, job]}
    assert (
        jobs_module._find_idempotent_job(store, action="retry", key="key", fingerprint=fingerprint)
        is job
    )
    with pytest.raises(ValueError, match="different request"):
        jobs_module._find_idempotent_job(
            {
                "jobs": [
                    {
                        "idempotency_requests": [
                            {
                                "action": "retry",
                                "key_hash": key_hash,
                                "fingerprint": "different",
                            }
                        ]
                    }
                ]
            },
            action="retry",
            key="key",
            fingerprint=fingerprint,
        )

def test_jobs_read_log_tail_state_and_file_edges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _MemoryStateStore({"job-logs/j/1.log": b"one\ntwo\nthree\n"})
    monkeypatch.setattr(jobs_module, "get_state_store", lambda: store)
    monkeypatch.setattr(
        jobs_module,
        "get_settings",
        lambda: SimpleNamespace(max_job_log_bytes=1024),
    )
    assert jobs_module._read_log_tail("state://job-logs/j/1.log", 2) == "two\nthree\n"
    assert jobs_module._read_log_tail(str(tmp_path / "missing.log"), 3) == ""
    log = tmp_path / "job.log"
    log.write_bytes(b"a\nb\nc\n")
    assert jobs_module._read_log_tail(str(log), 2) == "b\nc\n"

def test_jobs_managed_store_update_timeout_nonfile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextlib.contextmanager
    def busy_store():
        raise TimeoutError("busy")
        yield {}

    monkeypatch.setattr(jobs_module, "_store_transaction", busy_store)
    monkeypatch.setattr(jobs_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(jobs_module, "audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        jobs_module, "get_settings", lambda: SimpleNamespace(state_backend="memory")
    )
    with pytest.raises(TimeoutError, match="unable to update"):
        jobs_module._managed_store_update("update_progress", "job_x", {})


def test_run_job_runner_cli_survives_broken_stdout_pipe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    command_file = tmp_path / "cmd.txt"
    log_file = tmp_path / "job.log"
    status_file = tmp_path / "status.json"
    command_file.write_text("echo pipe-ok", encoding="utf-8")

    class _BrokenBuffer:
        def write(self, _data: bytes) -> int:
            raise BrokenPipeError("broken stdout")

        def flush(self) -> None:
            raise BrokenPipeError("broken stdout")

    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=_BrokenBuffer()))
    shell_bin = "/bin/sh" if os.name == "posix" else os.environ.get("COMSPEC", "cmd.exe")
    with pytest.raises(SystemExit) as exc_info:
        jobs_module.run_job_runner_cli(
            [
                "--cwd",
                str(tmp_path),
                "--shell",
                shell_bin,
                "--command-file",
                str(command_file),
                "--log-file",
                str(log_file),
                "--status-file",
                str(status_file),
                "--max-log-bytes",
                "65536",
            ]
        )

    assert exc_info.value.code == 0
    assert "pipe-ok" in log_file.read_text(encoding="utf-8")
    status = json.loads(status_file.read_text(encoding="utf-8"))
    assert status["exit_code"] == 0
    assert status["error"] is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal and process-group cleanup")
def test_run_job_runner_cli_reaps_child_process_group_on_sigterm(tmp_path: Path) -> None:
    command_file = tmp_path / "cmd.txt"
    log_file = tmp_path / "job.log"
    status_file = tmp_path / "status.json"
    pid_file = tmp_path / "child.pid"
    command_file.write_text(f"sleep 60 & echo $! > '{pid_file}'; wait\n", encoding="utf-8")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(jobs_module.__file__).resolve().parents[1])
    runner = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            "import sys; from local_shell_mcp.jobs import run_job_runner_cli; "
            "run_job_runner_cli(sys.argv[1:])",
            "--cwd",
            str(tmp_path),
            "--shell",
            "/bin/sh",
            "--command-file",
            str(command_file),
            "--log-file",
            str(log_file),
            "--status-file",
            str(status_file),
            "--max-log-bytes",
            "65536",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    child_pid: int | None = None
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if pid_file.exists():
                raw = pid_file.read_text(encoding="utf-8").strip()
                if raw.isdigit():
                    child_pid = int(raw)
                    break
            time.sleep(0.05)
        assert child_pid is not None, "child process did not start"
        runner.send_signal(signal.SIGTERM)
        runner.wait(timeout=5.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
        status = json.loads(status_file.read_text(encoding="utf-8"))
        assert status["exit_code"] == 128 + signal.SIGTERM
    finally:
        if runner.poll() is None:
            runner.kill()
            runner.wait(timeout=2.0)
        if child_pid is not None:
            with contextlib.suppress(OSError):
                os.kill(child_pid, signal.SIGKILL)


def test_active_job_session_ids_skips_finished_jobs(monkeypatch):
    from local_shell_mcp import jobs

    monkeypatch.setattr(jobs, "_load_store", lambda: {"jobs": [
        {"session_id": "job-a", "status": "running"},
        {"session_id": "job-b", "status": "succeeded"},
        {"session_id": "job-c", "status": "stopping"},
        {"status": "running"},
    ]})

    assert jobs.active_job_session_ids() == {"job-a", "job-c"}
