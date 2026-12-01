"""Exercise the actual distributed bundle with a separate Python interpreter."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from local_shell_mcp.remote_worker_routes import worker_bundle_bytes


def test_standalone_worker_compatibility(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    with tarfile.open(fileobj=io.BytesIO(worker_bundle_bytes()), mode="r:gz") as archive:
        archive.extractall(runtime, filter="data")

    python = os.environ.get("LSM_TEST_WORKER_PYTHON", sys.executable)
    env = {
        **os.environ,
        "PYTHONPATH": str(runtime),
        "LOCAL_SHELL_MCP_STATE_BACKEND": "file",
        "LOCAL_SHELL_MCP_AUTH_MODE": "none",
        "LOCAL_SHELL_MCP_WORKSPACE_ROOT": str(tmp_path),
        "LOCAL_SHELL_MCP_STATE_DIR": str(tmp_path / "state"),
        "LOCAL_SHELL_MCP_WORKER_STATE_DIR": str(tmp_path / "worker-state"),
        "LOCAL_SHELL_MCP_CONFIG": "",
    }
    code = """
import asyncio
import contextvars
import hashlib
import io
import pathlib
from local_shell_mcp import desktop_stream, remote_worker_cli
from local_shell_mcp.remote_worker_installer import _preflight_runtime
from local_shell_mcp.worker_compat import file_digest, is_relative_to, remove_prefix, remove_suffix, strict_zip, to_thread
from local_shell_mcp.settings import get_settings

assert get_settings().state_backend == "file"
for path in pathlib.Path("runtime").rglob("*.py"):
    compile(path.read_bytes(), str(path), "exec")
assert file_digest(io.BytesIO(b"worker"), "blake2s").digest() == hashlib.blake2s(b"worker").digest()
assert remove_prefix("state://test", "state://") == "test"
assert remove_suffix("file.json", ".json") == "file"
assert is_relative_to(pathlib.Path("a/b"), pathlib.Path("a"))
assert not is_relative_to(pathlib.Path("ab/c"), pathlib.Path("a"))
assert list(strict_zip([1, 2], [3, 4])) == [(1, 3), (2, 4)]
try:
    list(strict_zip([1], [2, 3]))
except ValueError:
    pass
else:
    raise AssertionError("strict_zip accepted different lengths")

var = contextvars.ContextVar("worker_context")
async def check():
    var.set("worker")
    assert await to_thread(var.get) == "worker"
    assert await to_thread(lambda *, value: value, value=42) == 42
asyncio.run(check())
scratch = pathlib.Path("preflight").resolve()
scratch.mkdir()
_preflight_runtime(pathlib.Path("runtime").resolve(), scratch)
"""
    for args in (["-c", code], ["-m", "local_shell_mcp.remote_worker", "--help"]):
        completed = subprocess.run(
            [python, *args], cwd=tmp_path, env=env, text=True, capture_output=True,
            check=False, timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("openssl"), reason="requires Linux OpenSSL")
def test_worker_terminal_tls_upgrade(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    with tarfile.open(fileobj=io.BytesIO(worker_bundle_bytes()), mode="r:gz") as archive:
        archive.extractall(runtime, filter="data")
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
         "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True, timeout=20,
    )
    code = """
import asyncio
import ssl
import sys
from local_shell_mcp.remote_terminal_ws_client import _start_tls

async def main():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(sys.argv[1], sys.argv[2])

    async def echo(reader, writer):
        try:
            assert await reader.readexactly(4) == b"ping"
            writer.write(b"pong")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(echo, "127.0.0.1", 0, ssl=context)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        try:
            await _start_tls(reader, writer, "localhost")
            writer.write(b"ping")
            await writer.drain()
            assert await reader.readexactly(4) == b"pong"
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        server.close()
        await server.wait_closed()
asyncio.run(main())
"""
    completed = subprocess.run(
        [os.environ.get("LSM_TEST_WORKER_PYTHON", sys.executable), "-c", code, str(cert), str(key)],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(runtime), "SSL_CERT_FILE": str(cert)},
        text=True, capture_output=True, check=False, timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
