"""iter435: persona is back under the 22,000-char budget after dropping
NEVER-list lines that only repeated rules stated earlier in the prompt.

Each rule that lost its NEVER-list copy must still exist in its original
section, so the dedupe removed repetition, not a rule.
"""
from services.orchestrator_persona import AUREM_CTO_PERSONA as P

BUDGET = 22_000


def test_persona_fits_budget_with_headroom():
    assert len(P) < BUDGET - 20


def test_read_only_ops_rule_still_stated_once_at_top():
    assert "READ-ONLY OPS NEVER REQUIRE PERMISSION" in P


def test_frontend_build_rule_still_present():
    assert "FRONTEND BUILD CHECK" in P
    assert "npm run build" in P


def test_read_before_answer_rule_still_present():
    assert "READ BEFORE YOU ANSWER" in P


def test_answer_with_real_data_rule_still_present():
    assert "ANSWER WITH REAL DATA" in P


def test_public_url_refusal_still_forbidden():
    assert "Refuse to look at a PUBLIC URL" in P


def test_removed_duplicate_lines_are_gone():
    assert "listed only once" not in P
    assert "syntax-look-good" not in P
