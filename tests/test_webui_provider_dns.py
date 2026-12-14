"""Controller DNS overrides preserve the TLS and HTTP origin."""

import asyncio
import json
import ssl
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from local_shell_mcp.webui.model_discovery import _fetch_models
from local_shell_mcp.webui.provider_network import network_client_options
from local_shell_mcp.webui.provider_plugins.runtime import client_options
from local_shell_mcp.webui.providers import ProviderConfig

ENV = "LOCAL_SHELL_MCP_MODEL_DNS_OVERRIDES"


@pytest.mark.parametrize("raw", [
    "{", "[]", '{"*.invalid":"192.0.2.1"}',
    '{"models.invalid":"not-an-ip"}',
    '{"models.invalid":"0.0.0.0"}',
    '{"models.invalid":"224.0.0.1"}',
    '{"models.invalid":"::1%eth0"}',
    '{"models.invalid:443":"192.0.2.1"}',
    '{"192.0.2.2":"192.0.2.1"}',
    '{"models.invalid":"192.0.2.1","MODELS.INVALID":"192.0.2.2"}',
])
def test_invalid_controller_dns_configuration_is_redacted(monkeypatch, raw):
    monkeypatch.setenv(ENV, raw)
    assert network_client_options("inherit", "https://models.invalid/v1") == {}
    with pytest.raises(ValueError, match="Invalid Controller model DNS override configuration"):
        network_client_options("direct", "https://models.invalid/v1")


def test_override_only_applies_to_matching_direct_https_origin(monkeypatch):
    monkeypatch.setenv(ENV, '{"MODELS.INVALID":"192.0.2.1"}')
    assert network_client_options("inherit", "https://models.invalid/v1") == {}
    assert "transport" not in network_client_options("direct", "https://other.invalid/v1")
    assert "transport" not in network_client_options("direct", "http://localhost/v1")
    assert "transport" in network_client_options("direct", "https://models.invalid/v1")


def _server_context(tmp_path, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "models.invalid")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("models.invalid")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context


async def test_real_tls_discovery_and_provider_transport_keep_original_host(tmp_path, monkeypatch):
    context = _server_context(tmp_path, monkeypatch)
    monkeypatch.setenv(ENV, json.dumps({
        "models.invalid": "127.0.0.1", "wrong.invalid": "127.0.0.1",
    }))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    sni = []
    requests = []
    context.set_servername_callback(lambda sock, name, ctx: sni.append(name))

    async def handler(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            requests.append(request)
            body = b'{"data":[{"id":"test-model","context_length":8192}]}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(body)}\r\n".encode()
                         + b"Connection: close\r\n\r\n" + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=context)
    async with server:
        port = server.sockets[0].getsockname()[1]
        base = f"https://models.invalid:{port}/v1"
        result = await _fetch_models("openai", base, "test-key", mode="direct")
        assert result["models"] == ["test-model"]
        config = ProviderConfig("openai", "test-model", base + "/chat/completions", "test-key",
                                network_mode="direct")
        async with httpx.AsyncClient(**client_options(config)) as client:
            response = await client.get(base + "/chat/completions")
            assert response.status_code == 200
        wrong = f"https://wrong.invalid:{port}/v1"
        async with httpx.AsyncClient(**network_client_options("direct", wrong)) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(wrong)
    assert sni[:2] == ["models.invalid", "models.invalid"]
    assert len(requests) == 2
    assert all(f"host: models.invalid:{port}".encode() in req.lower() for req in requests)
