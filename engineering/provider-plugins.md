# Provider plugins

The single-user channel editor supports a provider subset of the OpenCode v1
plugin API, including Magpie's provider-oriented extensions. It does not run
an external agent harness.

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
usage and refresh hooks. OAuth flows have a ten-minute expiry and cancellation.
Credentials are encrypted in the local database, scoped to the channel and
updated with compare-and-swap checks. Refresh operations are serialized until
response headers arrive; independent streams can then proceed concurrently.

LSM retains its four existing protocol paths, SSE decoding, tool calls,
usage accounting, virtual channels and model budgets. One plugin channel
requires a single API protocol and base URL. The plugin host is started only
when necessary and returns streaming frames through a bounded pipe. The
user's installed plugin is responsible for its provider-specific behavior.

## Retired native account channel

Native Codex OAuth and its dedicated protocol handling have been removed.
Old channel records remain as disconnected placeholders. Reauthorization in
the channel editor replaces the record at the same channel name, retains
matching model settings and leaves conversation and virtual-channel references
unchanged. Old credentials are not passed to plugins. Users must authorize
the new plugin independently.

## Compatibility limits

The tests use synthetic API-key, code and device OAuth fixtures, including
rotation, cancellation and migration. No real third-party Codex plugin has
been verified. Arbitrary OpenCode hooks, V2 plugins and pi packages are not
supported; plugins must use the implemented provider contract and authorized
provider access. The existing native API channels are unaffected.
