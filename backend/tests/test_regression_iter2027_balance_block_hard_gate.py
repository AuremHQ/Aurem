"""Balance/auth blocks must stop auto-replan (ORA spend incident 2027-01-01).

Measured: ORA's own account-block messages ("OpenRouter credits are
exhausted.", "daily budget is exhausted", "llm_cost_cap_hit", key
rejected) were classified as RECOVERABLE (planner_format /
generic_blocked), so auto-replan (max 4) re-planned and re-ran the
Council after the balance was already gone. They are hard gates: only
the user can act (top up / fix key), no replan, no retry.
"""
import pytest

from services.loop_auto_replan import classify_blocker, decide

COST_MESSAGES = [
    "OpenRouter credits are exhausted.",
    "OpenRouter daily budget is exhausted. It resets at 2027-01-02T00:00:00Z",
    "llm_cost_cap_hit",
    "HTTP 402 Payment Required",
    "Insufficient credits",
    "You are out of credits",
    "LLM cost cap reached for this loop",
]
AUTH_MESSAGES = [
    "OpenRouter rejected the API key (auth error).",
]


@pytest.mark.parametrize("phase", ["plan", "execute", "verify", "scan"])
@pytest.mark.parametrize("msg", COST_MESSAGES)
def test_balance_block_is_cost_cap_hard_gate(phase, msg):
    assert classify_blocker(phase, msg) == "hard_gate:cost_cap"


@pytest.mark.parametrize("msg", AUTH_MESSAGES)
def test_key_rejected_is_auth_hard_gate(msg):
    assert classify_blocker("plan", msg) == "hard_gate:auth"


@pytest.mark.parametrize("msg", COST_MESSAGES + AUTH_MESSAGES)
def test_regression_iter2027_no_replan_after_balance_block(msg):
    d = decide(phase="execute", error=msg)
    assert d["action"] != "auto_replan"


@pytest.mark.parametrize("msg", [
    "planner returned non-JSON",
    "Verify failed after 2 attempts",
    "plan timed out after 90s",
    "connection reset by peer",
    "",
    "execute phase exceeded its 300s budget",
])
def test_recoverable_errors_still_auto_replan(msg):
    assert classify_blocker("plan", msg) != "hard_gate:cost_cap"
    assert decide(phase="plan", error=msg)["action"] == "auto_replan"
