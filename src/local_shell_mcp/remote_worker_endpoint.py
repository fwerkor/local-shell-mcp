"""Validation and mutual identity proof for an explicitly selected HTTPS origin."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import urllib.request
from typing import Any
from urllib.parse import urlsplit


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


def https_origin(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("worker migration requires an HTTPS origin")
    if not value.isascii() or any(c.isspace() or ord(c) < 33 for c in value) or "\\" in value:
        raise ValueError("worker migration requires an HTTPS origin")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.password is not None or parsed.path not in {"", "/"}
        or parsed.query or parsed.fragment or "?" in value or "#" in value
        or "%" in parsed.netloc or parsed.port == 0
    ):
        raise ValueError("worker migration requires an HTTPS origin without credentials or path")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    elif not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError("invalid worker migration host")
    port = parsed.port
    return "https://" + host + (f":{port}" if port not in {None, 443} else "")


def identity_proof(access: str, name: str, origin: str, nonce: str, role: str) -> str:
    message = json.dumps(
        ["lsm-worker-endpoint-v1", role, name, origin, nonce], separators=(",", ":")
    ).encode("utf-8")
    return hmac.new(access.encode("utf-8"), message, hashlib.sha256).hexdigest()


def valid_proof_field(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def endpoint_post(origin: str, path: str, payload: dict[str, Any], *,
                  headers: dict[str, str] | None = None) -> dict[str, Any]:
    origin = https_origin(origin)
    request = urllib.request.Request(
        origin + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    # Use the platform trust store and never follow a redirect to another origin.
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(request, timeout=8) as response:
        if response.status != 200:
            raise RuntimeError("worker endpoint verification failed")
        data = response.read(65537)
    if len(data) > 65536:
        raise RuntimeError("worker endpoint verification response too large")
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("worker endpoint verification failed")
    body = result.get("data")
    if not isinstance(body, dict):
        raise RuntimeError("worker endpoint verification failed")
    return body


def verify_controller(origin: str, name: str, access: str) -> None:
    origin = https_origin(origin)
    nonce = secrets.token_hex(32)
    result = endpoint_post(origin, "/remote/endpoint-proof", {
        "name": name,
        "origin": origin,
        "nonce": nonce,
        "proof": identity_proof(access, name, origin, nonce, "worker"),
    })
    expected = identity_proof(access, name, origin, nonce, "controller")
    proof = result.get("proof")
    if not valid_proof_field(proof) or not hmac.compare_digest(proof, expected):
        raise PermissionError("new endpoint does not belong to the enrolled controller")


def verify_resume(origin: str, access: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    result = endpoint_post(origin, "/remote/resume", payload or {}, headers={"Authorization": "Bearer " + access})
    token = result.get("token")
    if not isinstance(token, str) or not hmac.compare_digest(token, access) or not result.get("name"):
        raise PermissionError("endpoint did not resume the enrolled identity")
    return result
