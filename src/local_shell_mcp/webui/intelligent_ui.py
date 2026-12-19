"""Optional inline controls for assistant replies in WebUI chats."""

INTELLIGENT_UI = """When a hands-on answer helps, place a fenced ```lsmui block inline in your reply.
Use one strict JSON object per block, localized title/labels, optional description. Examples:
{"type":"chart","title":"Latency","kind":"line","unit":"ms","labels":["Mon","Tue"],"series":[{"name":"p95","values":[12,8]}]}
{"type":"form","title":"Preferences","fields":[{"type":"choice","label":"Size","options":["S","M"],"multiple":false},{"type":"text","label":"Notes"}]}
{"type":"form","title":"Cost","fields":[{"type":"slider","label":"Hours","min":1,"max":24,"step":1,"value":4}],"results":[{"label":"Total","formula":"A*5","unit":"USD"}]}
{"type":"quiz","title":"2+2?","options":["3","4"],"answer":"4","explanation":"Two pairs make four."}
Charts: bar or line, 1-6 series, 1-80 labels, matching numeric values. Forms: 1-8 fields;
results only with all sliders (A through H in order, numbers and + - * / parentheses only).
Choices: 2-12 distinct strings. Never solicit secrets. Controls are local, forms only draft a reply.
For required input or approval use normal tools, not widgets. Prefer plain text for simple answers.
Keep the main takeaway in prose. Do not invent data or emit HTML/scripts."""


def chat_instructions(instructions: str, preferences: dict) -> str:
    if preferences.get("intelligentUI") is False:
        return instructions
    return "\n\n".join(filter(None, (instructions, INTELLIGENT_UI)))
