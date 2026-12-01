#!/usr/bin/env python3
"""Select CI jobs from a conservative, path-based change plan."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

CODE_JOBS = frozenset({
    "static", "human-ui", "human-ui-e2e", "coverage", "python-tests",
    "worker-legacy-python", "endpoint-smoke", "package", "standalone-binary",
    "bundled-tmux", "docker", "compose", "binary-release-matrix",
    "vscode-extension", "npm-launcher", "dsh-npm-plugin",
})
ALL_JOBS = CODE_JOBS | {"documentation"}
# These jobs test independent build inputs, not the controller/UI implementation.
CORE_JOBS = CODE_JOBS - {"bundled-tmux", "binary-release-matrix", "npm-launcher", "vscode-extension"}
DOC_SUFFIXES = {".md", ".png", ".svg", ".css", ".jpg", ".jpeg", ".webp", ".gif", ".ico"}


def jobs_for_paths(paths: list[str] | None) -> frozenset[str]:
    if not paths:
        return ALL_JOBS
    jobs: set[str] = set()
    for path in paths:
        if path == "mkdocs.yml" or (
            path.startswith("docs/") and Path(path).suffix.lower() in DOC_SUFFIXES
        ):
            jobs.add("documentation")
        elif path.startswith(("src/", "ui/", "tests/")):
            jobs.update(CORE_JOBS if not path.startswith("tests/") else CODE_JOBS)
        elif path.startswith("npm/") and Path(path).suffix in {".js", ".mjs", ".cjs", ".json", ".md"}:
            jobs.add("npm-launcher")
        else:
            # Build/config/dependency/CI changes and unknown paths fail open to
            # full testing; root README is package metadata, not just docs.
            return ALL_JOBS
    return frozenset(jobs)


def changed_paths(event_name: str, event: dict, head: str) -> list[str] | None:
    if event_name == "pull_request":
        base = event["pull_request"]["base"]["sha"]
    elif event_name == "push":
        base = event["before"]
    else:
        return None
    if not base or not head or set(base) == {"0"}:
        return None
    # Compare the actual checked-out merge tree on PRs and before/after on
    # pushes. Treat renames as deletion + addition and preserve unusual names.
    try:
        result = subprocess.run(
            ["git", "diff", "--no-renames", "--name-only", "-z", base, head, "--"],
            check=True, capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Unable to determine changed paths; using full CI: {exc}", file=sys.stderr)
        return None
    return [os.fsdecode(path) for path in result.stdout.split(b"\0") if path]


def aggregate_state(needs: dict) -> str:
    plan = needs.get("changes", {})
    if plan.get("result") != "success":
        return "incomplete"
    try:
        selected = json.loads(plan["outputs"]["jobs"])
        if not isinstance(selected, list) or not selected or not all(isinstance(j, str) for j in selected):
            return "incomplete"
        expected = set(selected)
        if len(expected) != len(selected) or not expected <= ALL_JOBS:
            return "incomplete"
    except (KeyError, TypeError, ValueError):
        return "incomplete"
    results = {name: info.get("result") for name, info in needs.items() if name != "changes"}
    if "failure" in results.values():
        return "failure"
    if set(results) != ALL_JOBS:
        return "incomplete"
    for name, result in results.items():
        if result != ("success" if name in expected else "skipped"):
            return "incomplete"
    return "success"


def main() -> None:
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        if sys.argv[1] == "plan":
            try:
                event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
                paths = changed_paths(os.environ["GITHUB_EVENT_NAME"], event, os.environ["GITHUB_SHA"])
            except (KeyError, OSError, ValueError) as exc:
                print(f"Unable to read change event; using full CI: {exc}", file=sys.stderr)
                paths = None
            selected = sorted(jobs_for_paths(paths))
            print("Selected CI jobs:", ", ".join(selected))
            output.write(f"jobs={json.dumps(selected, separators=(',', ':'))}\n")
        elif sys.argv[1] == "verify":
            needs = json.loads(os.environ["NEEDS_JSON"])
            state = aggregate_state(needs)
            print(f"Aggregate CI state: {state}")
            for name, info in needs.items():
                print(f"  {name}: {info.get('result')}")
            output.write(f"state={state}\n")
        else:
            raise SystemExit("Expected plan or verify")


if __name__ == "__main__":
    main()
