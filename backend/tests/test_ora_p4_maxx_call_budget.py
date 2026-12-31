"""ORA speed plan, Phase 4: Maxx call budget.

Flag LOOP_MAXX_BUDGET (default OFF). OFF = today's Maxx (full 3-member
Council, unchanged). ON, Maxx + code_fix + first attempt:
  * ONE draft call;
  * the review (2 more drafts + CEO judge) runs only when the draft FAILS
    the existing quality gate (empty / syntax-invalid / below the CEO score
    floor) or the file is HIGH-RISK;
  * hard cap of 4 LLM calls for one file, CEO rescue included;
  * the quality gates themselves (syntax verify, score floor) are untouched.

The LLM is stubbed at core.parliament.llm_call._llm_call_protected (same
seam as test_parliament_single_model.py). Production code is not stubbed.
"""
import asyncio
import importlib
import pathlib
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from core.parliament import maxx_budget

GOOD = (
    "import os\nfrom pathlib import Path\n\n"
    "class FixedThing:\n    def run(self):\n"
    "        return {\n            'key': 'value',\n"
    "            'other': 'x',\n"
    "        }\n"
)
BAD = "def broken(:\n    pass\n"
LOW = "x = 1\n"   # valid syntax, score 0.2: usable but below the CEO floor


def _parl(monkeypatch, script, *, flag="1"):
    """Fresh Parliament. `script(i, kwargs)` returns the content for the
    i-th LLM call (0-based) or a (content, err) tuple."""
    if flag is None:
        monkeypatch.delenv("LOOP_MAXX_BUDGET", raising=False)
    else:
        monkeypatch.setenv("LOOP_MAXX_BUDGET", flag)
    from core import parliament as parl_mod
    importlib.reload(parl_mod)
    calls = []

    async def fake(**kwargs):
        i = len(calls)
        calls.append(kwargs)
        out = script(i, kwargs)
        if isinstance(out, tuple):
            return (out[0], 10.0, out[1])
        return (out, 10.0, None)

    monkeypatch.setattr(parl_mod.llm_call, "_llm_call_protected", fake)
    return parl_mod.Parliament(db=None), calls


def _run(parl, **ctx):
    base = {"task_type": "code_fix", "file_path": "services/widget.py",
            "user_id": "u", "single_model": "maxx_budget"}
    base.update(ctx)
    return asyncio.run(parl.run(task="fix widget", context=base))


# ── policy (pure) ───────────────────────────────────────────────────
@pytest.mark.parametrize("val,expected", [
    ("1", True), ("true", True), ("TRUE", True), (" 1 ", True),
    ("0", False), ("", False), ("yes", False), ("on", False),
])
def test_flag_parsing(monkeypatch, val, expected):
    monkeypatch.setenv("LOOP_MAXX_BUDGET", val)
    assert maxx_budget.is_enabled() is expected


def test_flag_default_off(monkeypatch):
    monkeypatch.delenv("LOOP_MAXX_BUDGET", raising=False)
    assert maxx_budget.is_enabled() is False


def test_applies_only_to_maxx_code_fix_first_attempt(monkeypatch):
    monkeypatch.setenv("LOOP_MAXX_BUDGET", "1")
    ok = {"mode": "maxx", "task_type": "code_fix", "attempt": 1}
    assert maxx_budget.should_use_maxx_budget(**ok) is True
    assert maxx_budget.should_use_maxx_budget(**{**ok, "mode": "MAXX"}) is True
    for bad in ({"mode": "swift"}, {"mode": "pro"}, {"mode": None}, {"mode": ""},
                {"task_type": "analysis"}, {"task_type": None}, {"attempt": 2},
                {"attempt": 0}):
        assert maxx_budget.should_use_maxx_budget(**{**ok, **bad}) is False


def test_policy_is_off_when_flag_off(monkeypatch):
    monkeypatch.delenv("LOOP_MAXX_BUDGET", raising=False)
    assert maxx_budget.should_use_maxx_budget(
        mode="maxx", task_type="code_fix", attempt=1) is False


