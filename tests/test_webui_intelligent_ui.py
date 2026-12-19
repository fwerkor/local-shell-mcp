import json

from local_shell_mcp.webui.intelligent_ui import INTELLIGENT_UI, chat_instructions


def test_chat_instructions_default_on_preserve_agent_and_respect_opt_out():
    assert chat_instructions("", {}) == INTELLIGENT_UI
    assert chat_instructions("Agent", {"intelligentUI": True}) == "Agent\n\n" + INTELLIGENT_UI
    assert chat_instructions("Agent", {"intelligentUI": False}) == "Agent"
    assert chat_instructions("", {"intelligentUI": False}) == ""


def test_prompt_examples_are_json():
    examples = [json.loads(line) for line in INTELLIGENT_UI.splitlines() if line.startswith("{")]
    assert {example["type"] for example in examples} == {"chart", "form", "quiz"}
