import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.types import CallToolResult

import local_shell_mcp.search_ops as search_ops_module
from local_shell_mcp.errors import PathNotFoundError
from local_shell_mcp.search_ops import grep, tree
from local_shell_mcp.settings import get_settings
from local_shell_mcp.tools import _handled_error


@pytest.mark.asyncio
async def test_tree_reports_existing_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "project" / "src").mkdir(parents=True)
    (tmp_path / "project" / "README.md").write_text("hello", encoding="utf-8")

    result = await tree("project")

    assert result["exists"] is True
    assert result["is_directory"] is True
    assert "src/" in result["entries"]
    assert "README.md" in result["entries"]


@pytest.mark.asyncio
async def test_tree_clamps_entries_without_sorting_entire_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_TREE_ENTRIES", "3")
    get_settings.cache_clear()
    for idx in range(10):
        (tmp_path / f"file-{idx}.txt").write_text("x", encoding="utf-8")

    result = await tree(".", max_entries=100)

    assert result["count"] == 3
    assert len(result["entries"]) == 3
    assert result["truncated"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("child", "depth", "limit", "truncated"),
    [(".git", 2, 1, False), ("main.py", 1, 1, False), ("main.py", 2, 1, True), ("main.py", 2, 2, False)],
)
async def test_tree_truncation_requires_another_visible_entry(tmp_path, monkeypatch, child, depth, limit, truncated):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    src = tmp_path / "project" / "src"
    src.mkdir(parents=True)
    (src / child).touch()

    result = await tree("project", depth=depth, max_entries=limit)

    assert result["entries"] == ["src/", "  main.py"][:limit]
    assert result["truncated"] is truncated


@pytest.mark.asyncio
async def test_tree_returns_context_for_missing_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "actual").mkdir()

    result = await tree("missing/project")

    assert result["exists"] is False
    assert result["is_directory"] is False
    assert result["nearest_existing_parent"] == str(tmp_path)
    assert "actual/" in result["nearest_parent_entries"]
    assert "Path does not exist" in result["message"]


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX permission bits are required")
@pytest.mark.asyncio
async def test_tree_missing_path_with_unreadable_parent(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o111)  # Allow lookup but deny directory listing.
    try:
        result = await tree("locked/missing")
    finally:
        locked.chmod(0o755)

    assert result["exists"] is False
    assert result["nearest_existing_parent"] == str(locked)
    assert result["nearest_parent_entries"] == []
    assert result["nearest_parent_entries_truncated"] is False


def test_missing_path_context_keeps_entries_when_child_stat_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    child = tmp_path / "child"
    child.mkdir()
    (tmp_path / "other").mkdir()
    is_dir = Path.is_dir

    def denied_is_dir(path):
        if path == child:
            raise PermissionError(path)
        return is_dir(path)

    monkeypatch.setattr(Path, "is_dir", denied_is_dir)

    result = _handled_error(PathNotFoundError(tmp_path / "missing"))

    data = result.structuredContent["data"]
    assert data["status"] == "not_found"
    assert "child" in data["nearest_parent_entries"]
    assert "other/" in data["nearest_parent_entries"]


def test_tool_error_returns_failed_not_found_result(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "actual").mkdir()

    result = _handled_error(PathNotFoundError(tmp_path / "missing" / "project"))

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert result.structuredContent["ok"] is False
    data = result.structuredContent["data"]
    assert data["status"] == "not_found"
    assert data["error_type"] == "FileNotFoundError"
    assert data["exists"] is False
    assert data["nearest_existing_parent"] == str(tmp_path)
    assert "actual/" in data["nearest_parent_entries"]


def test_tool_error_returns_failed_error_result():
    result = _handled_error(ValueError("bad input"))

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert result.structuredContent["ok"] is False
    assert result.structuredContent["data"] == {
        "status": "error",
        "error_type": "ValueError",
        "message": "bad input",
    }


