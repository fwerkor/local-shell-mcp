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

Prefer documented standard API channels when suitable. For a service with an authorized plugin integration, use the OpenCode Provider contract supported by the installed LSM version. Useful upstream references:

- https://opencode.ai/docs/plugins/
- https://opencode.ai/docs/providers/
- https://github.com/magpie-community/plugins (review example code and licenses)
- https://usemagpie.ai/docs/plugins

Provider plugin support is evolving; it may not exist at older revisions. Inspect the current branch for `src/local_shell_mcp/webui/provider_plugins/`, its host/runtime, routes, tests/fixtures and `engineering/provider-plugins.md` if present. Do not assume full OpenCode/Magpie compatibility or that every authentication hook, package installer or quota API is supported. Follow the installed version's channel configuration workflow rather than inventing an LSM manifest or hardcoding credentials.

For a new plugin:
1. Confirm the vendor permits the intended integration and supports a suitable documented API or authentication flow. Use synthetic credentials and a mock endpoint during development.
2. Start from a minimal trusted Provider example matching the exact supported contract; expose model metadata and supported authentication/transport hooks. Keep vendor-specific logic within the plugin.
3. Preserve model identifiers, protocol, streaming responses, errors, cancellation and usage metadata. LSM should own tool execution and conversation state.
4. Verify metadata discovery, configuration, request/stream parsing, model refresh and errors with mock fixtures. Add an authorized live smoke test only if the user has approved it.
5. Pin dependencies, review transitive packages and any installation scripts, document licenses and limitations. Do not rely on a subprocess as an OS sandbox. Publish the plugin separately if appropriate; send improvements to its upstream rather than embedding a vendor-specific exception into LSM.

Do not use extracted browser/desktop credentials, spoofed client identity, or circumvent provider access or quota restrictions. A plugin's open-source license does not grant rights to the vendor service.

## External MCP

Use the existing external MCP configuration and discovery surfaces to add tools without modifying LSM core. Consult the repository's MCP setup docs and current UI. Use the least privileges needed, validate the server and its tool definitions, and test with isolated data before making it available to agents.
