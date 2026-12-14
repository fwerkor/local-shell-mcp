"""Network policy for controller-owned native model channels."""

import ipaddress
import json
import os
import re
from urllib.parse import urlsplit

import httpcore
import httpx

_DNS_ENV = "LOCAL_SHELL_MCP_MODEL_DNS_OVERRIDES"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def network_mode(value: dict) -> str:
    mode = value.get("network_mode", "inherit")
    if mode not in ("inherit", "direct"):
        raise ValueError("network_mode must be inherit or direct")
    return mode


def _dns_overrides() -> dict[str, str]:
    """Read trusted Controller configuration, not channel/user-supplied data."""
    raw = os.getenv(_DNS_ENV, "")
    if not raw:
        return {}
    try:
        if len(raw) > 16384:
            raise ValueError
        values = json.loads(raw)
        if not isinstance(values, dict) or len(values) > 64:
            raise ValueError
        overrides = {}
        for name, value in values.items():
            name = name.lower()
            if (len(name) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in name.split("."))
                    or name in overrides or not isinstance(value, str) or "%" in value):
                raise ValueError
            # Only exact DNS hostnames and literal addresses. No URLs, wildcards,
            # port overrides, or system resolver changes.
            if all(label.isdigit() for label in name.split(".")):
                raise ValueError
            ip = ipaddress.ip_address(value)
            if ip.is_unspecified or ip.is_multicast:
                raise ValueError
            overrides[name] = str(ip)
        return overrides
    except (ValueError, TypeError):
        # This configuration may reveal private network topology.
        raise ValueError("Invalid Controller model DNS override configuration") from None


class _PinnedModelBackend(httpcore.AsyncNetworkBackend):
    """Dial the configured address while preserving the original TLS origin."""

    def __init__(self, hostname: str, address: str, port: int):
        self.hostname = hostname
        self.address = address
        self.port = port
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if host.lower() != self.hostname or port != self.port:
            raise httpcore.ConnectError("Unexpected model endpoint for DNS override")
        return await self._backend.connect_tcp(
            self.address, port, timeout=timeout, local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("Unix sockets are not valid DNS override destinations")

    async def sleep(self, seconds):
        await self._backend.sleep(seconds)


class _PinnedModelTransport(httpx.AsyncHTTPTransport):
    def __init__(self, hostname: str, address: str, port: int, ssl_context):
        super().__init__(verify=ssl_context, trust_env=False)
        # As in the public web-research transport, preserve HTTPX's normal
        # URL, Host header and TLS SNI. Only replace the socket dialer.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context, max_connections=100,
            max_keepalive_connections=20, keepalive_expiry=5.0,
            network_backend=_PinnedModelBackend(hostname, address, port),
        )


def network_client_options(mode: str, url: str = "") -> dict:
    if mode == "direct":
        # Disable environment proxy discovery, not HTTPS verification.
        # Retain a deployment's SSL_CERT_FILE/SSL_CERT_DIR.
        ssl_context = httpx.create_ssl_context(trust_env=True)
        options = {"trust_env": False, "verify": ssl_context}
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname:
            address = _dns_overrides().get(parsed.hostname)
            if address:
                options["transport"] = _PinnedModelTransport(
                    parsed.hostname, address, parsed.port or 443, ssl_context,
                )
        return options
    if mode != "inherit":
        raise ValueError("Invalid model network mode")
    return {}
