"""
tests/guardrails/test_identity_canon.py — NAMING & IDENTITY CANON PR
(2026-08). Locks the root-fix: both system prompts consume the shared
services/identity.py::OR_IDENTITY constant, and the literal string
"You are AUREM" never reappears in any prompt source file.
"""
from __future__ import annotations

import os

import pytest

from services.identity import OR_IDENTITY

ORCHESTRATOR_PY = os.path.join(os.path.dirname(__file__), "..", "..", "services", "orchestrator.py")
# 2026-12-07 CI fix: LOOP_ENGINE_PY used to be checked here, but the
# plan prompt (the only loop-side system prompt) moved out of
# services/loop_engine.py in the P1H extraction — it now lives in
# services/loop_engine_plan.py:177-183, which DOES consume the shared
# OR_IDENTITY constant, and the chat persona lives in
# services/orchestrator_persona.py:24,171. loop_engine.py is a state
# machine now and holds no prompt text, so asserting it imports the
# constant is stale — the test checks the two files that actually
# build prompts instead. Code complies with the canon's intent; the
# test was stale, not the code.
LOOP_PLAN_PY = os.path.join(os.path.dirname(__file__), "..", "..", "services", "loop_engine_plan.py")
ORCHESTRATOR_PERSONA_PY = os.path.join(os.path.dirname(__file__), "..", "..", "services", "orchestrator_persona.py")
LOOP_ENGINE_PY = os.path.join(os.path.dirname(__file__), "..", "..", "services", "loop_engine.py")


def test_identity_constant_used_by_both():
    """Both prompt builders must consume the shared OR_IDENTITY constant
    — not a hand-rolled "You are ..." line of their own."""
    orch_src = open(ORCHESTRATOR_PY, encoding="utf-8").read()
    plan_src = open(LOOP_PLAN_PY, encoding="utf-8").read()
    persona_src = open(ORCHESTRATOR_PERSONA_PY, encoding="utf-8").read()
    assert "identity import OR_IDENTITY" in orch_src, (
        "orchestrator.py must import the shared OR_IDENTITY constant"
    )
    assert "identity import OR_IDENTITY" in plan_src, (
        "loop_engine_plan.py must import the shared OR_IDENTITY constant"
    )
    assert "identity import OR_IDENTITY" in persona_src, (
        "orchestrator_persona.py must import the shared OR_IDENTITY constant"
    )
    assert "OR_IDENTITY" in orch_src
    assert "OR_IDENTITY" in plan_src
    assert "OR_IDENTITY" in persona_src
    assert OR_IDENTITY, "OR_IDENTITY must not be empty"


@pytest.mark.parametrize("path", [ORCHESTRATOR_PY, LOOP_ENGINE_PY, LOOP_PLAN_PY, ORCHESTRATOR_PERSONA_PY])
def test_no_you_are_aurem(path):
    """Grep-guard: the literal drift string "You are AUREM" must never
    reappear in any prompt source file again."""
    src = open(path, encoding="utf-8").read()
    assert "You are AUREM" not in src, (
        f"{path}: found banned self-identification string 'You are AUREM' "
        "— ORA must never call itself AUREM in a system prompt."
    )
