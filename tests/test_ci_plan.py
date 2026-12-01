"""Tests for the required CI check's selection and fail-closed aggregation."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ci_plan", REPO / "scripts" / "ci_plan.py")
assert spec is not None and spec.loader is not None
ci_plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_plan)

ALL_JOBS = ci_plan.ALL_JOBS
CODE_JOBS = ci_plan.CODE_JOBS
CORE_JOBS = ci_plan.CORE_JOBS
aggregate_state = ci_plan.aggregate_state
changed_paths = ci_plan.changed_paths
jobs_for_paths = ci_plan.jobs_for_paths


class CIPlanTests(unittest.TestCase):
    def test_documentation_only(self):
        self.assertEqual(
            jobs_for_paths(["docs/guides/usage-patterns.md", "docs/assets/logo.svg", "mkdocs.yml"]),
            {"documentation"},
        )

    def test_core_changes(self):
        self.assertEqual(jobs_for_paths(["src/local_shell_mcp/main.py", "ui/package.json"]), CORE_JOBS)
        self.assertEqual(jobs_for_paths(["tests/test_main.py"]), CODE_JOBS)

    def test_npm_changes(self):
        self.assertEqual(jobs_for_paths(["npm/bin/local-shell-mcp.js"]), {"npm-launcher"})

    def test_mixed_changes_are_unioned(self):
        self.assertEqual(
            jobs_for_paths(["docs/index.md", "src/local_shell_mcp/main.py", "npm/package.json"]),
            CORE_JOBS | {"documentation", "npm-launcher"},
        )

    def test_full_ci_on_uncertain_or_shared_inputs(self):
        for path in (
            "README.md", "pyproject.toml", "hatch_build.py", "Dockerfile",
            ".github/workflows/ci.yml", "scripts/ci_plan.py", "scripts/check-doc-i18n.py",
            "vscode-extension/src/extension.ts", "dsh/index.js", "docs/unexpected.py",
            "new-component/data.json",
        ):
            with self.subTest(path=path):
                self.assertEqual(jobs_for_paths([path]), ALL_JOBS)
        self.assertEqual(jobs_for_paths(None), ALL_JOBS)
        self.assertEqual(jobs_for_paths([]), ALL_JOBS)

    @patch.object(ci_plan.subprocess, "run")
    def test_pr_diff_uses_base_and_checked_out_merge_and_disables_renames(self, run):
        run.return_value.stdout = b"docs/old page.md\0src/new.py\0"
        self.assertEqual(
            changed_paths("pull_request", {"pull_request": {"base": {"sha": "base"}}}, "merge"),
            ["docs/old page.md", "src/new.py"],
        )
        run.assert_called_once_with(
            ["git", "diff", "--no-renames", "--name-only", "-z", "base", "merge", "--"],
            check=True, capture_output=True,
        )

    @patch.object(ci_plan.subprocess, "run")
    def test_push_diff_and_fallbacks(self, run):
        run.return_value.stdout = b"docs/deleted.md\0"
        self.assertEqual(changed_paths("push", {"before": "old"}, "new"), ["docs/deleted.md"])
        run.assert_called_once_with(
            ["git", "diff", "--no-renames", "--name-only", "-z", "old", "new", "--"],
            check=True, capture_output=True,
        )
        run.reset_mock()
        self.assertIsNone(changed_paths("workflow_dispatch", {}, "new"))
        self.assertIsNone(changed_paths("push", {"before": "0" * 40}, "new"))
        run.assert_not_called()
        run.side_effect = subprocess.CalledProcessError(128, ["git", "diff"])
        self.assertIsNone(changed_paths("push", {"before": "missing"}, "new"))


    def test_real_git_rename_and_deletion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.check_output(["git", "-C", directory, *args], text=True).strip()

            git("init", "-q")
            git("config", "user.name", "CI Test")
            git("config", "user.email", "ci@example.invalid")
            (root / "docs").mkdir()
            (root / "docs/old page.md").write_text("text", encoding="utf-8")
            (root / "docs/deleted.md").write_text("deleted", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            (root / "src").mkdir()
            git("mv", "docs/old page.md", "src/new.py")
            git("rm", "docs/deleted.md")
            git("commit", "-qm", "move and delete")
            head = git("rev-parse", "HEAD")
            with patch.dict(os.environ, {"GIT_DIR": str(root / ".git"), "GIT_WORK_TREE": directory}):
                paths = changed_paths("push", {"before": base}, head)
            self.assertEqual(set(paths or []), {"docs/old page.md", "docs/deleted.md", "src/new.py"})
            self.assertEqual(jobs_for_paths(paths), CORE_JOBS | {"documentation"})


def results_for(selected):
    return {
        "changes": {"result": "success", "outputs": {"jobs": json.dumps(sorted(selected))}},
        **{name: {"result": "success" if name in selected else "skipped"} for name in ALL_JOBS},
    }


class CIAggregateTests(unittest.TestCase):
    def test_expected_skips_and_full_ci(self):
        for selected in ({"documentation"}, {"npm-launcher"}, CORE_JOBS, ALL_JOBS):
            self.assertEqual(aggregate_state(results_for(selected)), "success")

    def test_selected_job_must_succeed(self):
        for status in ("failure", "cancelled", "skipped"):
            needs = results_for({"documentation"})
            needs["documentation"]["result"] = status
            self.assertNotEqual(aggregate_state(needs), "success")

    def test_unselected_job_must_be_skipped(self):
        for status in ("failure", "cancelled", "success"):
            needs = results_for({"documentation"})
            needs["package"]["result"] = status
            self.assertNotEqual(aggregate_state(needs), "success")

    def test_missing_job_or_invalid_plan_blocks_merge(self):
        needs = results_for({"documentation"})
        del needs["package"]
        self.assertEqual(aggregate_state(needs), "incomplete")
        for plan in ("[]", "null", "invalid", '["unknown"]', '["documentation","documentation"]'):
            needs = results_for({"documentation"})
            needs["changes"]["outputs"]["jobs"] = plan
            self.assertEqual(aggregate_state(needs), "incomplete")
        for status in ("failure", "cancelled", "skipped"):
            needs = results_for({"documentation"})
            needs["changes"]["result"] = status
            self.assertEqual(aggregate_state(needs), "incomplete")



def test_workflow_job_selection_and_required_check():
    import yaml

    workflow = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert set(jobs) == ALL_JOBS | {"changes", "ci-summary-result", "ci-summary"}
    assert set(jobs["ci-summary-result"]["needs"]) == ALL_JOBS | {"changes"}
    for name in ALL_JOBS:
        assert jobs[name]["needs"] == "changes"
        assert jobs[name]["if"] == (
            "needs.changes.result == 'success' && "
            f"contains(fromJSON(needs.changes.outputs.jobs), '{name}')"
        )
    assert jobs["ci-summary"]["name"] == "CI / all matrix jobs passed"
    assert jobs["ci-summary"]["if"] == "always()"
    assert jobs["ci-summary-result"]["if"] == "always()"
