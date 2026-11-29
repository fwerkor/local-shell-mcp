"""Native Job runner must preserve CMD command tails just like one-shot Shell."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from local_shell_mcp import jobs

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows CMD")


@pytest.mark.parametrize(
    "case,shell_mode",
    [(case, "absolute") for case in (
        "standalone", "compound", "redirect", "literal", "nonzero", "unquoted",
        "argv", "filtered", "bounded",
    )] + [("compound", "bare"), ("compound", "spaced")],
)
def test_job_runner_matches_raw_cmd_tail(tmp_path, case, shell_mode, monkeypatch):
    cmd = Path(os.environ["SYSTEMROOT"]) / "System32" / "cmd.exe"
    shell = str(cmd)
    if shell_mode == "bare":
        shell = "cmd.exe"
    elif shell_mode == "spaced":
        configured = tmp_path / "custom shell" / "cmd.exe"
        configured.parent.mkdir()
        shutil.copy2(cmd, configured)
        cmd = configured
        shell = str(configured)
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    executable = cwd / "tools with spaces 工具 & (test)" / "findstr.exe"
    executable.parent.mkdir()
    system = Path(os.environ["SYSTEMROOT"]) / "System32"
    shutil.copy2(system / "findstr.exe", executable)
    (cwd / "input file.txt").write_text("lsm-marker\n", encoding="ascii")
    quoted = f'"{executable}" "lsm-marker" "input file.txt"'
    unquoted = cwd / "unquoted probe.exe"
    shutil.copy2(system / "whoami.exe", unquoted)
    probe = cwd / "argument probe.py"
    probe.write_text(
        "import json,sys\nfrom pathlib import Path\n"
        "Path('executed').touch()\n"
        "print(json.dumps(sys.argv[1:]),flush=True)\n"
        "print('probe-stderr',file=sys.stderr,flush=True)\n",
        encoding="ascii",
    )
    command = {
        "standalone": quoted,
        "compound": f"echo before & {quoted} & echo after",
        "redirect": f'{quoted} > "output file.txt" & type "output file.txt"',
        "literal": 'echo "literal quotes"',
        "nonzero": 'echo "before" & exit /b 7',
        "unquoted": str(unquoted),
        "argv": f'"{sys.executable}" "{probe}" "hello world" "a&b" "" "中 文"',
        "filtered": "if defined LOCAL_SHELL_MCP_TEST_HIDDEN (echo leaked) else (echo filtered)",
        "bounded": "for /L %i in (1,1,100) do @echo 0123456789",
    }[case]
    max_log = 128 if case == "bounded" else 10000
    monkeypatch.setenv("LOCAL_SHELL_MCP_TEST_HIDDEN", "test-only")
    env = jobs.filtered_subprocess_env(["CLOUDFLARE_TUNNEL_TOKEN"], ["LOCAL_SHELL_MCP_", "DOCKER_"])
    reference = subprocess.run(
        f'"{cmd}" /S /C "{command}"', executable=str(cmd),
        cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if case == "argv":
        assert (cwd / "executed").is_file()
        (cwd / "executed").unlink()
    if case == "redirect":
        (cwd / "output file.txt").unlink()
    command_file, log, status = [tmp_path / name for name in ("command.txt", "job.log", "status.json")]
    command_file.write_text(command, encoding="utf-8")
    runner = subprocess.run(
        [sys.executable, "-c", "from local_shell_mcp.jobs import run_job_runner_cli; run_job_runner_cli()",
         "--command-file", str(command_file), "--log-file", str(log),
         "--status-file", str(status), "--cwd", str(cwd),
         "--shell", shell, "--max-log-bytes", str(max_log)],
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(Path(jobs.__file__).resolve().parents[1])},
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    receipt = json.loads(status.read_text(encoding="utf-8"))
    assert runner.returncode == receipt["exit_code"] == reference.returncode
    assert receipt["error"] is None
    assert log.read_bytes() == reference.stdout[-max_log:]
    assert receipt["output_bytes"] == len(reference.stdout)
    assert receipt["log_truncated"] == (len(reference.stdout) > max_log)
    if case in {"standalone", "compound", "redirect"}:
        assert b"lsm-marker" in log.read_bytes().splitlines()
        assert receipt["exit_code"] == 0
    if case == "compound":
        assert b"after" in log.read_bytes().splitlines()
    if case == "argv":
        assert (cwd / "executed").is_file()
        lines = log.read_bytes().splitlines()
        data = next(json.loads(line) for line in lines if line.startswith(b"["))
        assert data == ["hello world", "a&b", "", "中 文"]
        assert b"probe-stderr" in lines
    if case == "nonzero":
        assert receipt["exit_code"] == 7
    if case == "bounded":
        assert len(reference.stdout) > max_log
        assert receipt["log_truncated"]
    if case == "unquoted":
        assert reference.returncode != 0
    if case == "filtered":
        assert log.read_bytes().strip() == b"filtered"
