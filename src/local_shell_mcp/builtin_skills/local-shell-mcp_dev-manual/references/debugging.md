# Diagnose and repair LSM

## Establish facts

Identify the controller and Worker versions, platform, install type (source, Python package, standalone executable, npm launcher, container), enabled features, selected channel/protocol, and affected client. The user may be running a release while a different checkout is on disk. Inspect the service's configured invocation and logs with authorized tools. Start with the current README, deployment guide and CLI help rather than inventing flags.

For a source checkout, useful read-only commands include:

```sh
git status --short
git rev-parse HEAD
git describe --tags --always
git remote -v
```

Redact credentials from remote URLs before sharing output. On the actual controller, inspect its reported version and packaging metadata (`python -m pip show local-shell-mcp` is useful for Python installations). Verify container image tags/digests if applicable. Do not dump process environments or secret-bearing configuration.

## Symptom to evidence

| Symptom | Investigate |
| --- | --- |
| MCP tool missing / malformed result | Registration in tools.py, settings gates, schema and REST parity; compare actual tool listing to tool-surface tests. |
| Worker offline / command timeout | Controller and Worker logs, version compatibility, heartbeat timing and connection lifecycle; distinguish transport failure, unavailable capability, process failure and a still-running job. Do not retry a non-idempotent request blindly. |
| OAuth / HTTP error | Sanitized HTTP status, error category, endpoint and client expectations; auth and OAuth validation, redirect/resource configuration, clock and token expiry; use a disposable account or mocked flow. |
| Chat streaming / missing answer / duplicated message | Provider protocol, normalized events, disconnect/retry, generation state, client reducers and persistence; reproduce with deterministic mock events. |
| Compression or context errors | Provider-reported token usage vs estimated history, effective context/output limits, compaction request and response, reasoning/finish reason and recovery state. Test boundary cases with realistic mock responses. |
| Models not listed / channel error | Selected profile, model discovery, catalog and wire identifiers, configured API protocol and sanitized provider error; verify against current authorized provider documentation. |
| Provider plugin cannot install, authorize or stream | Verify the Controller source path/package, Bun availability, installed plugin registry, supported hook and SDK contract, channel authorization status and sanitized normalized provider error. Use the offline plugin fixture and isolated state; see extensions.md. |
| UI stale, blank or incorrect layout | Actual deployed frontend build, browser console/network (redact payloads), API response, React state and responsive layout; test light/dark and relevant locales. |
| State growth / recovery | SQLite database and WAL sizes, documented retention and migration policy, storage code and generation event retention. Reproduce on disposable copies, not live state. |
| Package works in source but not release | Wheel contents, standalone data collection, Docker copy rules, launcher, platform matrix, optional dependencies and installation smoke tests. |

## Reproduction and fix

Create a separate development checkout/worktree and isolated workspace/state directory. Use mock servers, synthetic data and a temporary database; do not connect development tests to the user's live credentials or controller. Preserve failing evidence before retrying. Trace the smallest failing path, add a test that fails before the fix, fix the cause and rerun the test. Cover nearby boundary conditions and race behavior when applicable. Avoid arbitrary sleeps, overly broad exception suppression and unrelated refactoring.

For a live incident, propose the least invasive workaround first. Before an approved service restart, migration or upgrade, document the exact target, back up state using a supported procedure, consider active jobs/conversations and establish a rollback path. Do not delete SQLite WAL files, reset state, weaken policy, or perform unverified direct database edits. Validate recovery and report what was actually observed, including untested environments.
