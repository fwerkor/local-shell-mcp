# Extension development

Choose the smallest appropriate extension point. A Skill adds reusable instructions and references; an external MCP server adds tools; a Provider plugin adds model access/transport. Neither a Skill nor a Provider plugin should replace the LSM agent loop.

## Write an Agent Skill

Use the project `.agents/skills/<name>/`, the LSM-managed Skills directory reported by `skill_list`, or a global Agent Skills directory. The hosted interface also supports managed Skills. See `docs/guides/skills.md` for the precise search order and limits.

A minimal portable layout is:

```text
my-skill/
  SKILL.md
  references/
    checklist.md
```

```markdown
---
name: my-skill
description: Describe when a model should load this Skill and what it does.
---

# My Skill

Give actionable instructions, identify prerequisites and link to supporting
files only when needed.
```

Use a concise description for discoverability. Store long material in related files; no secrets or user-specific credentials. Verify with skill_list, skill_load and skill_read. The user can manage enablement and scope in hosted chat. A Skill cannot expand tool permissions.

## Provider plugins

LSM implements the provider-oriented subset of OpenCode v1 and Magpie extensions. The integration is a model channel: LSM retains its own agent loop, tools, conversation persistence and four native wire protocols. Prefer standard documented API channels when available; use plugins for supported provider-specific authentication, model catalogs and transport.

The following describes the Provider plugin implementation introduced by upstream PR #546. If working on an earlier checkout or release, verify that the implementation exists before following these instructions. See `engineering/provider-plugins.md` in the target revision for the current contract.

### Install and configure

In the hosted settings, open model channels, choose Add channel → OpenCode, then install a trusted plugin or select an existing one. Supported installation sources:

- npm package, optionally with a version, e.g. `@example/provider@1.0.0` (illustrative name).
- HTTPS Git repository, optionally with a ref.
- Absolute path to a local module file on the Controller (.js, .mjs, .ts, .mts or .cjs). Use this for iterative development; it is not a Worker path or a directory.

Continue to inspect the provider catalog, select the provider and authentication method, complete its prompts, authorize, and save a named channel. Model metadata and limits are imported; use Refresh models to update the catalog and Reauthorize when required. Install/update/remove are handled in the same dialog. Removal is blocked while a channel references the plugin; updates preserve plugin identity.

The registry is stored under `<state_dir>/provider-plugins/`. npm/Git packages are installed into separate versioned directories with dependency install scripts disabled. Docker bundles Bun; other installations use existing Bun or bootstrap the pinned runtime through npm if available. For development, `LOCAL_SHELL_MCP_PROVIDER_PLUGIN_BUN` can specify the runtime and `LOCAL_SHELL_MCP_PROVIDER_PLUGIN_MANIFEST` can point to a JSON mapping of plugin IDs to absolute module paths. Neither environment override is required for ordinary use.

### Write a minimal plugin

Save this as an absolute local module path such as `my-provider.mjs`. The endpoint and model below are placeholders; replace them with a documented API and its actual model metadata, or use a local mock server. Do not send real credentials to the example domain.

```js
export default async () => ({
  config: async (config) => {
    config.provider.example = {
      name: "Example",
      npm: "@ai-sdk/openai-compatible",
      api: "https://api.example.invalid/v1",
      models: {
        "example-model": {
          id: "wire-model-id",
          name: "Example model",
          limit: { context: 32768, output: 4096 },
        },
      },
    };
  },
  auth: {
    provider: "example",
    methods: [{ type: "api", label: "API key" }],
    async loader(getAuth) {
      const auth = await getAuth();
      return { apiKey: auth.key };
    },
  },
});
```

Install this module through the OpenCode channel dialog. The catalog key is the LSM model ID; the model's `id` is the upstream wire ID. Set context/output limits to actual provider limits, not estimates. The channel must have a consistent protocol and base URL across models.

### Supported hooks and authentication

