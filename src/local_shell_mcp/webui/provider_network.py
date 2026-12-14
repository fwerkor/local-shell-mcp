"""Network policy for controller-owned native model channels."""

import httpx


def network_mode(value: dict) -> str:
    mode = value.get("network_mode", "inherit")
    if mode not in ("inherit", "direct"):
        raise ValueError("network_mode must be inherit or direct")
    return mode


def network_client_options(mode: str) -> dict:
    if mode == "direct":
        # Disable environment proxy discovery, not HTTPS verification.
        # Retain a deployment's SSL_CERT_FILE/SSL_CERT_DIR.
        return {"trust_env": False, "verify": httpx.create_ssl_context(trust_env=True)}
    if mode != "inherit":
        raise ValueError("Invalid model network mode")
    return {}
