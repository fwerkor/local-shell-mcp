from types import SimpleNamespace

import pytest

from local_shell_mcp import conpty_ops, human_ui, shell_ops


@pytest.mark.parametrize(
    ("raw", "lines", "expected"),
    [
        (b"", 1, ""),
        (b"first\r\n\r17%\r18%\r", 1, "\r17%\r18%\r"),
        (b"first\r\n\r17%\r18%\r\n", 1, "\r17%\r18%\r\n"),
        (b"first\r\n\x1b[2K\r18%\r\nnext\n", 2, "\x1b[2K\r18%\r\nnext\n"),
        (b"first\n\n", 1, "\n"),
        (b"one\rtwo", 1, "one\rtwo"),
        (b"first\r\nsecond\r", 0, "first\r\nsecond\r"),
        (b"first\r\nsecond\r", 20, "first\r\nsecond\r"),
        ("中文\r\n进度\r".encode(), 1, "进度\r"),
    ],
)
@pytest.mark.parametrize("backend", ["conpty", "native"])
@pytest.mark.asyncio
async def test_shell_read_preserves_terminal_control_characters(
    monkeypatch, backend, raw, lines, expected
):
    session = SimpleNamespace(output=SimpleNamespace(data=bytearray(raw)))
    if backend == "conpty":
        monkeypatch.setitem(conpty_ops._CONPTY_SHELL_SESSIONS, "terminal", session)
        read = conpty_ops.read_shell
    else:
        monkeypatch.setitem(shell_ops._NATIVE_SHELL_SESSIONS, "terminal", session)
        read = shell_ops._native_read_shell
    assert (await read("terminal", lines))["output"] == expected


@pytest.mark.parametrize(
    ("backend", "expected"),
    [
        ("conpty", "one\r\n\r17%\r18%\r\nnext\nlast"),
        ("native", "one\r\n\r17%\r18%\r\nnext\r\nlast"),
        ("tmux-system", "one\r\n\r17%\r18%\r\nnext\r\nlast"),
    ],
)
@pytest.mark.asyncio
async def test_polling_terminal_replays_backend_output(monkeypatch, backend, expected):
    async def dispatch(machine, local_call, tool, args):
        if tool == "shell_list":
            return {"sessions": [{"session_id": "terminal", "backend": backend}]}
        assert tool == "shell_read"
        return {"output": "one\r\n\r17%\r18%\r\nnext\nlast"}

    monkeypatch.setattr(human_ui, "_machine_dispatch", dispatch)
    monkeypatch.setattr(human_ui, "_machine_uses_windows_paths", lambda machine: True)
    process = await human_ui._spawn_shell_process("worker", "terminal", 80, 24)
    assert await process.read() == (
        b"\x1b[?25l\x1b[3J\x1b[H\x1b[2J" + expected.encode() + b"\x1b[?25h"
    )
