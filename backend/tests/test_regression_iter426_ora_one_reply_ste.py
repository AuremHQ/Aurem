"""iter426 — ORA must answer long things in ONE shorter reply, written in
ASD-STE100-style short sentences, instead of splitting into two replies.

The rule lives in the always-loaded CORE persona layer ("TONE & FORMAT"),
so it applies to chat, execute and repo turns alike.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

RULE_MARKERS = ("ASD-STE100", "ONE reply", "Never split")


def _persona(prompt: str, extra: str = "") -> str:
    from services.orchestrator_persona import build_persona
    return build_persona(prompt, extra) if extra else build_persona(prompt)


@pytest.mark.parametrize("prompt", [
    "hi",                                   # conversational -> CORE only
    "fix the login bug in auth.py",         # execute layer
    "explain https://github.com/x/y",       # repo layer
])
def test_one_reply_ste_rule_is_in_every_persona_layer_combination(prompt):
    p = _persona(prompt)
    for m in RULE_MARKERS:
        assert m in p, f"{m!r} missing from the persona built for {prompt!r}"


def test_rule_is_in_the_core_layer_not_only_the_monolith():
    import services.orchestrator_persona as P
    for m in RULE_MARKERS:
        assert m in P._PERSONA_CORE
        assert m not in P._PERSONA_EXECUTE and m not in P._PERSONA_REPO


def test_rule_appears_exactly_once():
    from services.orchestrator_persona import AUREM_CTO_PERSONA
    assert AUREM_CTO_PERSONA.count("ASD-STE100") == 1


def test_rule_says_the_concrete_ste_limits():
    from services.orchestrator_persona import AUREM_CTO_PERSONA as P
    i = P.index("ASD-STE100")
    rule = P[i - 300:i + 600]
    assert "20 words" in rule
    assert "active voice" in rule
    assert "code" in rule.lower()          # code/paths/numbers stay exact


def test_rule_growth_is_bounded():
    """The persona is re-sent every iteration; the rule must stay small."""
    from services.orchestrator_persona import AUREM_CTO_PERSONA as P
    i = P.index("LENGTH")
    j = P.index("\n\n", i)
    assert (j - i) <= 650


def test_existing_tone_rules_are_kept():
    from services.orchestrator_persona import AUREM_CTO_PERSONA as P
    assert "Confident, terse, senior engineer. No emojis." in P
    assert "Never close with" in P
    assert "# TONE & FORMAT" in P


def test_tone_and_format_stays_in_core():
    import services.orchestrator_persona as P
    assert P._SECTION_LAYER["TONE & FORMAT"] == "core"