| Hook / field | Contract |
| --- | --- |
| `config(config)` | Populate `config.provider[id]` with name, SDK identifier, base API URL and models. |
| `auth.provider`, `auth.methods` | Select provider and list API-key or OAuth authentication methods. |
| `methods[].prompts` | Ordered text/password/select prompts with conditional `when` or `condition`, and optional validation. |
| API method `authorize(answers)` | Optional key validation/exchange; return a success result with a key and optional metadata. |
| OAuth method `authorize(answers)` | Return HTTPS URL, instructions, method (`code` or `auto`) and callback. Callback returns success with access, refresh and expiry (milliseconds since epoch), or a supported key result. Use the vendor's documented authorized flow. |
| `auth.loader(getAuth, provider)` | Return request options such as baseURL, apiKey and optional fetch implementation. |
| `provider.models(provider, {auth})` | Optional dynamic model catalog. |
| `auth.refresh(auth, provider)` | Optional credential refresh; partial credential updates are merged and persisted by LSM. |
| `auth.usage(getAuth)` | Optional provider usage data. |

OAuth flows support user cancellation and expire after ten minutes. Credentials are encrypted in the local database, scoped to the channel and updated with compare-and-swap checks. An expired credential is refreshed through the implemented hook where available. Do not log answers or credentials. Existing native Codex account channels become disconnected placeholders; reauthorize with an authorized plugin at the same channel name to preserve matching model settings and conversation/virtual-channel references. Old credentials are not imported into plugins.

The adapter supports a subset, not every OpenCode hook, OpenCode v2 or pi package. Check `provider_plugins/__init__.py` for exact supported SDK/protocol mappings and `host.mjs` for hook signatures. No real third-party Codex plugin is certified by the synthetic test suite.

### Develop and debug

- `webui/provider_plugins/host.mjs`: JavaScript module loading, config/metadata, prompts, authorization, refresh and streaming fetch.
- `webui/provider_plugins/runtime.py`: Bun subprocess, bounded JSON-line protocol, transport and cleanup.
- `webui/provider_plugins/packages.py`: source validation, installation, registry, updates and runtime bootstrap.
- `webui/provider_plugins/accounts.py` and `flows.py`: credential persistence, refresh locking and cancellable authorization flows.
- `webui/provider_plugins/routes.py`: channel editor actions and model discovery.
- `webui/providers.py` and `provider_profiles.py`: existing transport integration and channel metadata.
- `ui/workspace/client/src/components/Nav/Settings/ProviderPluginDialog.tsx` and `ModelProviders.tsx`: configuration UI.
- `tests/fixtures/provider_plugins/acme.mjs`, `tests/test_provider_plugin_metadata.py`, `tests/test_webui_provider_profiles.py`: offline executable examples and regression tests.

Use a separate Controller state directory with synthetic credentials and a mock endpoint. Verify catalog inspection, prompt validation, authentication, discovery, actual streamed output, model ID mapping, usage, cancellation, refresh and errors as relevant. Run:

```sh
pytest -q tests/test_provider_plugin_metadata.py tests/test_webui_provider_profiles.py
```

For an authorized live smoke test, use only the intended provider's approved test account and document the limitations. Keep third-party packages pinned and review their code, dependencies and licenses. Publish independent plugins separately and contribute upstream when appropriate.

The JavaScript subprocess is not an OS sandbox; installed plugins execute with the Controller's OS permissions. Install only trusted code, do not expose secrets in logs, and do not circumvent service access or quota restrictions. A plugin's software license does not authorize access to the vendor service.

Useful upstream references: https://opencode.ai/docs/plugins/ · https://opencode.ai/docs/providers/ · https://github.com/magpie-community/plugins · https://usemagpie.ai/docs/plugins

## External MCP

Use the existing external MCP configuration and discovery surfaces to add tools without modifying LSM core. Consult the repository's MCP setup docs and current UI. Use the least privileges needed, validate the server and its tool definitions, and test with isolated data before making it available to agents.