@pytest.mark.parametrize("path", [
    "backend/routers/auth.py", "backend/services/stripe_webhook.py",
    "backend/services/billing/payments.py", ".github/workflows/ci.yml",
    "backend/scripts/migrations/0032_x.py", "backend/services/secrets_store.py",
    ".env.production", "Dockerfile", "backend/core/permissions.py",
    "BACKEND\\ROUTERS\\AUTH.PY", "deploy/Caddyfile", "backend/services/jwt_utils.py",
])
def test_high_risk_paths(path):
    assert maxx_budget.is_high_risk_path(path) is True


@pytest.mark.parametrize("path", [
    "services/widget.py", "frontend/src/components/Button.jsx",
    "README.md", "backend/services/author_bio.py", "", None,
])
def test_low_risk_paths(path):
    assert maxx_budget.is_high_risk_path(path) is False


def test_review_reason_table():
    f = "services/widget.py"
    assert maxx_budget.review_reason(GOOD, file_path=f, score=0.9) is None
    assert maxx_budget.review_reason("", file_path=f, score=0.0) == "empty"
    assert maxx_budget.review_reason("   \n", file_path=f, score=0.0) == "empty"
    assert maxx_budget.review_reason(BAD, file_path=f, score=0.9) == "syntax_invalid"
    assert maxx_budget.review_reason(GOOD, file_path=f, score=0.1) == "below_floor"
    assert maxx_budget.review_reason(GOOD, file_path="backend/routers/auth.py",
                                     score=0.99) == "high_risk"
    assert maxx_budget.review_reason(None, file_path=f, score=0.9) == "empty"


# ── Parliament: flag OFF keeps today's Maxx ─────────────────────────
def test_flag_off_maxx_still_runs_full_council(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD, flag=None)
    d = _run(parl)
    assert d["status"] == "success"
    assert len(calls) == 3
    assert "llm_calls" not in d


def test_routing_hands_the_budget_marker_only_for_first_attempt_maxx_code_fix(monkeypatch):
    from core.parliament.routing import MAXX_BUDGET
    from core.parliament.routing import should_use_single_model as gate
    monkeypatch.setenv("LOOP_MAXX_BUDGET", "1")
    assert gate(mode="maxx", task_type="code_fix", attempt=1) == MAXX_BUDGET
    assert gate(mode="MAXX", task_type="code_fix") == MAXX_BUDGET
    assert gate(mode="maxx", task_type="code_fix", attempt=2) is False
    assert gate(mode="maxx", task_type="analysis") is False
    assert gate(mode=None, task_type="code_fix") is False
    assert gate(mode="", task_type="code_fix") is False
    assert gate(mode="swift", task_type="code_fix") is True      # unchanged
    assert gate(mode="pro", task_type="code_fix") is True        # unchanged
    monkeypatch.delenv("LOOP_MAXX_BUDGET", raising=False)
    assert gate(mode="maxx", task_type="code_fix") is False      # flag OFF = today


@pytest.mark.parametrize("slot", [False, None, True, "other", ""])
def test_other_single_model_values_never_trigger_the_budget(monkeypatch, slot):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD)
    d = _run(parl, single_model=slot)
    assert d.get("maxx_budget") is not True
    assert len(calls) in (1, 3)       # True = swift/pro single call; others = Council


def test_a_stray_context_value_cannot_switch_the_budget_on(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD, flag=None)
    d = _run(parl, maxx_budget=True)          # flag OFF: ignored
    assert len(calls) == 3 and "llm_calls" not in d


# ── Parliament: flag ON ─────────────────────────────────────────────
def test_clean_low_risk_draft_costs_exactly_one_call(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD)
    d = _run(parl)
    assert d["status"] == "success"
    assert d["output"] == GOOD.strip()
    assert len(calls) == 1
    assert d["llm_calls"] == 1 and d["review"] == "skipped"
    assert d["maxx_budget"] is True


def test_high_risk_file_gets_a_review_within_budget(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD)
    d = _run(parl, file_path="backend/routers/auth.py")
    assert d["status"] == "success"
    assert 2 <= len(calls) <= maxx_budget.MAX_CALLS
    assert d["llm_calls"] == len(calls)
    assert d["review"] == "high_risk"


def test_failed_draft_is_replaced_by_a_reviewed_good_candidate(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: BAD if i == 0 else GOOD)
    d = _run(parl)
    assert d["status"] == "success"
    assert d["output"] == GOOD.strip()
    assert d["review"] == "syntax_invalid"
    assert len(calls) <= maxx_budget.MAX_CALLS


