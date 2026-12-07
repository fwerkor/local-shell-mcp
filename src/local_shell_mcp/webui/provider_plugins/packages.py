"""Single-user plugin installation and versioned local package registry."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import uuid
from contextlib import suppress
from pathlib import Path

from .. import routes

_LOCK = asyncio.Lock()
_PACKAGE = re.compile(r"(?:@[a-zA-Z0-9._-]+/)?[a-zA-Z0-9._-]+(?:@[a-zA-Z0-9.*^~_+-]+)?")
_ID = re.compile(r"[a-f0-9]{32}")


def root() -> Path:
    return Path(routes.get_settings().state_dir) / "provider-plugins"


def installed() -> dict:
    path = root() / "registry.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def entries() -> dict:
    return {key: Path(item["entry"]) for key, item in installed().items()}


def _write(items):
    directory = root()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = directory / (".registry-" + uuid.uuid4().hex)
    try:
        temporary.write_text(json.dumps(items), encoding="utf-8")
        temporary.replace(directory / "registry.json")
    finally:
        temporary.unlink(missing_ok=True)


def runtime_env():
    return {key: os.environ[key] for key in (
        "PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY",
        "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
    ) if key in os.environ}


def bun_path():
    explicit = os.environ.get("LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN")
    if explicit:
        return explicit
    executable = "bun.exe" if os.name == "nt" else "bun"
    candidate = root() / "runtime" / "node_modules" / ".bin" / executable
    return shutil.which("bun") or (str(candidate) if candidate.is_file() else None)


async def _command(*args, cwd, timeout=120):
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=str(cwd), env=runtime_env(), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        if await asyncio.wait_for(proc.wait(), timeout):
            raise ValueError("Plugin package installation failed")
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


async def ensure_bun():
    found = bun_path()
    if found:
        return found
    npm = shutil.which("npm")
    if not npm:
        raise ValueError("Bun or npm must be installed on the controller")
    directory = root() / "runtime"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # npm otherwise walks upward to the nearest package.json or node_modules.
    manifest = directory / "package.json"
    if not manifest.exists():
        manifest.write_text('{"private":true}', encoding="utf-8")
    # Pin the runtime to the same tested version as the image builder.
    await _command(npm, "install", "--prefix", str(directory), "--no-audit", "--no-fund",
                   "bun@1.3.14", cwd=directory)
    found = bun_path()
    if not found:
        raise ValueError("Bun installation failed")
    return found


def _source(source):
    if not isinstance(source, str) or not source or len(source) > 2048:
        raise ValueError("Invalid plugin source")
    if Path(source).is_absolute():
        path = Path(source).resolve()
        if not path.is_file() or path.suffix not in {".js", ".mjs", ".ts", ".mts", ".cjs"}:
            raise ValueError("Local plugin must be an existing module file")
        return str(path), True
    if _PACKAGE.fullmatch(source) and not source.startswith(("-", ".")):
        return source, False
    if re.fullmatch(r"(?:git\+)?https://[A-Za-z0-9.-]+/[A-Za-z0-9_./-]+(?:#[A-Za-z0-9_./-]+)?", source):
        return source, False
    raise ValueError("Use an npm package, HTTPS Git repository or absolute module path")


async def install(source, *, plugin_id=None):
    source, local = _source(source)
    async with _LOCK:
        items = installed()
        if plugin_id is not None and (not _ID.fullmatch(plugin_id) or plugin_id not in items):
            raise ValueError("Unknown installed plugin")
        if plugin_id is None and any(item["source"] == source for item in items.values()):
            raise ValueError("Plugin source is already installed")
        if len(items) >= 64 and plugin_id is None:
            raise ValueError("Too many installed plugins")
        await ensure_bun()
        directory = root() / ("package-" + uuid.uuid4().hex)
        try:
            if local:
                entry = Path(source)
            else:
                directory.mkdir(mode=0o700, parents=True)
                (directory / "package.json").write_text('{"private":true}', encoding="utf-8")
                await _command(bun_path(), "add", "--exact", "--ignore-scripts", source, cwd=directory)
                dependencies = json.loads((directory / "package.json").read_text(encoding="utf-8")).get("dependencies", {})
                if len(dependencies) != 1:
                    raise ValueError("Could not identify installed package")
                package = next(iter(dependencies))
                entry = directory / "entry.mjs"
                specifier = json.dumps(package)
                entry.write_text(f"import * as plugin from {specifier};\nexport * from {specifier};\nexport default plugin.default;\n", encoding="utf-8")
            # Validate before publishing the entry to existing channels.
            identity = plugin_id or uuid.uuid4().hex
            from .runtime import open_entry
            async with open_entry(entry, 30, plugin_id=identity) as (_, catalog):
                if not catalog:
                    raise ValueError("Plugin declares no compatible providers")
            items[identity] = {"source": source, "entry": str(entry), "directory": str(directory) if not local else None}
            _write(items)
            return identity
        except BaseException:
            if directory.exists():
                shutil.rmtree(directory, ignore_errors=True)
            raise


async def remove(plugin_id):
    async with _LOCK:
        items = installed()
        if plugin_id not in items:
            raise ValueError("Unknown installed plugin")
        items.pop(plugin_id)
        _write(items)


def cleanup():
    """Run once at controller startup, before any plugin request."""
    active = {item.get("directory") for item in installed().values()}
    from .runtime import registry
    try:
        storage_ids = {hashlib.sha256(name.encode()).hexdigest() for name in registry()}
    except (ValueError, OSError):
        storage_ids = None
    for path in (root() / "storage").glob("*"):
        if (storage_ids is not None and path.is_dir() and re.fullmatch(r"[a-f0-9]{64}", path.name)
                and path.name not in storage_ids):
            shutil.rmtree(path, ignore_errors=True)
    for path in root().glob("package-*"):
        if path.is_dir() and str(path) not in active:
            shutil.rmtree(path, ignore_errors=True)
