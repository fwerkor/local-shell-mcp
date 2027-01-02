"""The bundled manual uses the same discovery, loading and hosted scope as other Skills."""

from pathlib import Path

from local_shell_mcp.settings import get_settings
from local_shell_mcp.skill_ops import (
    list_installed_skills,
    load_installed_skill,
    read_installed_skill_file,
)

NAME = "local-shell-mcp_dev-manual"


def test_bundled_manual_available_without_installation(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_SHELL_MCP_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCAL_SHELL_MCP_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "global"))
    get_settings.cache_clear()
    try:
        record = next(r for r in list_installed_skills()["skills"] if r["name"] == NAME)
        assert record["source"] == "builtin"
        assert "Developer manual" in record["description"]
        loaded = load_installed_skill(NAME)
        assert "https://github.com/fwerkor/local-shell-mcp" in loaded["content"]
        assert "Never restart or stop a live LSM Controller" in loaded["content"]
        assert "without the user's explicit permission" in loaded["content"]
        assert "Diagnose with read-only checks first" in loaded["content"]
        assert "ask the user and wait for approval" in loaded["content"]
        assert len(loaded["related_files"]) == 5
        for path in loaded["related_files"]:
            assert path in loaded["content"]
            assert read_installed_skill_file(NAME, path)["content"]
        assert not (tmp_path / "config" / "skills").exists()
        # User-installed Skills retain precedence over the packaged fallback.
        override = tmp_path / ".agents" / "skills" / NAME
        override.mkdir(parents=True)
        (override / "SKILL.md").write_text("# User manual\n", encoding="utf-8")
        assert load_installed_skill(NAME)["source"] == "project"
        assert load_installed_skill(NAME)["content"] == "# User manual\n"
    finally:
        get_settings.cache_clear()


def test_standalone_release_includes_bundled_skills():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
    assert "--add-data src/local_shell_mcp/builtin_skills:local_shell_mcp/builtin_skills" in (
        workflow.read_text(encoding="utf-8")
    )
