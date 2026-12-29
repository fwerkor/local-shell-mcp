
import base64
import hashlib
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from mcp.types import CallToolResult

from local_shell_mcp.fs_ops import (
    BINARY_CHECK_BYTES,
    FileConflictError,
    delete_path,
    edit_text,
    list_dir,
    list_dir_page,
    perform_file_action,
    read_text,
    resolve_path,
    write_content,
    write_text,
)
from local_shell_mcp.settings import get_settings
from local_shell_mcp.shell_ops import check_command_policy
from local_shell_mcp.tools import build_mcp

pytestmark = pytest.mark.usefixtures("legacy_file_state_backend")

def test_write_read_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    write_text("a.txt", "hello world")
    assert read_text("a.txt")["content"] == "hello world"
    edit_text("a.txt", [{"old": "world", "new": "mcp"}])
    assert read_text("a.txt")["content"] == "hello mcp"

@pytest.mark.parametrize(
    ("edit", "message"),
    [
        ({"old": "hello", "new": "hi", "replace_all": "false"}, "replace_all must be a boolean"),
        ({"old": 1, "new": "hi"}, "old must be a string"),
        ({"old": "hello", "new": 1}, "new must be a string"),
        ({"old": "hello"}, "missing field(s): new"),
        ({"old": "hello", "new": "hi", "unexpected": True}, "unsupported field(s): unexpected"),
        ({"old": "", "new": "hi"}, "old must not be empty"),
    ],
)
def test_edit_text_rejects_invalid_edit_objects(tmp_path, monkeypatch, edit, message):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    path = tmp_path / "a.txt"
    path.write_text("hello hello", encoding="utf-8")

    with pytest.raises(ValueError, match=re.escape(message)):
        edit_text("a.txt", [edit])

    assert path.read_text(encoding="utf-8") == "hello hello"

