# Provider plugins

Status: metadata compatibility foundation only; not yet enabled in the WebUI.

## Boundary

A plugin supplies provider/model metadata and authentication interaction. Keep
LSM's existing four wire protocols, tool-call decoding, usage accounting,
virtual channels, sampling, and conversation identities. Channel instances
remain independent even when they select the same plugin.

The initial contract is the provider subset of OpenCode v1 as documented by
[Magpie](https://usemagpie.ai/docs/plugins). The host supports local module
entry points, `config`, `auth.methods` and ordered prompts, including conditional
and asynchronous validation. It does not claim compatibility with OpenCode v2,
pi packages, arbitrary agent hooks, or full Magpie RPC.

`host.mjs` uses newline-delimited JSON and returns projected metadata only. The
Python projection maps the four explicitly supported AI SDK identifiers to LSM
protocols and keeps catalog and wire model IDs separate. Unknown SDKs fail closed.

## Release gates

- Establish a separately permissioned plugin runtime before making installation
  available in the UI. A JavaScript process alone is not an isolation boundary.
  Require explicit trust of the package and pinned versions; never pass the
  controller environment, database, or another channel's credentials to it.
- Add a managed optional runtime and explicit installation/update/remove flow;
  no runtime required for users of ordinary channels.
- Add the authenticated channel configuration API and render the ordered prompt
  protocol in the existing channel dialog. Keep secrets out of public metadata,
  logs and errors, and provide cancellation and expiration for sign-in sessions.
- Support documented authentication flows and scoped credential lifecycle,
  per-account model discovery and usage. Only integrate upstream APIs and grants
  authorized for the intended use.
- Connect a streaming transport to existing protocol implementations; test
  cancellation, backpressure, concurrent accounts, non-2xx errors, tool calls,
  reasoning and usage without buffering entire responses.
- Verify legacy channel migration with stable channel IDs and explicit user
  reauthorization when required. Do not remove legacy Codex channels before
  an authorized replacement has passed equivalent functional tests.

The current host is only exercised with a local, trusted synthetic fixture. It
is not exposed through HTTP or used by the production model request path.
