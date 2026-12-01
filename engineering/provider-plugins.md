# Provider plugins

Status: opt-in API-key provider integration. Not a complete OpenCode or Magpie
runtime. Do not enable for untrusted third-party packages.

## Design

A provider plugin supplies model metadata, authentication prompts and request
transport. LSM retains the existing four wire protocols, SSE parsing, tool-call
decoding, token accounting, virtual channels, sampling and conversation IDs.
Each named channel stores its own plugin authentication data; native key
fields and the public profile API do not carry it.

The supported subset follows OpenCode v1 and the
[Magpie provider plugin contract](https://usemagpie.ai/docs/plugins):
`config`, API-key `auth.methods` and conditional prompts, API-key authorization,
`auth.loader` including fetch, `provider.models` and `auth.usage`. One channel
must use a single API protocol and base URL. Catalog and wire model IDs are
separate. Unknown SDKs are rejected rather than guessed.

## Operator-approved installation

No plugin runtime is started unless an operator has explicitly configured a
manifest. Install Bun separately, install/review a trusted plugin and its
dependencies in a separate directory, and create a JSON manifest with absolute
module entry paths, for example:

```json
{"acme": "/opt/lsm-provider-plugins/acme/index.mjs"}
```

Set `LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST` to the absolute manifest path
on the Controller. If Bun is not on PATH, set
`LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN` to its executable path. The plugin choice
appears in the existing Add channel menu. Choose the approved package,
provider, API-key method, fill its prompts, then enter the key and save.
The model catalog and context/output limits are imported from the plugin.
The channel list offers an explicit model refresh; normal channel deletion
removes the associated credential. The admin plugin endpoint also supports
querying the usage hook.

Updating the approved module on disk changes the code used by subsequent calls.
Remove an entry from the manifest to prevent its execution; first remove or
reconfigure dependent channels to avoid breaking them. The controller does
not download arbitrary npm or Git packages, execute installation scripts or
install Bun automatically.

## Runtime trust model

The Bun host communicates with Python over newline-delimited JSON. It starts
on demand, and exits after each metadata operation or request. Streams preserve
status and headers and use bounded base64 frames with pipe backpressure;
timeouts and cancellation tear down the process. It receives a minimal
environment and only the selected channel's credentials, not controller APIs.
**This process boundary is not an operating-system sandbox.** A plugin runs
with the runtime's OS permissions and must be as trusted as controller code.
Do not expose the registry or installer to untrusted users. Deploy with a
separately permissioned runtime before admitting less-trusted code.

## Remaining release gates

- Provide OS-level isolation, managed optional Bun installation and a safe
  package install/update/remove workflow before supporting arbitrary packages.
- Implement browser/device OAuth, expiry/refresh, cancellation and scoped
  credential updates for documented provider-authorized flows. API-key plugins
  are the only enabled authentication method today.
- Expand compatibility with OpenCode v1, Magpie extensions and v2. The current
  implementation does not implement a full OpenCode client or pi package
  compatibility; account-specific hooks beyond the listed subset are not
  guaranteed to run.
- Validate real authorized upstream providers and complete frontend regression
  tests. The bundled fixture is synthetic and does not contact an external API.
- Verify legacy Codex migration using a documented, authorized replacement,
  preserving channel identity and existing conversation/virtual references.
  Legacy Codex remains intact; there is no automatic token import or
  credential migration.

The PR remains a draft until these release gates are satisfied.
