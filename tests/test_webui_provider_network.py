"""Native model network policy validation."""

import ssl

import pytest

from local_shell_mcp.webui.provider_network import network_client_options, network_mode


def test_network_modes_and_transport_options():
    assert network_mode({}) == "inherit"
    assert network_mode({"network_mode": "direct"}) == "direct"
    assert network_client_options("inherit") == {}
    options = network_client_options("direct")
    assert options["trust_env"] is False
    assert options["verify"].check_hostname
    assert options["verify"].verify_mode == ssl.CERT_REQUIRED


def test_invalid_network_modes_are_rejected():
    with pytest.raises(ValueError, match="network_mode must be inherit or direct"):
        network_mode({"network_mode": "invalid"})
    with pytest.raises(ValueError, match="Invalid model network mode"):
        network_client_options("invalid")
