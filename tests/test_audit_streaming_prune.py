from __future__ import annotations

import json
import os
from pathlib import Path

from local_shell_mcp import audit


def test_prune_payload_store_streams_log_without_read_text(tmp_path: Path, monkeypatch):
    log_path = tmp_path / "audit.jsonl"
    payload_dir = audit._payload_directory_path(log_path)
    payload_dir.mkdir(parents=True)

    keep_digest = "a" * 64
    drop_digest = "b" * 64
    keep_file = payload_dir / f"{keep_digest}.json.gz"
    drop_file = payload_dir / f"{drop_digest}.json.gz"
    keep_file.write_bytes(b"keep")
    drop_file.write_bytes(b"drop")

    old_mtime = 1.0
    os.utime(keep_file, (old_mtime, old_mtime))
    os.utime(drop_file, (old_mtime, old_mtime))

    ref = {
        audit._AUDIT_PAYLOAD_MARKER: {
            "version": audit._AUDIT_PAYLOAD_VERSION,
            "sha256": keep_digest,
            "bytes": 4,
        },
        "preview": "keep",
    }
    log_path.write_text(json.dumps({"event": "x", "body": ref}) + "\n", encoding="utf-8")

    def fail_read_text(self, *args, **kwargs):
        raise AssertionError("read_text must not be called during payload store pruning")

    monkeypatch.setattr(Path, "read_text", fail_read_text)

    assert audit._prune_payload_store(log_path) is True
    assert keep_file.exists()
    assert not drop_file.exists()
