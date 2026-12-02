import subprocess
from pathlib import Path
from runpy import run_path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest

helper = run_path(str(Path(__file__).resolve().parents[1] / "scripts/check-release-version.py"))
require_unpublished = helper["require_unpublished"]
verify_tag = helper["verify_tag"]
source_version = helper["source_version"]
pin_tag = helper["pin_tag"]
require_pinned_tag = helper["require_pinned_tag"]


def test_source_version(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n')
    package = tmp_path / "src/local_shell_mcp"
    package.mkdir(parents=True)
    init = package / "__init__.py"
    init.write_text('__version__ = "1.2.3"\n')
    assert source_version(tmp_path) == "1.2.3"
    init.write_text('__version__ = "1.2.4"\n')
    with pytest.raises(ValueError, match="versions differ"):
        source_version(tmp_path)


@pytest.mark.parametrize("status", [200, 404, 401, 403, 429, 500])
def test_duplicate_release_guard(status, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    request = MagicMock()
    monkeypatch.setitem(require_unpublished.__globals__, "urlopen", request)
    if status != 200:
        request.side_effect = HTTPError("url", status, "error", {}, None)
    if status == 404:
        require_unpublished("v1.2.3")
    else:
        with pytest.raises(ValueError if status == 200 else HTTPError):
            require_unpublished("v1.2.3")


@pytest.mark.parametrize("output,allowed", [
    ("", True),
    ("abc\trefs/tags/v1.2.3\n", True),
    ("tagobj\trefs/tags/v1.2.3\nabc\trefs/tags/v1.2.3^{}\n", True),
    ("other\trefs/tags/v1.2.3\n", False),
    ("tagobj\trefs/tags/v1.2.3\nother\trefs/tags/v1.2.3^{}\n", False),
])
def test_existing_tag(output, allowed):
    with patch("subprocess.check_output", return_value=output):
        if allowed:
            verify_tag("v1.2.3", "abc")
        else:
            with pytest.raises(ValueError, match="another commit"):
                verify_tag("v1.2.3", "abc")


def test_pin_tag_survives_main_advancing(tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"

    def git(*args):
        return subprocess.check_output(["git", *args], text=True).strip()

    git("init", "--bare", str(remote))
    git("init", "-b", "main", str(work))
    monkeypatch.chdir(work)
    git("config", "user.email", "release-test@example.invalid")
    git("config", "user.name", "Release Test")
    git("remote", "add", "origin", str(remote))
    git("commit", "--allow-empty", "-m", "release")
    sha = git("rev-parse", "HEAD")
    git("push", "origin", "main")

    with pytest.raises(ValueError, match="missing"):
        require_pinned_tag("v1.2.3", sha)
    pin_tag("v1.2.3", sha)
    require_pinned_tag("v1.2.3", sha)

    git("commit", "--allow-empty", "-m", "next")
    next_sha = git("rev-parse", "HEAD")
    git("push", "origin", "main")
    pin_tag("v1.2.3", sha)  # Existing matching tag is safe to reuse.
    with pytest.raises(ValueError, match="another commit"):
        pin_tag("v1.2.3", next_sha)
    assert git("ls-remote", "origin", "refs/tags/v1.2.3").split()[0] == sha

    git("tag", "-a", "v1.2.4", "-m", "annotated", sha)
    git("push", "origin", "refs/tags/v1.2.4")
    pin_tag("v1.2.4", sha)
    require_pinned_tag("v1.2.4", sha)


def test_pin_tag_fails_on_push_error():
    with patch("subprocess.check_output", return_value=""), patch(
        "subprocess.run", side_effect=subprocess.CalledProcessError(1, "git push")
    ), pytest.raises(subprocess.CalledProcessError):
        pin_tag("v1.2.3", "abc")
