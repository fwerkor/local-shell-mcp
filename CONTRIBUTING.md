# Contributing to local-shell-mcp

Thanks for improving `local-shell-mcp`. This project exposes powerful machine-control tools, so changes should be practical, testable, and conservative about safety boundaries.

## Contributions from AI agents

We welcome agent-authored pull requests, including fixes that AI agents discover while helping users troubleshoot or extend LSM. If a change addresses a reproducible issue or offers clear value to other users, we encourage the user and their agent to contribute it upstream. Small, focused fixes and documentation improvements are welcome without a separate issue.

Agent-authored contributions follow the same review and testing standards as other contributions. Respect the user's authorization to publish, protect private data and credentials, avoid speculative or duplicate PRs, and describe the actual validation performed.

## Development setup

```bash
git clone https://github.com/fwerkor/local-shell-mcp.git
cd local-shell-mcp
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev,docs]'
```

Useful checks:

```bash
ruff check .
pytest -q
mkdocs build --strict
npm --prefix vscode-extension install
npm --prefix vscode-extension run compile
```

## Contribution workflow

1. Open or find an issue before large changes.
2. Keep pull requests focused. Prefer small, reviewable commits.
3. Add or update tests for behavior changes.
4. Update documentation when tool names, configuration, security behavior, or setup steps change.
5. Run `secret_scan` or equivalent checks before pushing anything that may contain credentials.
6. Do not include generated build artifacts such as `site/`, caches, local credentials, or editor state.

## Code style

- Python code must pass `ruff check .`.
- Tests should be deterministic and avoid real external services unless explicitly marked or mocked.
- Public tool descriptions should be precise and operationally useful for AI clients.
- Security-sensitive changes should include tests that cover denied paths, redaction, authentication, timeout, or scoping behavior.

## Tool surface changes

When adding, removing, or renaming MCP tools:

- Update `tests/test_tool_surface.py`.
- Update documentation under `docs/reference/`.
- Consider ChatGPT connector compatibility and output schemas.
- Avoid exposing new host-control surfaces by default.

## Remote worker changes

Remote worker behavior should preserve outbound-only connectivity and near-parity with local tools. Add tests for command execution, file transfer, git operations, and capability filtering when relevant.

## Commit messages

Use concise imperative messages, for example:

```text
Add HTTP validation coverage
Fix remote worker file transfer cleanup
Document GitHub Pages deployment
```

## Pull request checklist

Before requesting review:

- [ ] `ruff check .` passes.
- [ ] `pytest -q` passes.
- [ ] `mkdocs build --strict` passes when documentation changes.
- [ ] VS Code extension compiles when extension files change.
- [ ] README/docs/config examples are updated when user-facing behavior changes.
- [ ] No secrets, credentials, local tunnel tokens, or generated artifacts are committed.

## CI job selection

CI runs on every pull request and push to main. The change plan in
`scripts/ci_plan.py` selects test groups from the changed paths:

- Documentation-only changes run the translation check and strict MkDocs build.
- Changes isolated to the npm launcher run its tests and package inspection.
- Core source/UI changes run the core test and packaging matrices; independent
  tmux, release-matrix, npm launcher, and VS Code checks are omitted.
- Test changes run all code checks. Mixed changes combine their requirements.
- CI, shared build/dependency files, or unrecognized paths run the complete
  suite. Manual CI dispatch also runs every job.

Keep the change plan and its tests up to date when introducing new workflows,
shared dependencies, or source locations. The required aggregate check accepts
only skips explicitly selected by the change plan.

## Release workflow (maintainers)

Merging a version bump into `main` (`pyproject.toml` or
`src/local_shell_mcp/__init__.py`) triggers the release workflow automatically.
The workflow reads the version from `pyproject.toml`, validates it against the
Python package version, and derives `vX.Y.Z` automatically. A push that touches
those files without changing the version is a no-op. **Actions → Release → Run
workflow** on `main` remains available for an explicit stable release and for
prerelease or custom release notes.
An existing GitHub Release blocks a fresh dispatch before any build or upload;
a tag without a release must point to the same source commit. Validation creates
the version tag before any builds, so later changes to main cannot affect the
release commit or trigger late tag-creation permission errors. Release runs are
serialized. The optional prerelease and release notes inputs remain available.

If a downstream publication fails, use **Re-run failed jobs** on the original
workflow run rather than dispatching again or rerunning all jobs. Do not move
release tags (including tags created before a failed build) or change the source
version just to retry a failed job.