def test_read_text_refuses_binary_without_decoding(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    payload = b"\x89PNG\r\n\x1a\n\x00binary"
    (tmp_path / "image.png").write_bytes(payload)

    result = read_text("image.png")

    assert result == {
        "path": "image.png",
        "bytes": len(payload),
        "binary": True,
        "content": None,
        "message": "Refusing to read binary file as text",
    }

def test_read_text_binary_preview_is_explicit_and_limited(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02\x03\x04")

    result = read_text("blob.bin", binary_preview="hex", binary_preview_bytes=2)

    assert result["content"] is None
    assert result["preview"] == "0001"
    assert result["preview_encoding"] == "hex"
    assert result["preview_bytes"] == 2

def test_binary_preview_does_not_read_entire_file(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02\x03\x04")

    def fail_read_bytes(self):  # noqa: ANN001, ARG001
        raise AssertionError("read_bytes should not be used for bounded previews")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)

    result = read_text("blob.bin", binary_preview="hex", binary_preview_bytes=2)

    assert result["preview"] == "0001"

def test_read_text_reports_original_size_and_truncation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_FILE_READ_BYTES", "5")
    get_settings.cache_clear()
    (tmp_path / "long.txt").write_text("hello world", encoding="utf-8")

    result = read_text("long.txt")

    assert result["bytes"] == 11
    assert result["bytes_read"] == 5
    assert result["truncated_bytes"] == 6
    assert result["truncated"] is True
    assert result["content"] == "hello"

def test_write_content_decodes_base64_without_changing_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    payload = b"\x89PNG\r\n\x1a\n\x00\xffbinary"
    encoded = base64.b64encode(payload).decode("ascii")

    result = write_content("image.png", encoded, encoding="base64")

    assert (tmp_path / "image.png").read_bytes() == payload
    assert result["bytes"] == len(payload)
    assert result["sha256"] == hashlib.sha256(payload).hexdigest()

def test_write_content_rejects_invalid_base64(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="content is not valid base64"):
        write_content("blob.bin", "not base64!", encoding="base64")

    assert not (tmp_path / "blob.bin").exists()

def test_write_content_applies_limit_to_decoded_bytes(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_FILE_WRITE_BYTES", "3")
    get_settings.cache_clear()
    encoded = base64.b64encode(b"1234").decode("ascii")

    with pytest.raises(ValueError, match="Refusing to write 4 bytes; max is 3"):
        write_content("blob.bin", encoded, encoding="base64")

def test_write_content_rejects_unknown_encoding(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="encoding must be 'utf-8' or 'base64'"):
        write_content("blob.bin", "data", encoding="hex")

def test_write_text_does_not_read_existing_file_before_overwrite(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "existing.txt").write_text("old", encoding="utf-8")

    def fail_read_text(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ARG001
        raise AssertionError("write_text should not read old file contents")

    monkeypatch.setattr(Path, "read_text", fail_read_text)

    result = write_text("existing.txt", "new")

    assert result["created"] is False
    assert (tmp_path / "existing.txt").read_bytes().decode("utf-8") == "new"


@pytest.mark.skipif(os.name == "nt", reason="symlink creation requires privileges on Windows")
def test_file_mutations_operate_on_symlink_instead_of_target(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    target = tmp_path / "target"
    target.mkdir()
    (target / "important.txt").write_text("keep", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)

    entries = {entry["path"]: entry for entry in list_dir(".")}
    assert entries["link"]["type"] == "link"
    assert entries["link"]["target"] == str(target)
    assert entries["target"]["type"] == "dir"

    copied = perform_file_action("copy", "link", "link-copy")
    assert copied["destination"] == "link-copy"
    assert (tmp_path / "link-copy").is_symlink()
    assert os.readlink(tmp_path / "link-copy") == str(target)

    result = delete_path("link", recursive=True)
    assert result == {"path": "link", "deleted": "link"}
    assert not link.exists()
    assert not link.is_symlink()
    assert (target / "important.txt").read_text(encoding="utf-8") == "keep"

def test_expected_revision_write_is_serialized(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    path = tmp_path / "shared.txt"
    path.write_text("opened", encoding="utf-8")
    expected_sha256 = read_text("shared.txt")["sha256"]
    barrier = threading.Barrier(2)

    def writer(content: str):
        barrier.wait(timeout=5)
        return write_text(
            "shared.txt",
            content,
            overwrite=True,
            expected_sha256=expected_sha256,
        )

    outcomes = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer, "first"), pool.submit(writer, "second")]
        for future in futures:
            try:
                outcomes.append(("success", future.result()))
            except FileConflictError as exc:
                outcomes.append(("conflict", str(exc)))

    assert [kind for kind, _ in outcomes].count("success") == 1
    assert [kind for kind, _ in outcomes].count("conflict") == 1
    assert path.read_text(encoding="utf-8") in {"first", "second"}

def test_edit_refuses_files_above_write_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_FILE_WRITE_BYTES", "5")
    get_settings.cache_clear()
    (tmp_path / "large.txt").write_text("hello world", encoding="utf-8")

    with pytest.raises(ValueError, match="Refusing to edit"):
        edit_text("large.txt", [{"old": "world", "new": "mcp"}])

def test_edits_refuse_binary_files(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    original = b"abc\x00world"
    (tmp_path / "blob.bin").write_bytes(original)

    with pytest.raises(ValueError, match="Refusing to read binary file as text"):
        edit_text("blob.bin", [{"old": "world", "new": "mcp"}])
    with pytest.raises(ValueError, match="Refusing to read binary file as text"):
        edit_text("blob.bin", [{"old": "world", "new": "mcp"}])

    assert (tmp_path / "blob.bin").read_bytes() == original

@pytest.mark.asyncio
async def test_read_file_rejects_too_many_files(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_READ_MANY_FILES", "1")
    get_settings.cache_clear()
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")

    response = await build_mcp().call_tool("file_read", {"path": ["a.txt", "b.txt"]})

    assert isinstance(response, CallToolResult)
    assert response.isError is True
    assert response.structuredContent["ok"] is False
    assert response.structuredContent["data"] == {
        "status": "error",
        "error_type": "ValueError",
        "message": "Refusing to read 2 files; max is 1",
    }

def test_reject_path_escape(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER", "false")
    get_settings.cache_clear()
    with pytest.raises(ValueError):
        resolve_path("/etc/passwd")

def test_full_container_mode_disables_builtin_restrictions(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_ALLOW_FULL_CONTAINER", "true")
    get_settings.cache_clear()

    settings = get_settings()
    assert settings.command_denylist == []
    assert settings.path_denylist == []
    resolved = resolve_path("/etc/passwd")
    assert resolved.is_absolute()
    assert resolved.parts[-2:] == ("etc", "passwd")
    check_command_policy("mount /dev/null /mnt || true")

def test_read_text_handles_truncated_utf8_sequence(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_FILE_READ_BYTES", "4")
    get_settings.cache_clear()
    (tmp_path / "utf8.txt").write_text("你好", encoding="utf-8")

    result = read_text("utf8.txt")

    assert result["truncated"] is True
    assert result["bytes_read"] == 4
    assert result["content"] == "你�"

def test_read_text_allows_utf8_character_split_at_binary_sample_boundary(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    content = "a" * (BINARY_CHECK_BYTES - 1) + "模型"
    (tmp_path / "utf8-boundary.txt").write_text(content, encoding="utf-8")

    result = read_text("utf8-boundary.txt")

    assert result["binary"] is False
    assert result["content"] == content

def test_read_text_rejects_invalid_utf8_after_binary_sample_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    payload = b"a" * (BINARY_CHECK_BYTES - 1) + b"\xe6x"
    (tmp_path / "invalid-boundary.bin").write_bytes(payload)

    result = read_text("invalid-boundary.bin")

    assert result["binary"] is True

def test_path_lock_state_and_lock_files_are_bounded(tmp_path, monkeypatch):
    from local_shell_mcp.fs_ops import _PATH_LOCKS, _path_lock

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()

    for index in range(600):
        with _path_lock(tmp_path / f"file-{index}.txt"):
            pass

    assert _PATH_LOCKS == {}
    lock_files = list((tmp_path / ".state" / "locks").glob("*.lock"))
    assert len(lock_files) <= 256
    assert all(path.name.startswith("shard-") for path in lock_files)

def test_multi_path_lock_deduplicates_colliding_file_shards(tmp_path, monkeypatch):
    from local_shell_mcp.fs_ops import _path_locks

    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".state"))
    get_settings.cache_clear()

    seen: dict[str, Path] = {}
    collision: tuple[Path, Path] | None = None
    for index in range(2_000):
        path = tmp_path / f"collision-{index}"
        shard = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:2]
        previous = seen.get(shard)
        if previous is not None:
            collision = (previous, path)
            break
        seen[shard] = path
    assert collision is not None

    completed = threading.Event()
    errors: list[BaseException] = []

    def acquire():
        try:
            with _path_locks(list(collision)):
                pass
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            completed.set()

    thread = threading.Thread(target=acquire, daemon=True)
    thread.start()
    thread.join(timeout=2)

    assert completed.is_set(), "colliding lock shards deadlocked"
    assert errors == []

def test_file_actions_exist_ok_requires_matching_object_type(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    (tmp_path / "file").write_text("data", encoding="utf-8")
    (tmp_path / "directory").mkdir()

    with pytest.raises(FileExistsError, match="not a directory"):
        perform_file_action("mkdir", "file", exist_ok=True)
    with pytest.raises(FileExistsError, match="not a regular file"):
        perform_file_action("touch", "directory", exist_ok=True)

    assert perform_file_action("mkdir", "directory", exist_ok=True)["action"] == "mkdir"
    assert perform_file_action("touch", "file", exist_ok=True)["action"] == "touch"


def test_list_dir_page_sorts_directories_before_files(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    folder = tmp_path / "listed"
    folder.mkdir()
    (folder / "zeta.txt").write_text("z", encoding="utf-8")
    (folder / "Alpha").mkdir()
    (folder / "beta.txt").write_text("b", encoding="utf-8")

    entries, truncated = list_dir_page("listed")

    assert truncated is False
    assert [Path(entry["path"]).name for entry in entries] == [
        "Alpha",
        "beta.txt",
        "zeta.txt",
    ]


def test_list_dir_page_truncated_prefix_keeps_sorted_names(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    folder = tmp_path / "listed"
    folder.mkdir()
    for name in ("zeta.txt", "mu.txt", "alpha.txt"):
        (folder / name).write_text(name, encoding="utf-8")
    (folder / "folder").mkdir()

    entries, truncated = list_dir_page("listed", False, 2)

    assert truncated is True
    assert [Path(entry["path"]).name for entry in entries] == ["folder", "alpha.txt"]


@pytest.mark.parametrize("ending", [b"\r\n", b"\r", b"\n"])
def test_edit_text_preserves_surrounding_line_endings(tmp_path, monkeypatch, ending):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    path = tmp_path / "notes.txt"
    path.write_bytes(ending.join([b"first", b"old", b"value", b"last"]))

    edit_text("notes.txt", [{"old": "old\nvalue", "new": "updated"}])

    assert path.read_bytes() == ending.join([b"first", b"updated", b"last"])


def test_edit_text_preserves_mixed_newlines_across_edits(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    path = tmp_path / "notes.txt"
    path.write_bytes(b"start\r\nold\nend\rold\r\n")

    edit_text("notes.txt", [
        {"old": "old", "new": "middle", "replace_all": True},
        {"old": "middle\nend", "new": "final"},
    ])

    assert path.read_bytes() == b"start\r\nfinal\rmiddle\r\n"


def test_edit_text_checks_ambiguity_across_newline_styles(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    get_settings.cache_clear()
    path = tmp_path / "notes.txt"
    original = b"a\r\nb\r\na\nb"
    path.write_bytes(original)
    edit = {"old": "a\nb", "new": r"\1"}

    with pytest.raises(ValueError, match="occurs 2 times"):
        edit_text("notes.txt", [edit])
    assert path.read_bytes() == original

    result = edit_text("notes.txt", [{**edit, "replace_all": True}])
    assert result["replacements"] == 2
    assert path.read_bytes() == b"\\1\r\n\\1"
