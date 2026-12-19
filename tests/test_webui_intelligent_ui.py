from local_shell_mcp.webui.intelligent_ui import INTELLIGENT_UI, chat_instructions


def test_chat_instructions_default_on_preserve_agent_and_respect_opt_out():
    assert chat_instructions("", {}) == INTELLIGENT_UI
    assert chat_instructions("Agent", {"intelligentUI": True}) == "Agent\n\n" + INTELLIGENT_UI
    assert chat_instructions("Agent", {"intelligentUI": False}) == "Agent"
    assert chat_instructions("", {"intelligentUI": False}) == ""


def test_prompt_uses_a_single_self_contained_html_fence():
    example = INTELLIGENT_UI.split("```lsmui ", 1)[1].split("```", 1)[0]
    assert "<input" in example and "<script>" in example and "</script>" in example
    assert "lsm.save" in INTELLIGENT_UI and "lsm.reply" in INTELLIGENT_UI
