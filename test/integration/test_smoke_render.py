"""The image's own smoke test has to render the model config the way the runner does."""

from __future__ import annotations

import re
from pathlib import Path

from app.guest import agent as guest_agent

ROOT = Path(__file__).resolve().parents[2]
SMOKE = ROOT / "deploy" / "guest" / "guest" / "armarium-agent-smoke.sh"
TEMPLATE = ROOT / "agent-config" / "models.json.in"


def test_every_hole_in_the_template_is_one_the_runner_fills():
    """Add a placeholder to the template without teaching `render_models` about it and this fails."""
    holes = set(re.findall(r"@ARMARIUM_[A-Z0-9_]+@", TEMPLATE.read_text(encoding="utf-8")))
    assert holes == set(guest_agent.PLACEHOLDERS), (
        f"the template asks for {sorted(holes)} and the runner fills {sorted(guest_agent.PLACEHOLDERS)}"
    )
    assert guest_agent.KEY_PLACEHOLDER not in holes, (
        "the key is expanded by pi, never by us — it must not appear as a hole anything fills"
    )


def test_the_smoke_script_renders_through_the_runner_and_checks_what_it_wrote():
    """Not a style rule: the hand-rolled `sed` is what produced a config `pi` could not read."""
    script = SMOKE.read_text(encoding="utf-8")
    assert "models.json.in" in script, "the smoke test no longer renders a model config at all"
    assert "from app.guest import agent" in script, (
        "the smoke test must render through app.guest.agent, the module that owns the placeholders"
    )
    assert "agent.PLACEHOLDERS" in script, "it must check every hole, not the two it happens to know"
    assert "json.loads" in script, (
        "pi's own error for an unparseable config is 'No models available' — the script has to name the "
        "real problem before pi gets the chance to misdescribe it"
    )
    assert 'sed -e "s|@ARMARIUM' not in script, (
        "a second renderer of models.json.in is how this file's reason for existing disappeared"
    )
    assert guest_agent.KEY_PLACEHOLDER in script, (
        "the key stays a literal pi expands: substituting it would put the secret in a file the agent reads"
    )
