# Contributing upstream

Canonical repository: https://github.com/fwerkor/local-shell-mcp

Read CONTRIBUTING.md, CODE_OF_CONDUCT.md, SECURITY.md, SUPPORT.md, and current CI workflows at the target revision. Existing issues and pull requests are useful context; do not duplicate open work or assume the maintainer has approved a design.

## From local change to PR

1. Find or open a relevant issue for larger changes. Describe the problem and intended scope; obtain user approval before posting publicly if not already authorized.
2. Create a topic branch from current upstream main (use a fork if you lack push access). Preserve unrelated work and do not force-push another contributor's branch.
3. Make focused, reviewable commits with concise imperative messages; include regression tests and update user-facing docs/config examples as needed.
4. Run the relevant test/lint/build commands; record exact commands, results and platforms. Use synthetic fixtures; scan the staged diff for secrets and personal data. Do not publish private logs or credentials.
5. Push to your authorized branch and open a pull request against upstream main. Include a problem statement, root cause, change summary, tests and limitations, compatibility or migration considerations, and a linked issue when applicable. Do not claim a test passed unless actually observed.
6. Watch CI and review feedback, fix failures on the same topic branch, and resolve conflicts without discarding others' changes. Do not bypass required checks, alter branch protections, publish releases, or merge without the maintainer's authorization.

For a bug report, provide the LSM version, platform, install type, affected component, minimal steps, expected/actual behavior and redacted evidence. For security-sensitive findings, follow SECURITY.md and use its private reporting channel instead of public reproduction details.

For plugin-specific changes in community-owned projects, contribute to that plugin's upstream and link the compatibility issue to LSM when necessary. Follow each repository's contribution and license requirements.

Use existing Git/GitHub tools when available and authorized; otherwise prepare a patch or draft issue/PR for the user. Never assume the person running LSM owns the upstream repository.
