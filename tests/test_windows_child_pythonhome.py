"""Regression coverage for controller-owned PYTHONHOME on Windows."""

import sys

import pytest

from local_shell_mcp.shell_environment import filtered_subprocess_env


@pytest.fixture
def windows_virtualenv(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "prefix", r"C:\controller\.venv")
    monkeypatch.setattr(sys, "base_prefix", r"C:\runtimes\python312")


@pytest.mark.parametrize(
    "home",
    [r"C:\runtimes\python312", "c:/RUNTIMES/Python312/"],
)
def test_windows_child_does_not_inherit_controller_pythonhome(
    monkeypatch, windows_virtualenv, home
):
    monkeypatch.setenv("PYTHONHOME", home)
    monkeypatch.setenv("VISIBLE_TO_CHILD", "ok")

    env = filtered_subprocess_env([], [])

    assert "PYTHONHOME" not in env
    assert env["VISIBLE_TO_CHILD"] == "ok"
    # The controller itself must retain its original interpreter configuration.
    import os

    assert os.environ["PYTHONHOME"] == home


def test_windows_preserves_unrelated_pythonhome(monkeypatch, windows_virtualenv):
    monkeypatch.setenv("PYTHONHOME", r"C:\other-runtime")

    env = filtered_subprocess_env([], [])

    assert env["PYTHONHOME"] == r"C:\other-runtime"


def test_windows_non_virtualenv_preserves_pythonhome(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "prefix", r"C:\runtimes\python312")
    monkeypatch.setattr(sys, "base_prefix", r"C:\runtimes\python312")
    monkeypatch.setenv("PYTHONHOME", r"C:\runtimes\python312")

    env = filtered_subprocess_env([], [])

    assert env["PYTHONHOME"] == r"C:\runtimes\python312"


def test_posix_preserves_pythonhome(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "prefix", "/controller/.venv")
    monkeypatch.setattr(sys, "base_prefix", "/usr/local")
    monkeypatch.setenv("PYTHONHOME", "/usr/local")

    env = filtered_subprocess_env([], [])

    assert env["PYTHONHOME"] == "/usr/local"


def test_configured_blocklist_still_applies(monkeypatch, windows_virtualenv):
    monkeypatch.setenv("PYTHONHOME", r"C:\other-runtime")
    monkeypatch.setenv("BLOCK_THIS", "not-visible")

    env = filtered_subprocess_env(["PYTHONHOME", "BLOCK_THIS"], [])

    assert "PYTHONHOME" not in env
    assert "BLOCK_THIS" not in env
