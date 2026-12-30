from __future__ import annotations

import asyncio
import base64
import json
import os
from contextlib import suppress

from .fs_ops import missing_path_context, resolve_path
from .process_utils import managed_process_kwargs
from .settings import get_settings
from .shell_ops import READER_DRAIN_TIMEOUT_S, _close_process_transport
from .worker_compat import to_thread

# grep reports diagnostics, not command output: cap them separately so a noisy
# search cannot dump a full max_output_bytes blob of stderr into the conversation.
GREP_STDERR_LIMIT_BYTES = 8_192
# rg emits each match as one JSON line holding the whole matching line, so a
# minified file easily exceeds asyncio's 64 KiB default. Longer events are skipped.
GREP_EVENT_LIMIT_BYTES = 8 * 1024 * 1024
# Keep such lines from flooding the conversation once they can be read.
GREP_TEXT_LIMIT_CHARS = 65_536


def _rg_text(field: dict) -> str:
    """ripgrep encodes non-UTF-8 paths and matching lines as base64."""
    if "bytes" in field:
        return base64.b64decode(field["bytes"]).decode("utf-8", errors="replace")
    return field.get("text", "")


async def grep(query: str, cwd: str = ".", glob: str | None = None, regex: bool = True, case_sensitive: bool = True, max_results: int | None = None) -> dict:
    settings = get_settings()
    max_results = max(1, min(max_results or settings.max_grep_results, settings.max_grep_results))
    base = resolve_path(cwd, must_exist=True)
    args = [settings.rg_bin, "--json", "--line-number", "--column"]
    if not regex:
        args.append("--fixed-strings")
    if not case_sensitive:
        args.append("--ignore-case")
    if glob:
        args.extend(["--glob", glob])
    args.extend(["--", query])

    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(base),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=GREP_EVENT_LIMIT_BYTES,
        **managed_process_kwargs(),
    )
    matches = []
    stderr_parts: list[bytes] = []
    stopped_early = False
    timed_out = False
    clipped = False

    def terminate_if_running() -> bool:
        if proc.returncode is not None:
            return False
        with suppress(ProcessLookupError):
            proc.terminate()
            return True
        return False

    async def read_stderr() -> None:
        if proc.stderr is None:
            return
        # Keep reading past the limit: rg blocks once an undrained stderr pipe is full.
        remaining = GREP_STDERR_LIMIT_BYTES + 1
        while chunk := await proc.stderr.read(65536):
            stderr_parts.append(chunk[:remaining])
            remaining -= len(stderr_parts[-1])

    stderr_task = asyncio.create_task(read_stderr())
    try:
        if proc.stdout is not None:
            while True:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=60)
                except ValueError:
                    # The event exceeds the reader limit; readline() discarded it.
                    clipped = True
                    continue
                if not line:
                    break
                try:
                    obj = json.loads(line)
                except (ValueError, RecursionError):
                    # The tail of a discarded event can start mid-character or inside
                    # a long run of brackets.
                    continue
                if obj.get("type") != "match":
                    continue
                data = obj.get("data", {})
                submatches = data.get("submatches") or [{}]
                first = submatches[0]
                text = _rg_text(data.get("lines", {})).rstrip("\n")
                if len(text) > GREP_TEXT_LIMIT_CHARS:
                    text = text[:GREP_TEXT_LIMIT_CHARS]
                    clipped = True
                matches.append(
                    {
                        "path": _rg_text(data["path"]) if data.get("path") else None,
                        "line": data.get("line_number"),
                        "column": first.get("start") + 1 if first.get("start") is not None else None,
                        "text": text,
                    }
                )
                if len(matches) >= max_results:
                    stopped_early = True
                    terminate_if_running()
                    break
        try:
            await asyncio.wait_for(proc.wait(), timeout=2 if stopped_early else 60)
        except (asyncio.TimeoutError, TimeoutError):  # noqa: UP041
            timed_out = True
            terminate_if_running()
            with suppress(Exception):
                await proc.wait()
        # stderr normally hits EOF with the process. Only wait after an abnormal
        # exit; the finally clause cancels a stalled reader without waiting.
        if proc.returncode not in {0, 1}:
            await asyncio.wait({stderr_task}, timeout=READER_DRAIN_TIMEOUT_S)
    except (asyncio.TimeoutError, TimeoutError):  # noqa: UP041
        timed_out = True
        terminate_if_running()
        with suppress(Exception):
            await proc.wait()
    finally:
        if not stderr_task.done():
            stderr_task.cancel()
        await asyncio.gather(stderr_task, return_exceptions=True)
        await _close_process_transport(proc)

    stderr_bytes = b"".join(stderr_parts)
    stderr_truncated = len(stderr_bytes) > GREP_STDERR_LIMIT_BYTES
    if stderr_truncated:
        stderr_bytes = stderr_bytes[:GREP_STDERR_LIMIT_BYTES]
    return {
        "ok": (not timed_out) and (stopped_early or proc.returncode in {0, 1}),
        "matches": matches,
        "count": len(matches),
        "truncated": stopped_early or stderr_truncated or timed_out or clipped,
        "stderr_truncated": stderr_truncated,
        "timed_out": timed_out,
        "stderr": stderr_bytes.decode(errors="replace"),
    }


def tree_sync(cwd: str = ".", depth: int = 3, max_entries: int = 500) -> dict:
    settings = get_settings()
    base = resolve_path(cwd)
    if not base.exists():
        context = missing_path_context(base, max_entries=min(max_entries, 100))
        return {
            "root": context["path"],
            "exists": False,
            "is_directory": False,
            "entries": [],
            "count": 0,
            "truncated": False,
            "message": f"Path does not exist: {context['path']}",
            "nearest_existing_parent": context["nearest_existing_parent"],
            "nearest_parent_entries": context["nearest_parent_entries"],
            "nearest_parent_entries_truncated": context["truncated"],
        }
    if not base.is_dir():
        return {
            "root": str(base),
            "exists": True,
            "is_directory": False,
            "entries": [],
            "count": 0,
            "truncated": False,
            "message": f"Path exists but is not a directory: {base}",
        }

    depth = max(0, min(depth, 10))
    limit = max(1, min(max_entries, settings.max_tree_entries))
    rows: list[str] = []
    count = 0
    truncated = False

    def walk(directory, current_depth: int) -> None:  # noqa: ANN001
        nonlocal count, truncated
        if current_depth >= depth:
            return
        try:
            if count >= limit:
                # The last row was a directory. Probe for a visible child without listing it in full.
                with os.scandir(directory) as children:
                    truncated = any(child.name != ".git" for child in children)
                return
            names = os.listdir(directory)
        except OSError:
            return
        for name in names:
            if name == ".git":
                continue
            if count >= limit:
                truncated = True
                return
            path = directory / name
            rel = path.relative_to(base)
            indent = "  " * (len(rel.parts) - 1)
            try:
                is_directory = path.is_dir() and not path.is_symlink()
            except OSError:
                is_directory = False
            suffix = "/" if is_directory else ""
            rows.append(f"{indent}{path.name}{suffix}")
            count += 1
            if is_directory:
                walk(path, current_depth + 1)
            if truncated:
                return

    walk(base, 0)
    return {
        "root": str(base),
        "exists": True,
        "is_directory": True,
        "entries": rows,
        "count": count,
        "truncated": truncated,
    }


async def tree(cwd: str = ".", depth: int = 3, max_entries: int = 500) -> dict:
    return await to_thread(tree_sync, cwd, depth, max_entries)
