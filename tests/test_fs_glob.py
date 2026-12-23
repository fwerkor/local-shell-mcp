from __future__ import annotations

import fnmatch
import os
from pathlib import Path

import pytest

from local_shell_mcp.errors import PathNotFoundError
from local_shell_mcp.fs_ops import glob_paths
from local_shell_mcp.settings import get_settings


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()
    return tmp_path


def _reference_glob(base: Path, pattern: str, limit: int) -> list[str]:
    """Depth-first pre-order reference used by the ordering assertions."""

    results: list[str] = []

    def walk(directory: Path) -> None:
        if len(results) >= limit:
            return
        subdirectories: list[Path] = []
        with os.scandir(directory) as entries:
            for entry in entries:
                rel = os.path.relpath(entry.path, base)
                if entry.is_dir(follow_symlinks=False):
                    subdirectories.append(Path(entry.path))
                if fnmatch.fnmatch(entry.name, pattern) or fnmatch.fnmatch(rel, pattern):
                    results.append(rel)
                    if len(results) >= limit:
                        return
        for subdirectory in subdirectories:
            walk(subdirectory)
            if len(results) >= limit:
                return

    walk(base)
    return results


def _join(*parts: str) -> str:
    """Build an expected path with the separator of the running platform."""

    return os.path.join(*parts)


def test_glob_matches_names_and_relative_paths(workspace):
    (workspace / "pkg" / "sub").mkdir(parents=True)
    (workspace / "pkg" / "sub" / "deep.py").write_text("x", encoding="utf-8")
    (workspace / "pkg" / "top.py").write_text("x", encoding="utf-8")
    (workspace / "root.txt").write_text("x", encoding="utf-8")

    deep = _join("pkg", "sub", "deep.py")
    top = _join("pkg", "top.py")
    assert sorted(glob_paths("*.py", ".", 500)) == sorted([deep, top])
    # fnmatch lets "*" span "/", so a directory component in the pattern still matches
    # deeper entries. This is the behaviour the rglob implementation had.
    assert sorted(glob_paths("pkg/*.py", ".", 500)) == sorted([deep, top])
    assert glob_paths("pkg/sub/*.py", ".", 500) == [deep]
    assert glob_paths("*.md", ".", 500) == []


def test_glob_reports_paths_relative_to_workspace_root(workspace):
    (workspace / "project" / "src").mkdir(parents=True)
    (workspace / "project" / "src" / "main.py").write_text("x", encoding="utf-8")
    (workspace / "project" / "notes.txt").write_text("x", encoding="utf-8")

    assert glob_paths("*.py", "project", 500) == [_join("project", "src", "main.py")]
    assert glob_paths("*.txt", "project", 500) == [_join("project", "notes.txt")]


def test_glob_truncates_at_max_results(workspace, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_GLOB_RESULTS", "2")
    get_settings.cache_clear()
    for index in range(6):
        (workspace / f"file-{index}.py").write_text("x", encoding="utf-8")

    assert len(glob_paths("*.py", ".", 500)) == 2
    assert len(glob_paths("*.py", ".", 1)) == 1


def test_glob_uses_depth_first_pre_order(workspace):
    """Truncation is only reproducible if the traversal order is fixed."""

    (workspace / "a" / "b").mkdir(parents=True)
    (workspace / "a" / "c").mkdir(parents=True)
    (workspace / "a" / "b" / "one.txt").write_text("x", encoding="utf-8")
    (workspace / "a" / "c" / "two.txt").write_text("x", encoding="utf-8")
    (workspace / "a" / "three.txt").write_text("x", encoding="utf-8")
    (workspace / "four.txt").write_text("x", encoding="utf-8")

    for pattern in ("*.txt", "*", "a/*"):
        for limit in (1, 2, 3, 500):
            assert glob_paths(pattern, ".", limit) == _reference_glob(workspace, pattern, limit), (
                f"pattern={pattern!r} limit={limit}"
            )


def test_glob_does_not_follow_directory_symlinks(workspace):
    outside = workspace.parent / f"{workspace.name}-outside"
    outside.mkdir()
    (outside / "secret-name.txt").write_text("secret", encoding="utf-8")
    (workspace / "real").mkdir()
    (workspace / "real" / "inside.txt").write_text("x", encoding="utf-8")
    link = workspace / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available in this environment")

    assert glob_paths("*.txt", ".", 500) == [_join("real", "inside.txt")]
    assert "escape" in glob_paths("*", ".", 500)


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX permission bits are required")
def test_glob_skips_unreadable_directories(workspace):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    (workspace / "ok").mkdir()
    (workspace / "ok" / "visible.py").write_text("x", encoding="utf-8")
    denied = workspace / "denied"
    denied.mkdir()
    (denied / "hidden.py").write_text("x", encoding="utf-8")
    os.chmod(denied, 0o000)
    try:
        paths = glob_paths("*.py", ".", 500)
    finally:
        os.chmod(denied, 0o755)

    assert paths == [_join("ok", "visible.py")]


def test_glob_requires_an_existing_base(workspace):
    (workspace / "file.py").write_text("x", encoding="utf-8")

    assert glob_paths("*.py", "file.py", 500) == []
    with pytest.raises(PathNotFoundError):
        glob_paths("*.py", "missing", 500)


def test_glob_does_not_use_path_rglob(workspace, monkeypatch):
    """Regression guard: Path.rglob rebuilt a relative path for every entry."""

    (workspace / "pkg").mkdir()
    (workspace / "pkg" / "main.py").write_text("x", encoding="utf-8")

    def forbidden(*args, **kwargs):
        raise AssertionError("glob_paths must not fall back to Path.rglob")

    monkeypatch.setattr(Path, "rglob", forbidden)

    assert glob_paths("*.py", ".", 500) == [_join("pkg", "main.py")]


def test_glob_cost_does_not_scale_with_relative_to_calls(workspace, monkeypatch):
    """The old implementation called Path.relative_to once per entry in the tree."""

    for index in range(30):
        directory = workspace / f"pkg-{index:02d}"
        directory.mkdir()
        for inner in range(30):
            (directory / f"file-{inner:02d}.txt").write_text("x", encoding="utf-8")
    (workspace / "pkg-00" / "needle.py").write_text("x", encoding="utf-8")

    calls: list[object] = []
    real_relative_to = Path.relative_to

    def counting_relative_to(self, *args, **kwargs):
        calls.append(self)
        return real_relative_to(self, *args, **kwargs)

    monkeypatch.setattr(Path, "relative_to", counting_relative_to)

    assert glob_paths("needle.py", ".", 500) == [_join("pkg-00", "needle.py")]
    # Only the single match is converted for display; 900 entries were traversed.
    assert len(calls) <= 5
