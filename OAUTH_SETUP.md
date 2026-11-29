# ChatGPT OAuth setup

`local-shell-mcp` v0.2 removes Cloudflare Access as the default authentication layer and includes a small OAuth 2.1 authorization server for ChatGPT custom connectors.

## Environment

```env
LOCAL_SHELL_MCP_PUBLIC_BASE_URL=https://local-shell-mcp.example.com
LOCAL_SHELL_MCP_AUTH_MODE=oauth
LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN=replace-with-a-long-random-pin
LOCAL_SHELL_MCP_OAUTH_JWT_SECRET=replace-with-output-of-openssl-rand-hex-32
```

Generate the secret:

```bash
openssl rand -hex 32
```

## Start

```bash
cp .env.example .env
# edit .env
docker compose up -d --build
```

For public access, **prefer a public server with HTTPS reverse proxy**, or forwarding through a public server. **Cloudflare Tunnel is not recommended for file uploads and transfers** because its client-side upload speeds may be very slow; use it only as a fallback.

With the optional Cloudflare Tunnel fallback:

```bash
docker compose --profile tunnel up -d --build
```

## ChatGPT connector

Connector URL:

```text
https://your-public-host.example.com/mcp
```

On first connection, ChatGPT will open `/oauth/authorize`. Enter `LOCAL_SHELL_MCP_OAUTH_ADMIN_PIN` to approve the connector. ChatGPT will then exchange the authorization code for a bearer token and call `/mcp` with `Authorization: Bearer ...`.

External connector access tokens expire after one hour by default and include
`expires_in` and a rotating `refresh_token`. Set
`LOCAL_SHELL_MCP_OAUTH_ACCESS_TOKEN_TTL_S` to a positive number of seconds to
override the lifetime. The legacy value `0` keeps the internal WebUI token
behavior unchanged, but uses the one-hour default for refreshable connector tokens.

Connectors can exchange a refresh token at `/oauth/token` using
`grant_type=refresh_token` and their registered `client_id`. Store the new
refresh token from each response and discard the previous one. Refresh grants
expire after 90 days of inactivity, survive controller restarts with a persistent
state backend, and can be revoked using `/oauth/revoke` with the token and client
ID. Revocation prevents future refreshes; already issued access tokens remain
valid until their expiration. Existing access tokens retain their original lifetime.

The advertised resource, its trailing-slash form and (for the service root)
the matching `/mcp` endpoint are accepted. Other resources are rejected.

## Important

Do not use `LOCAL_SHELL_MCP_AUTH_MODE=none` on a public hostname. This server can execute shell commands in the container.