def test_os_file_not_found_message_is_not_treated_as_workspace_path(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    result = _handled_error(FileNotFoundError(2, "The system cannot find the file specified"))

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    data = result.structuredContent["data"]
    assert data["status"] == "error"
    assert data["error_type"] == "FileNotFoundError"
    assert "path" not in data
    assert str(tmp_path) not in result.structuredContent["message"]


def test_syscall_file_not_found_inside_workspace_keeps_path_context(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    missing = tmp_path / "removed-during-read.txt"

    result = _handled_error(FileNotFoundError(2, "No such file or directory", str(missing)))

    assert isinstance(result, CallToolResult)
    assert result.isError is True
    data = result.structuredContent["data"]
    assert data["status"] == "not_found"
    assert data["path"] == str(missing)


@pytest.mark.asyncio
async def test_grep_cleans_up_cancelled_stderr_reader(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    events = []

    class FakeStdout:
        async def readline(self):
            return b""

    class FakeStderr:
        async def read(self, limit):  # noqa: ARG002
            await asyncio.Event().wait()

    class FakeTransport:
        def close(self):
            events.append("transport-close")

    class FakeProcess:
        stdin = None
        stdout = FakeStdout()
        stderr = FakeStderr()
        returncode = 1
        _transport = FakeTransport()

        async def wait(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

    async def fake_create_subprocess_exec(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return FakeProcess()

    monkeypatch.setattr(search_ops_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    result = await grep("needle", cwd=".", regex=False)

    assert result["ok"] is True
    assert result["timed_out"] is False
    assert events == ["transport-close"]


@pytest.mark.asyncio
async def test_grep_drains_stderr_beyond_the_output_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    # Like rg on a tree with many unreadable files: errors first, then a match.
    script = """
import json, sys
for _ in range(400):
    sys.stderr.write("e" * 1000)
    sys.stderr.flush()
match = {"path": {"text": "hit.txt"}, "line_number": 1, "lines": {"text": "needle"}, "submatches": [{"start": 0}]}
print(json.dumps({"type": "match", "data": match}))
"""
    real_create_subprocess_exec = asyncio.create_subprocess_exec

    async def fake_create_subprocess_exec(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return await real_create_subprocess_exec(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(search_ops_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    result = await asyncio.wait_for(grep("needle", cwd=".", regex=False), timeout=20)

    assert result["ok"] is True
    assert result["timed_out"] is False
    assert [item["path"] for item in result["matches"]] == ["hit.txt"]
    assert result["stderr"] == "e" * search_ops_module.GREP_STDERR_LIMIT_BYTES
    assert result["truncated"] is True


def test_grep_searches_workspace_with_open_stdin_pipe(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    if not shutil.which(get_settings().rg_bin):
        pytest.skip("missing rg")
    (tmp_path / "example.txt").write_text("needle here\n", encoding="utf-8")
    driver = """
import asyncio, json
from local_shell_mcp.search_ops import grep
print(json.dumps(asyncio.run(grep("needle"))))
"""
    # Keep the write end open for the entire search, like a connected stdio client.
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as stdin, os.fdopen(writer, "wb"):
        child = subprocess.run(
            [sys.executable, "-c", driver], stdin=stdin, capture_output=True, timeout=15, check=True
        )

    result = json.loads(child.stdout)
    assert result["ok"] is True
    assert result["matches"][0]["path"].endswith("example.txt")


@pytest.mark.asyncio
async def test_grep_accepts_query_starting_with_dash(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    if not shutil.which(get_settings().rg_bin):
        pytest.skip("missing rg")
    term = chr(45) + "needle"
    (tmp_path / "dash.txt").write_text(term + "\\n", encoding="utf-8")

    result = await grep(term, cwd=".", regex=False)

    assert result["ok"] is True
    assert result["count"] == 1
    assert result["matches"][0]["path"].endswith("dash.txt")


@pytest.mark.asyncio
async def test_grep_returns_first_matches_when_output_is_large(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_GREP_RESULTS", "3")
    get_settings.cache_clear()
    if not shutil.which(get_settings().rg_bin):
        pytest.skip("missing rg")
    lines = "".join(f"needle {idx}\n" for idx in range(20))
    (tmp_path / "many.txt").write_text(lines, encoding="utf-8")

    result = await grep("needle", cwd=".", regex=False, max_results=3)

    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["timed_out"] is False
    assert [item["line"] for item in result["matches"]] == [1, 2, 3]


@pytest.mark.asyncio
async def test_grep_keeps_matches_when_a_matching_line_is_long(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    if not shutil.which(get_settings().rg_bin):
        pytest.skip("missing rg")
    # Minified bundles put everything on one line, past asyncio's 64 KiB default.
    bundle = "x" * 100_000 + "needle"
    (tmp_path / "bundle.min.js").write_text(bundle + "\n", encoding="utf-8", newline="\n")
    (tmp_path / "small.txt").write_text("needle\n", encoding="utf-8", newline="\n")

    result = await grep("needle", cwd=".", regex=False)

    assert result["ok"] is True
    assert result["truncated"] is True
    matches = {item["path"]: item for item in result["matches"]}
    assert set(matches) == {"bundle.min.js", "small.txt"}
    assert matches["small.txt"]["text"] == "needle"
    assert matches["bundle.min.js"]["line"] == 1
    assert matches["bundle.min.js"]["column"] == 100_001
    assert matches["bundle.min.js"]["text"] == bundle[: search_ops_module.GREP_TEXT_LIMIT_CHARS]


@pytest.mark.asyncio
async def test_grep_skips_only_the_match_beyond_the_event_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(search_ops_module, "GREP_EVENT_LIMIT_BYTES", 4_096)
    get_settings.cache_clear()
    if not shutil.which(get_settings().rg_bin):
        pytest.skip("missing rg")
    lines = ["needle first", "needle " + "x" * 600_000, "needle last"]
    (tmp_path / "data.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    result = await grep("needle", cwd=".", regex=False)

    assert result["ok"] is True
    assert result["truncated"] is True
    assert [(item["line"], item["text"]) for item in result["matches"]] == [
        (1, "needle first"),
        (3, "needle last"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [b"\x82\xac", b"[" * 100_000], ids=["mid-character", "brackets"])
async def test_grep_ignores_the_tail_of_a_discarded_event(tmp_path, monkeypatch, tail):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(search_ops_module, "GREP_EVENT_LIMIT_BYTES", 200_000)
    get_settings.cache_clear()
    match = {"path": {"text": "hit.txt"}, "line_number": 2, "lines": {"text": "needle"}, "submatches": [{"start": 0}]}
    # The first chunk overruns the limit before its newline arrives, so only the
    # start of that event is discarded and its tail is read as a line of its own.
    chunks = [
        b"x" * 300_000,
        tail + b'"}}}\n',
        json.dumps({"type": "match", "data": match}).encode() + b"\n",
    ]

    class FakeStdout:
        def __init__(self, limit):
            self.reader = asyncio.StreamReader(limit=limit)

        async def readline(self):
            if chunks:
                self.reader.feed_data(chunks.pop(0))
            else:
                self.reader.feed_eof()
            return await self.reader.readline()

    class FakeProcess:
        stdin = None
        stderr = None
        returncode = 0
        _transport = None

        def __init__(self, limit):
            self.stdout = FakeStdout(limit)

        async def wait(self):
            return self.returncode

    async def fake_create_subprocess_exec(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return FakeProcess(kwargs["limit"])

    monkeypatch.setattr(search_ops_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    result = await grep("needle", cwd=".", regex=False)

    assert result["ok"] is True
    assert result["truncated"] is True
    assert [item["path"] for item in result["matches"]] == ["hit.txt"]


@pytest.mark.asyncio
async def test_grep_ignores_process_exit_racing_early_termination(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    events = []

    class FakeStdout:
        async def readline(self):
            return b'{"type":"match","data":{"path":{"text":"hit.txt"},"line_number":1,"lines":{"text":"needle"},"submatches":[{"start":0}]}}\n'

    class FakeStderr:
        async def read(self, limit):  # noqa: ARG002
            return b""

    class FakeTransport:
        def close(self):
            events.append("transport-close")

    class FakeProcess:
        stdin = None
        stdout = FakeStdout()
        stderr = FakeStderr()
        returncode = None
        _transport = FakeTransport()

        async def wait(self):
            self.returncode = 0
            return 0

        def terminate(self):
            self.returncode = 0
            raise ProcessLookupError

    async def fake_create_subprocess_exec(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return FakeProcess()

    monkeypatch.setattr(search_ops_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    result = await grep("needle", cwd=".", regex=False, max_results=1)

    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["timed_out"] is False
    assert result["count"] == 1
    assert events == ["transport-close"]


@pytest.mark.asyncio
async def test_grep_reports_timeout_and_partial_results(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    class FakeStdout:
        async def readline(self):
            await asyncio.Event().wait()
            return b""

    class FakeStderr:
        async def read(self, limit):  # noqa: ARG002
            return b""

    class FakeTransport:
        def close(self):
            return None

    class FakeProcess:
        stdin = None
        stdout = FakeStdout()
        stderr = FakeStderr()
        returncode = None
        _transport = FakeTransport()

        async def wait(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

    async def fake_create_subprocess_exec(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        return FakeProcess()

    real_wait_for = asyncio.wait_for

    async def fake_wait_for(awaitable, timeout):
        if timeout == 60:
            if asyncio.iscoroutine(awaitable):
                awaitable.close()
            raise TimeoutError
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(search_ops_module.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(search_ops_module.asyncio, "wait_for", fake_wait_for)

    result = await grep("needle", cwd=".", regex=False)

    assert result["ok"] is False
    assert result["timed_out"] is True
    assert result["truncated"] is True
    assert result["matches"] == []


@pytest.mark.asyncio
async def test_tree_does_not_follow_directory_symlinks(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret-name.txt").write_text("secret", encoding="utf-8")
    link = tmp_path / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available in this environment")

    result = await tree(".", depth=3)

    assert "escape" in result["entries"]
    assert not any("secret-name.txt" in entry for entry in result["entries"])


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX permission bits are required")
@pytest.mark.parametrize(
    ("mode", "denied_children"),
    [
        pytest.param(0o000, [], id="not-listable"),
        pytest.param(0o444, ["  sub"], id="children-not-statable"),
    ],
)
@pytest.mark.asyncio
async def test_tree_skips_unreadable_directories(tmp_path, monkeypatch, mode, denied_children):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    project = tmp_path / "project"
    (project / "ok").mkdir(parents=True)
    (project / "ok" / "visible.txt").write_text("x", encoding="utf-8")
    denied = project / "denied"
    (denied / "sub").mkdir(parents=True)
    denied.chmod(mode)
    try:
        result = await tree("project")
    finally:
        denied.chmod(0o755)

    assert sorted(result["entries"]) == sorted(["ok/", "  visible.txt", "denied/", *denied_children])
    assert result["truncated"] is False


@pytest.mark.asyncio
async def test_grep_preserves_non_utf8_matching_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    if not shutil.which(get_settings().rg_bin):
        pytest.skip("missing rg")
    (tmp_path / "legacy.txt").write_bytes(b"other\n\xff needle\n")

    result = await grep("needle", regex=False)

    assert result["ok"] is True
    (match,) = result["matches"]
    assert match["text"] == "\ufffd needle"
    assert match["line"] == 2
    assert match["column"] == 3


def test_grep_decodes_byte_paths_without_losing_valid_utf8():
    assert search_ops_module._rg_text({"bytes": "Y2Fmw6n/"}) == "caf\u00e9\ufffd"