def test_empty_draft_is_reviewed(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: "" if i == 0 else GOOD)
    d = _run(parl)
    assert d["status"] == "success" and d["review"] == "empty"
    assert len(calls) <= maxx_budget.MAX_CALLS


def test_draft_llm_error_is_reviewed_not_shipped(monkeypatch):
    parl, calls = _parl(
        monkeypatch, lambda i, k: ("", "timeout") if i == 0 else GOOD)
    d = _run(parl)
    assert d["status"] == "success" and d["output"] == GOOD.strip()
    assert len(calls) <= maxx_budget.MAX_CALLS


def test_everything_bad_goes_to_manual_review_never_ships_broken_code(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: BAD if k.get("max_tokens", 9) > 8 else "0")
    d = _run(parl)
    assert d["status"] == "manual_review"
    assert d.get("output") is None
    assert len(calls) <= maxx_budget.MAX_CALLS


def test_all_low_score_candidates_use_the_judge_within_the_cap(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: "0" if k.get("max_tokens") == 8 else LOW)
    d = _run(parl)
    assert len(calls) == maxx_budget.MAX_CALLS
    assert d["llm_calls"] == len(calls) and d["review"] == "below_floor"


def test_hard_cap_holds_even_when_ceo_rescue_is_enabled(monkeypatch):
    """CEO rescue would be a 5th call. Under the budget it must not fire."""
    import services.llm as llm_mod
    monkeypatch.setattr(llm_mod, "CEO_RESCUE_ENABLED", True)

    def script(i, k):
        if k.get("max_tokens") == 8:          # CEO judge call
            return ""                          # empty -> would trigger rescue
        return LOW
    parl, calls = _parl(monkeypatch, script)
    d = _run(parl)
    names = [c.get("trace_name") for c in calls]
    assert "parliament.ceo.judge" in names, names      # judge really ran (not vacuous)
    assert "parliament.ceo.rescue" not in names, names
    assert len(calls) == maxx_budget.MAX_CALLS, names
    assert d["status"] == "manual_review"


def test_flag_off_leaves_ceo_rescue_untouched(monkeypatch):
    """The no-rescue rule is budget-only: default Maxx keeps rescue."""
    import services.llm as llm_mod
    monkeypatch.setattr(llm_mod, "CEO_RESCUE_ENABLED", True)

    def script(i, k):
        if k.get("max_tokens") == 8:
            return ""
        return LOW
    parl, calls = _parl(monkeypatch, script, flag=None)
    _run(parl)
    names = [c.get("trace_name") for c in calls]
    assert "parliament.ceo.rescue" in names, names      # default Maxx keeps rescue
    assert len(calls) == 5


def test_breaker_open_and_review_required_fails_closed(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD)
    monkeypatch.setattr(parl._breaker, "should_attempt", lambda: False)
    d = _run(parl, file_path="backend/routers/auth.py")
    assert d["status"] == "manual_review"
    assert len(calls) == 1          # only the draft; no uncontrolled extra calls


def test_breaker_open_low_risk_clean_draft_still_ships(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD)
    monkeypatch.setattr(parl._breaker, "should_attempt", lambda: False)
    d = _run(parl)
    assert d["status"] == "success" and len(calls) == 1


def test_non_code_task_ignores_the_budget(monkeypatch):
    parl, _calls = _parl(monkeypatch, lambda i, k: GOOD)
    d = _run(parl, task_type="analysis")
    assert d.get("maxx_budget") is not True


def test_output_with_unicode_and_huge_size_does_not_break_budget(monkeypatch):
    big = GOOD + "# " + ("é" * 50_000) + "\n"
    parl, calls = _parl(monkeypatch, lambda i, k: big)
    d = _run(parl)
    assert d["status"] == "success" and len(calls) == 1


def test_max_tokens_override_reaches_the_draft_call(monkeypatch):
    parl, calls = _parl(monkeypatch, lambda i, k: GOOD)
    _run(parl, max_tokens_override=20000)
    assert calls[0]["max_tokens"] == 20000


# ── engine wiring ───────────────────────────────────────────────────
def test_engine_hands_the_routing_value_to_parliament_unchanged():
    src = (BACKEND / "services" / "loop_engine.py").read_text()
    assert '"single_model":    _single_model,' in src
