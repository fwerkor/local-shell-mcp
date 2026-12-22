# Provider plugins

The single-user channel editor supports provider subsets of OpenCode V1
(including Magpie's provider extensions) and V2's Promise plugin API. It detects
a V2 definition by its default-exported `id` and `setup`, preferring V2 for
dual-version packages. It does not run an external agent harness.

## Installation and lifecycle

Choose OpenCode when adding a channel, install an npm package, HTTPS Git
repository or local JavaScript/TypeScript module, then select the provider and
authentication method. The package registry lives in the Controller state
directory. Packages are installed into independent versioned directories with
dependency install scripts disabled. Updates retain the plugin identity;
removal is blocked while a channel references the plugin. Unreferenced old
package directories are cleaned at Controller startup. An optional local
manifest remains available for development.

Docker includes Bun. A standalone installation uses an existing Bun or
installs the pinned Bun version using npm on first use. If neither runtime
nor npm is available, install Bun before using plugins.

Installing a plugin is an explicit choice to execute trusted code on the
single-user Controller. There is no separate approval role or plugin
administrator. Existing settings access controls still protect the settings
API from unauthenticated callers. The JavaScript process is not an OS sandbox.

## Runtime and authentication

The host implements provider metadata, ordered conditional prompts, API key
and plugin-declared OAuth code/automatic callback flows, loader, model discovery,
usage and refresh hooks. Saved plugin catalogs are refreshed on the same
ten-minute Controller schedule as ordinary channels, through the plugin
discover path rather than native `/models` requests. OAuth flows have a
ten-minute expiry and cancellation.
Credentials are encrypted in the local database, scoped to the channel and
updated with compare-and-swap checks. Refresh operations are serialized until
response headers arrive; independent streams can then proceed concurrently.

LSM retains its four existing protocol paths, SSE decoding, tool calls,
usage accounting, virtual channels and model budgets. One plugin channel
requires a single API protocol and base URL. The plugin host is started only
when necessary and returns streaming frames through a bounded pipe. The
user's installed plugin is responsible for its provider-specific behavior.

## V2 compatibility

`v2.mjs` adapts the documented Promise API to the common provider runtime.
Provider, model and integration transforms use replayable editors; model
overrides operate on copies of the provider source inventory. V2 key and
OAuth registrations, string/number/integer/boolean/multiselect forms,
conditional fields, defaults and refresh are converted to the existing
channel sign-in flow. Account-scoped discovery reruns setup with access
only to the selected connection. Plugin storage is namespaced by the
installed plugin ID and survives subprocess restarts and package updates.
Storage values are plugin-owned JSON, not the encrypted credential store.

The adapter supports model.request, http.request and http.response hooks
for native HTTP requests; the four supported protocol families retain LSM's
wire codecs. Provider/model headers and body overlays are supported.
A request hook may not change its saved base URL or origin. Unsupported
package drivers are rejected. On normal process unload setup cleanup runs;
cancellation kills the process if cleanup cannot finish promptly.

The public SDK contract was checked against the upstream source and the
published `@opencode/plugin@2.4.3` package. See
https://opencode.ai/docs/build/plugins/server/ for the upstream API.

## Retired native account channel

Native Codex OAuth and its dedicated protocol handling have been removed.
Old channel records remain as disconnected placeholders. Reauthorization in
the channel editor replaces the record at the same channel name, retains
matching model settings and leaves conversation and virtual-channel references
unchanged. Old credentials are not passed to plugins. Users must authorize
the new plugin independently.

## Model request failures

The host sends a fixed failure category, never the thrown message, request
body or validation paths. HTTP responses retain their normal status handling.
Network, timeout and subprocess transport failures use the existing model
retry budget and virtual channel cooldown. If a custom fetch hook throws
without a recognized transport code, a virtual channel may try another
eligible member in the same dispatch without a global cooldown. Validation,
configuration and protocol errors are not treated as transient. Once the
model has emitted an event, neither layer replays that turn.

## Compatibility limits

The tests use synthetic API-key, code and device OAuth fixtures, including
rotation, cancellation and migration. No real third-party Codex plugin has
been verified. The V2 fixture exercises both code and automatic OAuth flows, refresh,
persistent storage, dual exports, form validation, account-specific model
discovery and loopback HTTP streaming with request/response hooks. It was
also loaded through the published SDK. V1 authentication-only plugins can use a bounded text-model source from the
shared public models.dev cache, matched by the declared provider ID. Explicit
plugin model catalogs take precedence, and loader endpoint overrides still
apply. This fallback is not an account entitlement check; the provider may
reject models unavailable to the authorized account. V2 plugins must supply
their provider source definitions; the full OpenCode built-in catalog is not
emulated.
Effect plugins, command/external/env authentication methods, manual redirect
submission to an automatic callback, custom SDK/driver execution, WebSocket,
session/agent/tool hooks and pi packages are outside this provider subset.
The existing native API channels are unaffected.
