"""HTTPX transport plumbing shared by controller-owned network policies."""

import httpcore
import httpx


class NetworkBackend(httpcore.AsyncNetworkBackend):
    """Delegate socket I/O while applying a caller-defined address policy."""

    def __init__(self, address_error: str):
        self._backend = httpcore.AnyIOBackend()
        self._address_error = address_error

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        raise NotImplementedError

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError(self._address_error)

    async def sleep(self, seconds):
        await self._backend.sleep(seconds)


class NetworkTransport(httpx.AsyncHTTPTransport):
    """Retain HTTPX request and TLS behavior with a policy-controlled dialer."""

    def __init__(
        self,
        backend: NetworkBackend,
        *,
        ssl_context=None,
        max_connections: int,
        max_keepalive_connections: int | None,
        keepalive_expiry: float | None,
    ):
        super().__init__(verify=ssl_context, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
            network_backend=backend,
        )
