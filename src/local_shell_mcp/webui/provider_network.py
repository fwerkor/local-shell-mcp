"""Network policy for controller-owned native model channels."""

import ipaddress
from urllib.parse import urlsplit

import httpcore
import httpx


def network_mode(value: dict) -> str:
    mode = value.get("network_mode", "inherit")
    if mode not in ("inherit", "direct"):
        raise ValueError("network_mode must be inherit or direct")
    return mode


def validate_dns_override(value, mode: str, url: str) -> str:
    """Validate an optional literal address for a native direct HTTPS channel."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > 64 or "%" in value:
        raise ValueError("DNS override must be a literal IPv4 or IPv6 address")
    if mode != "direct" or urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
        raise ValueError("DNS override requires a direct HTTPS model channel")
    try:
        address = ipaddress.ip_address(value.strip())
        if address.is_unspecified or address.is_multicast:
            raise ValueError
    except ValueError:
        raise ValueError("DNS override must be a literal IPv4 or IPv6 address") from None
    return str(address)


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


def network_client_options(mode: str, url: str = "", dns_override: str = "") -> dict:
    address = validate_dns_override(dns_override, mode, url)
    if mode == "direct":
        # Disable environment proxy discovery, not HTTPS verification.
        # Retain a deployment's SSL_CERT_FILE/SSL_CERT_DIR.
        ssl_context = httpx.create_ssl_context(trust_env=True)
        options = {"trust_env": False, "verify": ssl_context}
        if address:
            # HTTPX normalizes IDNA hostnames before opening the connection.
            origin = httpx.URL(url)
            options["transport"] = _PinnedModelTransport(
                origin.raw_host.decode("ascii"), address, origin.port or 443, ssl_context,
            )
        return options
    if mode != "inherit":
        raise ValueError("Invalid model network mode")
    return {}
