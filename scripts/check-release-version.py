#!/usr/bin/env python3
"""Resolve the source version and pin an unpublished release to its commit."""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import tomllib
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


def require_unpublished(tag: str) -> None:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    repo = os.environ["GITHUB_REPOSITORY"]
    request = Request(
        f"{api}/repos/{repo}/releases/tags/{quote(tag, safe='')}",
        headers={
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "release-workflow",
        },
    )
    try:
        with urlopen(request, timeout=30):
            pass
    except HTTPError as exc:
        if exc.code == 404:
            return
        raise
    raise ValueError(
        f"A GitHub Release already exists for {tag}. "
        "For a partial publication, re-run failed jobs in the original workflow run."
    )


def source_version(root: Path) -> str:
    with (root / "pyproject.toml").open("rb") as source:
        version = tomllib.load(source)["project"]["version"]
    if not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+([-+][0-9A-Za-z.-]+)?", version):
        raise ValueError(f"Invalid release version: {version!r}")
    init_namespace: dict = {}
    exec((root / "src/local_shell_mcp/__init__.py").read_text(encoding="utf-8"), init_namespace)
    if init_namespace["__version__"] != version:
        raise ValueError("pyproject.toml and src/local_shell_mcp/__init__.py versions differ")
    return version


def verify_tag(tag: str, sha: str) -> bool:
    # ls-remote returns the peeled commit for annotated tags, and the direct
    # object for lightweight tags. A transport failure must not mean absence.
    ref = f"refs/tags/{tag}"
    output = subprocess.check_output(
        ["git", "ls-remote", "origin", ref, f"{ref}^{{}}"], text=True
    )
    refs = dict(line.split("\t", 1)[::-1] for line in output.splitlines())
    existing = refs.get(f"{ref}^{{}}", refs.get(ref))
    if existing is not None and existing != sha:
        raise ValueError(f"Existing {tag} tag points to another commit: {existing}")
    return existing is not None


def pin_tag(tag: str, sha: str) -> None:
    if not verify_tag(tag, sha):
        # Push the exact commit, never HEAD or a moving branch. Do not force
        # the ref: a concurrent tag creation must not overwrite another tag.
        subprocess.run(
            ["git", "push", "--no-follow-tags", "origin", f"{sha}:refs/tags/{tag}"],
            check=True,
        )
    require_pinned_tag(tag, sha)


def require_pinned_tag(tag: str, sha: str) -> None:
    if not verify_tag(tag, sha):
        raise ValueError(f"Release tag {tag} is missing; refusing to publish")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-pinned-tag", action="store_true")
    args = parser.parse_args()
    version = source_version(Path(__file__).resolve().parents[1])
    tag = f"v{version}"
    sha = os.environ["GITHUB_SHA"]
    if args.verify_pinned_tag:
        require_pinned_tag(tag, sha)
        return
    require_unpublished(tag)
    # Previous versions of the workflow also accepted tags without a v prefix.
    require_unpublished(version)
    verify_tag(version, sha)
    pin_tag(tag, sha)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"version={version}\ntag={tag}\n")
        output.write(f"prerelease={os.environ.get('RELEASE_PRERELEASE', 'false') or 'false'}\n")
        output.write(f"release_notes={os.environ.get('RELEASE_NOTES', '')}\n")
    print(f"Releasing {tag} from {os.environ['GITHUB_SHA']}")


if __name__ == "__main__":
    main()
