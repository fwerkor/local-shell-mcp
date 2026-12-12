from __future__ import annotations

import pytest

from local_shell_mcp.webui.providers import _data_frames


class _FakeSSEResponse:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    async def aiter_lines(self):
        for line in self._lines:
            yield line


@pytest.mark.asyncio
async def test_sse_data_frames_rejects_unbounded_frame_without_delimiter():
    resp = _FakeSSEResponse([f"data: {'x' * 100}" for _ in range(10)])
    with pytest.raises(ValueError, match="exceeded"):
        async for _ in _data_frames(resp, max_frame_bytes=256):
            pass


@pytest.mark.asyncio
async def test_sse_data_frames_resets_counter_between_frames():
    resp = _FakeSSEResponse([
        "data: " + ("a" * 100),
        "",
        "data: " + ("b" * 100),
        "",
        "data: " + ("c" * 100),
        "",
    ])
    frames = [frame async for frame in _data_frames(resp, max_frame_bytes=150)]
    assert frames == ["a" * 100, "b" * 100, "c" * 100]
