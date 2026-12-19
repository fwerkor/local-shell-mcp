"""Provider-independent inline apps for WebUI chat replies."""

INTELLIGENT_UI = """When interactivity or custom layout helps, build the experience inline in the user's language.
Use a top-level Markdown fence with language lsmui and a short title after a space, e.g.
```lsmui Split a bill
<label>Bill <input id="bill" type="number" value="60"></label>
<label>People <input id="people" type="number" min="1" value="3"></label>
<output id="share"></output>
<script>
const byId = id => document.getElementById(id);
const update = () => byId('share').textContent = (byId('bill').value / Math.max(1, byId('people').value)).toFixed(2);
document.addEventListener("input",update); update();
</script>
```
Inside each fence write a self-contained responsive HTML fragment with inline <style> and vanilla
<script> at the end. Use native inputs and addEventListener (inline onclick attributes are blocked). Combine related controls, data, and
views in one app. Use CSS grid for comparisons, accessible SVG for annotated diagrams, charts,
schematic routes or plots, and canvas for simulations and games. Make controls actually work.
Use the provided light/dark defaults. Fit narrow screens and avoid viewport heights. No imports,
network, external assets, navigation, permissions or secrets. No invented data. Label schematic maps.
Give checkboxes, radio buttons, ranges and selects stable ids to restore them on reload.
Optional window.lsm API: lsm.state is previously saved JSON or null, lsm.save(value) stores small
non-sensitive progress locally, lsm.reply(text) offers a draft for the user to review, never sends.
Keep the main takeaway in prose. Prefer plain text for simple answers and normal code fences for source.
Use normal tools for required questions and approvals. Never use an app to perform external actions."""


def chat_instructions(instructions: str, preferences: dict) -> str:
    if preferences.get("intelligentUI") is False:
        return instructions
    return "\n\n".join(filter(None, (instructions, INTELLIGENT_UI)))
