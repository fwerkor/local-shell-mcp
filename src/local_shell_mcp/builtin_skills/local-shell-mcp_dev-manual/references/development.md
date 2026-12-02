# Developing LSM

## Local development

Use a fresh clone or a clean worktree. See CONTRIBUTING.md and pyproject.toml for current Python requirements and extras.

```sh
git clone https://github.com/fwerkor/local-shell-mcp.git
cd local-shell-mcp
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev,docs,webui]'
ruff check .
pytest -q
```

On Windows activate the environment using the platform's shell syntax. Run narrower tests during iteration; use the current CI matrix and full suite before declaring broad compatibility. Prefer an existing development environment when available; do not install dependencies into a running production environment.

## Changes by layer

- MCP tools: inspect existing registration, input/output models, error handling and audit behavior. Maintain fixed, precise schemas; add tests for capability/policy denials and REST/remote parity where relevant. Update `tests/test_tool_surface.py` and tool reference documentation when the tool surface changes.
- Hosted agent: keep provider transport separate from tool execution, conversation persistence, permissions and scheduling. Test streaming, cancellation, tool calls, retries, token accounting and provider-specific format differences. Preserve existing message IDs and persisted configuration semantics.
- State: use the existing storage/repository and migration conventions. Test upgrade from previous schemas, repeated initialization, concurrent operations, and recovery. Keep retention and backup policy intact.
- Worker: preserve outbound-only connectivity, backward compatibility as defined by CI, capability filtering and platform-specific behavior. Test Linux/Windows/macOS paths as applicable, timeouts, cleanup and disconnects.
- UI: start in `ui/workspace/client/src` and shared client/data-provider packages. Inspect existing components and API contracts first. Keep settings persistent through the backend; update locale resources and tests for visible text. Check responsive layout and dark mode. Do not edit generated frontend assets as the source of truth.

The frontend workspace uses Bun; consult `ui/workspace/package.json` and CI for the exact commands. The current workspace provides `bun install --frozen-lockfile`, `bun run frontend`, `bun run typecheck`, and `bun run test:client`. Run from `ui/workspace`. The VS Code extension has its own npm build (`npm --prefix vscode-extension install`, `npm --prefix vscode-extension run compile`).

## Acceptance

- Focused regression tests with representative positive and negative cases.
- `ruff check .`, relevant pytest tests, then the applicable full CI jobs.
- `mkdocs build --strict` for documentation changes; review localization checks in `scripts/`.
- Check wheel, standalone, Docker and other release formats when adding runtime assets/dependencies. The Python package is built from `src/local_shell_mcp`; standalone builds have explicit data inclusion rules in `.github/workflows/release.yml`.
- Inspect `git diff --check` and the complete staged diff. Do not commit generated binaries, caches, secrets or unrelated changes.

Use `scripts/dev-mcp.sh`, `scripts/dev-http.sh`, `scripts/probe-mcp.py`, `scripts/test-rest.sh` and current CLI help for development smoke tests; read scripts before running them. Do not assume default ports or state locations are safe on a shared machine. Follow the release workflow in CONTRIBUTING.md only when acting as an authorized maintainer.
