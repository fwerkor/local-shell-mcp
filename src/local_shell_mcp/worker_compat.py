"""Compatibility helpers for the standalone Python 3.8+ worker runtime."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import sys
from dataclasses import dataclass
from itertools import zip_longest

if sys.version_info >= (3, 9):  # noqa: UP036 - worker supports Python 3.8
    async def to_thread(func, /, *args, **kwargs):
        return await asyncio.to_thread(func, *args, **kwargs)
else:
    async def to_thread(func, /, *args, **kwargs):
        loop = asyncio.get_running_loop()
        context = contextvars.copy_context()
        return await loop.run_in_executor(None, functools.partial(context.run, func, *args, **kwargs))


def remove_prefix(value: str, prefix: str) -> str:
    return value[len(prefix):] if value.startswith(prefix) else value


def remove_suffix(value: str, suffix: str) -> str:
    return value[:-len(suffix)] if suffix and value.endswith(suffix) else value


def is_relative_to(path, root) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def slotted_dataclass(cls):
    if sys.version_info >= (3, 10):  # noqa: UP036 - worker supports Python 3.8
        return dataclass(slots=True)(cls)
    return dataclass(cls)


def strict_zip(*iterables):
    if sys.version_info >= (3, 10):  # noqa: UP036 - worker supports Python 3.8
        yield from zip(*iterables, strict=True)
        return
    sentinel = object()
    for values in zip_longest(*iterables, fillvalue=sentinel):
        if any(value is sentinel for value in values):
            raise ValueError("zip arguments have different lengths")
        yield values


def file_digest(source, algorithm):
    if sys.version_info >= (3, 11):  # noqa: UP036 - worker supports Python 3.8
        return hashlib.file_digest(source, algorithm)
    digest = hashlib.new(algorithm)
    for chunk in iter(lambda: source.read(256 * 1024), b""):
        digest.update(chunk)
    return digest


def shutdown_executor(executor):
    # GUI backends serialize calls with a lock; at most one call is submitted.
    if sys.version_info >= (3, 9):  # noqa: UP036 - worker supports Python 3.8
        executor.shutdown(wait=False, cancel_futures=True)
    else:
        executor.shutdown(wait=False)
