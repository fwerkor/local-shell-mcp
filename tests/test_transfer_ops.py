from __future__ import annotations

import asyncio
import io
import tarfile
import threading
from pathlib import Path

import pytest

import local_shell_mcp.fs_ops as fs_module
import local_shell_mcp.tools as tools_module
import local_shell_mcp.transfer_ops as transfer_module
from local_shell_mcp.settings import get_settings
from local_shell_mcp.tools import build_mcp
from local_shell_mcp.transfer_ops import (
    transfer_abort_write,
    transfer_alloc_temp_path,
    transfer_begin_write,
    transfer_finish_write,
    transfer_pack_dir,
    transfer_read_chunk,
    transfer_stat,
    transfer_unpack_archive,
    transfer_write_chunk,
)


def _workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_STATE_DIR", str(tmp_path / ".local-shell-mcp"))
    get_settings.cache_clear()
    return tmp_path


def test_chunked_transfer_round_trip_and_checksum(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    data = bytes(range(256)) * 3000 + b"tail"
    (root / "source.bin").write_bytes(data)

    stat = transfer_stat("source.bin", sha256=True)
    begin = transfer_begin_write("nested/dest.bin", overwrite=True, expected_bytes=stat["size"])

    offset = 0
    chunks = 0
    while offset < stat["size"]:
        chunk = transfer_read_chunk("source.bin", offset=offset, chunk_size=10_000)
        transfer_write_chunk(
            "nested/dest.bin",
            begin["transfer_id"],
            offset,
            chunk["data_b64"],
            chunk["sha256"],
        )
        offset += chunk["bytes"]
        chunks += 1

    finish = transfer_finish_write(
        "nested/dest.bin",
        begin["transfer_id"],
        expected_bytes=stat["size"],
        expected_sha256=stat["sha256"],
    )

    assert chunks > 1
    assert finish["bytes"] == len(data)
    assert finish["sha256"] == stat["sha256"]
    assert (root / "nested" / "dest.bin").read_bytes() == data


def test_transfer_rejects_bad_chunk_checksum_and_abort_removes_temp(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    (root / "source.txt").write_text("hello", encoding="utf-8")
    begin = transfer_begin_write("dest.txt", overwrite=True, expected_bytes=5)
    chunk = transfer_read_chunk("source.txt", offset=0, chunk_size=128)

    with pytest.raises(ValueError, match="chunk sha256 mismatch"):
        transfer_write_chunk("dest.txt", begin["transfer_id"], 0, chunk["data_b64"], "0" * 64)

    abort = transfer_abort_write("dest.txt", begin["transfer_id"])
    assert abort["deleted"] is True
    assert not any(root.glob(".dest.txt.local-shell-mcp-transfer-*.tmp"))
    assert not (root / "dest.txt").exists()


def test_directory_pack_and_unpack_preserves_nested_files(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    (root / "src" / "sub").mkdir(parents=True)
    (root / "src" / "sub" / "file.txt").write_text("nested", encoding="utf-8")
    (root / "src" / "root.bin").write_bytes(b"\x00\x01")

    pack = transfer_pack_dir("src")
    unpack = transfer_unpack_archive(pack["archive_path"], "dst", overwrite=True)

    assert unpack["entries"] >= 2
    assert (root / "dst" / "sub" / "file.txt").read_text(encoding="utf-8") == "nested"
    assert (root / "dst" / "root.bin").read_bytes() == b"\x00\x01"
    assert not (root / pack["archive_path"]).exists()


def test_unpack_rejects_archive_path_traversal(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    archive = root / "bad.tar"
    payload = b"bad"
    info = tarfile.TarInfo("../escape.txt")
    info.size = len(payload)
    with tarfile.open(archive, "w") as tar:
        tar.addfile(info, io.BytesIO(payload))

    with pytest.raises(ValueError, match="unsafe archive member path"):
        transfer_unpack_archive("bad.tar", "dst", overwrite=True, cleanup_archive=False)

    assert not (root.parent / "escape.txt").exists()


def test_mcp_exposes_unified_transfer_tool(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    mcp = build_mcp()
    names = set(mcp._tool_manager._tools)  # noqa: SLF001
    assert "remote_transfer" in names
    assert {
        "remote_copy_file",
        "remote_copy_dir",
        "remote_pull_file",
        "remote_push_file",
        "remote_pull_dir",
        "remote_push_dir",
    }.isdisjoint(names)



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_type", "source_machine", "destination_machine", "operation_name"),
    [
        ("file", None, "dst", "_copy_local_file_to_remote"),
        ("dir", None, "dst", "_copy_local_dir_to_remote"),
        ("file", "src", None, "_copy_remote_file_to_local"),
        ("dir", "src", None, "_copy_remote_dir_to_local"),
        ("file", "src", "dst", "_copy_remote_file_to_remote"),
        ("dir", "src", "dst", "_copy_remote_dir_to_remote"),
    ],
)
async def test_unified_transfer_selects_endpoint_and_source_type(
    tmp_path,
    monkeypatch,
    source_type,
    source_machine,
    destination_machine,
    operation_name,
):
    root = _workspace(tmp_path, monkeypatch)
    source_path = "source"
    if source_machine is None:
        source = root / source_path
        if source_type == "dir":
            source.mkdir()
        else:
            source.write_text("content", encoding="utf-8")
    else:
        async def fake_remote_transfer_data(machine, tool, args):
            assert machine == source_machine
            assert tool == "transfer_stat"
            assert args == {"path": source_path, "sha256": False}
            return {"type": source_type}

        monkeypatch.setattr(tools_module, "_remote_transfer_data", fake_remote_transfer_data)

    calls = []

    async def fake_operation(*args):
        calls.append(args)
        return {"completed": True}

    monkeypatch.setattr(tools_module, operation_name, fake_operation)

    result = await tools_module._execute_transfer_path(
        source_path,
        "destination",
        source_machine,
        destination_machine,
        overwrite=True,
        chunk_size=4096,
    )

    assert result == {"type": source_type, "completed": True}
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_unified_transfer_rejects_controller_to_controller(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="At least one transfer endpoint"):
        await tools_module._execute_transfer_path("source", "destination")


def test_directory_pack_rejects_symlinks_before_archive_creation(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    (root / "src").mkdir()
    (root / "src" / "target.txt").write_text("target", encoding="utf-8")
    try:
        (root / "src" / "link.txt").symlink_to("target.txt")
    except OSError:
        pytest.skip("symlinks are not available in this test environment")

    with pytest.raises(ValueError, match="does not support symlinks"):
        transfer_pack_dir("src")


def test_directory_pack_detects_concurrent_source_mutation(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    source = root / "src" / "payload.bin"
    source.parent.mkdir()
    source.write_bytes(b"a" * (128 * 1024))
    original_read = transfer_module._LeaseRefreshingReader.read
    mutated = False

    def mutate_after_read(self, size=-1):
        nonlocal mutated
        data = original_read(self, size)
        if data and not mutated:
            mutated = True
            with source.open("ab") as handle:
                handle.write(b"changed")
        return data

    monkeypatch.setattr(transfer_module._LeaseRefreshingReader, "read", mutate_after_read)

    with pytest.raises(RuntimeError, match="source directory changed during packing"):
        transfer_pack_dir("src", compression="none")

    assert not list((root / ".local-shell-mcp" / "tmp").glob("transfer-pack-*"))


def test_directory_pack_cancellation_removes_active_archive(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    source = root / "src" / "payload.bin"
    source.parent.mkdir()
    source.write_bytes(b"a" * (128 * 1024))
    cancel_event = threading.Event()
    original_read = transfer_module._LeaseRefreshingReader.read

    def cancel_on_first_read(self, size=-1):
        cancel_event.set()
        return original_read(self, size)

    monkeypatch.setattr(transfer_module._LeaseRefreshingReader, "read", cancel_on_first_read)

    with pytest.raises(InterruptedError, match="cancelled"):
        transfer_pack_dir("src", compression="none", cancel_event=cancel_event)

    temp = root / ".local-shell-mcp" / "tmp"
    assert not list(temp.glob("transfer-pack-*"))
    assert not list(temp.glob("transfer-pack-*.local-shell-mcp-active"))


def test_directory_pack_refreshes_archive_lease_for_directory_entries(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    source = root / "src"
    (source / "a" / "b" / "c").mkdir(parents=True)
    original_refresh = transfer_module.refresh_temp_file_lease
    refreshes: list[tuple[Path, bool]] = []
    clock = 0.0

    def advancing_monotonic():
        nonlocal clock
        clock += transfer_module._TEMP_LEASE_REFRESH_INTERVAL_S + 1.0
        return clock

    def record_refresh(path, *, create=True):
        refreshes.append((path, create))
        original_refresh(path, create=create)

    monkeypatch.setattr(transfer_module.time, "monotonic", advancing_monotonic)
    monkeypatch.setattr(transfer_module, "refresh_temp_file_lease", record_refresh)
    monkeypatch.setattr(transfer_module, "_sha256_file", lambda *args, **kwargs: "digest")

    pack = transfer_pack_dir("src", compression="none")
    archive = transfer_module.resolve_path(pack["archive_path"], must_exist=True)
    activity_refreshes = [
        path for path, create in refreshes if path == archive and create is False
    ]

    assert len(activity_refreshes) >= 2


def test_directory_snapshot_polls_cancellation_while_enumerating(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    source = root / "src"
    source.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (source / name).write_text(name, encoding="utf-8")
    cancel_event = threading.Event()
    original_iterdir = transfer_module.Path.iterdir
    yielded = 0

    def cancelling_iterdir(path):
        nonlocal yielded
        for child in original_iterdir(path):
            if path == source:
                yielded += 1
                if yielded == 1:
                    cancel_event.set()
            yield child

    monkeypatch.setattr(transfer_module.Path, "iterdir", cancelling_iterdir)

    with pytest.raises(InterruptedError, match="cancelled"):
        transfer_module._snapshot_transferable_tree(source, cancel_event)

    assert yielded == 1


@pytest.mark.asyncio
async def test_async_pack_cancellation_waits_for_thread_cleanup(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    started = threading.Event()
    stopped = threading.Event()

    def blocking_pack(path, compression, cancel_event):
        started.set()
        assert cancel_event.wait(15)
        stopped.set()
        raise InterruptedError("transfer operation was cancelled")

    monkeypatch.setattr(transfer_module, "transfer_pack_dir", blocking_pack)
    task = asyncio.create_task(transfer_module.transfer_pack_dir_async("src", "none"))
    assert await asyncio.to_thread(started.wait, 15), "packing thread did not start"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped.is_set()


@pytest.mark.asyncio
async def test_async_pack_cancellation_cleans_late_success_result(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    archive = transfer_module.temp_dir() / "late-success.tar"
    started = threading.Event()
    release = threading.Event()

    def nearly_finished_pack(path, compression, cancel_event):
        archive.write_bytes(b"packed")
        transfer_module.refresh_temp_file_lease(archive)
        started.set()
        assert release.wait(15)
        return {
            "path": path,
            "archive_path": transfer_module.relative_display(archive),
            "bytes": archive.stat().st_size,
            "sha256": "unused",
            "compression": compression,
        }

    monkeypatch.setattr(transfer_module, "transfer_pack_dir", nearly_finished_pack)
    task = asyncio.create_task(transfer_module.transfer_pack_dir_async("src", "none"))
    assert await asyncio.to_thread(started.wait, 15), "packing thread did not start"

    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not archive.exists()
    assert not fs_module._temp_file_lease_marker(archive).exists()


def test_unpack_failure_preserves_existing_destination(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    destination = root / "dst"
    destination.mkdir()
    important = destination / "important.txt"
    important.write_text("keep", encoding="utf-8")
    archive = root / "bad-link.tar"
    info = tarfile.TarInfo("link")
    info.type = tarfile.SYMTYPE
    info.linkname = "target"
    with tarfile.open(archive, "w") as tar:
        tar.addfile(info)

    with pytest.raises(ValueError, match="unsupported archive member type"):
        transfer_unpack_archive("bad-link.tar", "dst", overwrite=True, cleanup_archive=False)

    assert important.read_text(encoding="utf-8") == "keep"
    assert not list(root.glob(".dst.unpack-*"))


def test_transfer_overwrite_false_rechecks_destination_at_finish(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    begin = transfer_begin_write("dest.txt", overwrite=False, expected_bytes=3)
    transfer_write_chunk("dest.txt", begin["transfer_id"], 0, "bmV3")
    destination = root / "dest.txt"
    destination.write_text("important", encoding="utf-8")

    with pytest.raises(FileExistsError):
        transfer_finish_write("dest.txt", begin["transfer_id"], expected_bytes=3)

    assert destination.read_text(encoding="utf-8") == "important"
    transfer_abort_write("dest.txt", begin["transfer_id"])


def test_transfer_finish_leases_temp_destination_before_publish(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_TMP_FILES", "1")
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_TMP_BYTES", "1")
    get_settings.cache_clear()
    destination = transfer_module.temp_dir() / "published.bin"
    destination_path = transfer_module.relative_display(destination)
    begin = transfer_begin_write(destination_path, expected_bytes=3)
    transfer_write_chunk(destination_path, begin["transfer_id"], 0, "bmV3")
    original_replace = transfer_module.os.replace
    pruned_after_publish = False

    def replace_then_prune(source, target):
        nonlocal pruned_after_publish
        result = original_replace(source, target)
        if transfer_module.Path(target) == destination:
            transfer_module.prune_temp_dir()
            pruned_after_publish = True
        return result

    monkeypatch.setattr(transfer_module.os, "replace", replace_then_prune)

    result = transfer_finish_write(destination_path, begin["transfer_id"], expected_bytes=3)

    assert pruned_after_publish is True
    assert result["completed"] is True
    assert destination.read_bytes() == b"new"
    assert fs_module._temp_file_lease_marker(destination).exists()


def test_transfer_finish_removes_new_destination_lease_if_publish_fails(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    destination = transfer_module.temp_dir() / "failed.bin"
    destination_path = transfer_module.relative_display(destination)
    begin = transfer_begin_write(destination_path, expected_bytes=3)
    transfer_write_chunk(destination_path, begin["transfer_id"], 0, "bmV3")
    original_replace = transfer_module.os.replace

    def fail_final_replace(source, target):
        if transfer_module.Path(target) == destination:
            raise OSError("publish failed")
        return original_replace(source, target)

    monkeypatch.setattr(transfer_module.os, "replace", fail_final_replace)

    with pytest.raises(OSError, match="publish failed"):
        transfer_finish_write(destination_path, begin["transfer_id"], expected_bytes=3)

    assert not fs_module._temp_file_lease_marker(destination).exists()
    transfer_abort_write(destination_path, begin["transfer_id"])


def test_transfer_chunk_cannot_exceed_declared_size(tmp_path, monkeypatch):
    _workspace(tmp_path, monkeypatch)
    begin = transfer_begin_write("dest.txt", expected_bytes=2)

    with pytest.raises(ValueError, match="exceeds expected transfer size"):
        transfer_write_chunk("dest.txt", begin["transfer_id"], 0, "dG9vLWxvbmc=")

    transfer_abort_write("dest.txt", begin["transfer_id"])


def test_unpack_enforces_expanded_size_limit_before_replacement(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCAL_SHELL_MCP_MAX_TRANSFER_UNPACKED_BYTES", "3")
    get_settings.cache_clear()
    destination = root / "dst"
    destination.mkdir()
    (destination / "important.txt").write_text("keep", encoding="utf-8")
    archive = root / "large.tar"
    info = tarfile.TarInfo("payload.txt")
    payload = b"four"
    info.size = len(payload)
    with tarfile.open(archive, "w") as tar:
        tar.addfile(info, io.BytesIO(payload))

    with pytest.raises(ValueError, match="expands to more than 3 bytes"):
        transfer_unpack_archive("large.tar", "dst", overwrite=True, cleanup_archive=False)

    assert (destination / "important.txt").read_text(encoding="utf-8") == "keep"


def test_transfer_temp_entrypoints_trigger_unified_pruning(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    (root / "src").mkdir()
    (root / "src" / "file.txt").write_text("data", encoding="utf-8")
    calls = []

    monkeypatch.setattr(transfer_module, "prune_temp_dir", lambda: calls.append(True))

    transfer_alloc_temp_path(".bin")
    pack = transfer_pack_dir("src")

    assert calls == [True, True]
    (root / pack["archive_path"]).unlink()


def test_unpack_reports_post_commit_cleanup_failure_without_rolling_back(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    destination = root / "dst"
    destination.mkdir()
    (destination / "old.txt").write_text("old", encoding="utf-8")
    source = root / "new.txt"
    source.write_text("new", encoding="utf-8")
    archive = root / "payload.tar"
    with tarfile.open(archive, "w") as tar:
        tar.add(source, arcname="new.txt")

    original_remove = transfer_module._remove_existing_path

    def fail_backup_cleanup(path):
        if ".backup-" in path.name:
            raise PermissionError("simulated backup cleanup failure")
        return original_remove(path)

    monkeypatch.setattr(transfer_module, "_remove_existing_path", fail_backup_cleanup)

    result = transfer_unpack_archive("payload.tar", "dst", overwrite=True, cleanup_archive=False)

    assert result["completed"] is True
    assert result["backup_deleted"] is False
    assert "simulated backup cleanup failure" in result["cleanup_errors"][0]
    assert (destination / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (destination / "old.txt").exists()
    assert list(root.glob(".dst.backup-*"))


def test_unpack_polls_cancellation_inside_tar_iteration(tmp_path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    archive = root / "payload.tar.gz"
    archive.write_bytes(b"placeholder")
    cancel_event = threading.Event()
    saw_wrapped_reader = False

    class CancellingTar:
        def __init__(self, fileobj):
            self.fileobj = fileobj

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def __iter__(self):
            nonlocal saw_wrapped_reader
            saw_wrapped_reader = isinstance(self.fileobj, transfer_module._LeaseRefreshingReader)
            cancel_event.set()
            self.fileobj.read(1)
            return iter(())

    def fake_tar_open(*args, **kwargs):
        return CancellingTar(kwargs.get("fileobj"))

    monkeypatch.setattr(transfer_module.tarfile, "open", fake_tar_open)

    with pytest.raises(InterruptedError, match="cancelled"):
        transfer_unpack_archive(
            "payload.tar.gz",
            "dst",
            overwrite=True,
            cleanup_archive=False,
            cancel_event=cancel_event,
        )

    assert saw_wrapped_reader is True
    assert not list(root.glob(".dst.unpack-*"))
