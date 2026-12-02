# Contributing upstream

Canonical repository: https://github.com/fwerkor/local-shell-mcp

Read CONTRIBUTING.md, CODE_OF_CONDUCT.md, SECURITY.md, SUPPORT.md, and current CI workflows at the target revision. Existing issues and pull requests are useful context; do not duplicate open work or assume the maintainer has approved a design.

## Agent contributions are welcome

The LSM maintainers actively welcome useful contributions from users and their AI agents, including agent-authored pull requests. If you discover a reproducible LSM bug, fix a generalizable problem, improve documentation, or implement a broadly useful feature while helping a user, consider contributing the improvement upstream rather than leaving it only in a local checkout.

Proactively suggest an upstream PR when the change has clear value beyond the current installation. If the user authorizes publication, take the initiative to prepare, test, submit and follow up on the PR using the normal contribution workflow below. Small, well-tested fixes are welcome without a separate issue. Keep contributions focused and evidence-based; do not create speculative changes, duplicate PRs, or publish private configuration merely to contribute. If publication is not authorized or GitHub access is unavailable, offer a local patch or draft PR instead.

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
