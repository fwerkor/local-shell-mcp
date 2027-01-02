---
name: local-shell-mcp_dev-manual
description: Developer manual for Local-Shell-MCP (LSM). Load when diagnosing LSM itself, locating source code, fixing bugs, developing features, writing provider plugins or Skills, testing, deploying development builds, or contributing to fwerkor/local-shell-mcp.
---

# Local-Shell-MCP developer manual

LSM is an open-source machine-control MCP server and self-hosted agent harness. The canonical upstream is https://github.com/fwerkor/local-shell-mcp and its documentation is published at https://fwerkor.github.io/local-shell-mcp/ (verify the current README for changes).

Use this Skill to understand and improve LSM itself. It does not grant additional permissions or authorize changes to an installation. For an ordinary usage question, prefer existing tools and documentation rather than changing code.

**Never restart or stop a live LSM Controller or its service without the user's explicit permission.** This includes `systemctl restart`, `service restart`, and `remote_manage(action='reset')` used as a substitute. Troubleshooting, tool errors, source changes, or administrative access do not imply permission. Diagnose with read-only checks first; if a restart may be necessary, ask the user and wait for approval.

## Start here

1. Identify which component is affected: external MCP client, controller, hosted chat, remote Worker, frontend, provider, or packaging. Confirm the actual deployment version and target machine before making changes. Controller and Worker versions can differ.
2. Find a source checkout with the existing tools, or clone upstream into an authorized development workspace. Use the installed version/tag for reproductions and the current upstream default branch for contributions. Never assume the checkout is the running installation.
3. Inspect the actual implementation and existing tests. The path map below is a starting point, not a substitute for checking the target revision. Use the available Git and shell tools; for long builds use tracked jobs and check their results.
4. Reproduce the issue with minimal, sanitized inputs, trace it across component boundaries, make a focused change and add regression tests. For a new feature, identify the existing extension points before introducing new abstractions.
5. Run relevant tests and lint, inspect the diff, and report the evidence, limitations and deployment implications. Keep production untouched unless the user authorizes changes to it.

## Read only the reference needed

- `references/source-map.md` — repository layout, architecture, data flow, and where to start investigating.
- `references/debugging.md` — version identification, symptom-based diagnosis, safe reproduction, state and deployment precautions.
- `references/development.md` — local setup, feature changes, testing, UI, tools, configuration and release artifacts.
- `references/extensions.md` — write Skills, use external MCP tools, and develop Provider plugins against the supported contract.
- `references/contributing.md` — submit fixes and features to the upstream project; issues, forks, pull requests, CI and responsible disclosure.

Read with `skill_read` using the exact Skill name and reference path. The current source tree, tool definitions, README, CONTRIBUTING.md, SECURITY.md and CI workflows take precedence over this manual when details differ.

## Boundaries

Respect the user's current authorization, machine permissions and tool approvals. Do not disable authentication, approval, isolation, TLS or content filtering to make tests pass. Use disposable state and test credentials; never include tokens, private prompts, database contents or user paths in public issues, PRs, test fixtures or logs. Do not install untrusted executable plugins or reuse third-party subscription credentials outside authorized integrations. Do not restart, upgrade or migrate a live controller/Worker without authorization and a recovery plan. Never treat a restart as a routine troubleshooting step.
