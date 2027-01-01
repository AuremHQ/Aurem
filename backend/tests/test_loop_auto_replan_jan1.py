"""Auto-replan: blocked approach -> new strategy -> continue.

2027-01-01: Ora stopped and waited for a manual "try a different
approach". Root fix: classify the blocker, pick an untried strategy,
replan itself, continue. Hard gates still stop for the user.
"""
from pathlib import Path

from services.loop_auto_replan import (
    build_feedback, classify_blocker, decide,
    repair_acceptance_criteria,
)

ENGINE = (Path(__file__).resolve().parents[1]
          / "services" / "loop_engine.py").read_text()


def test_planner_non_json_auto_replans():
    d = decide(phase="plan", error="planner returned non-JSON")
    assert d["action"] == "auto_replan"
    assert d["strategy"]["id"] == "typed_ac_only"


def test_ship_criteria_folder_path_auto_replans():
    d = decide(phase="ship",
               error="ac2 grep_count path backend/src/modules/auth "
                     "file missing")
    assert d["action"] == "auto_replan"
    assert d["kind"] == "ship_criteria"


def test_strategy_never_repeats():
    history = []
    seen = []
    for _ in range(3):
        d = decide(phase="execute",
                   error="no usable content after attempts",
                   history=history)
        assert d["action"] == "auto_replan"
        seen.append(d["strategy"]["id"])
        history.append({"strategy_id": d["strategy"]["id"]})
    assert len(set(seen)) == 3


def test_exhaustion_is_honest_after_max():
    history = [{"strategy_id": s} for s in
               ("a", "b", "c", "d")]
    d = decide(phase="verify", error="verify failed", history=history)
    assert d["action"] == "exhausted"


def test_hard_gates_never_auto_replan():
    for phase, error, ctx in [
        ("plan", "cost cap reached", {"error_code": "COST_CAP_REACHED"}),
        ("plan", "GitHub App auth failed", {}),
        ("execute", "scope drift", {"_state": "paused_for_user"}),
        ("scan", "blocked", {"_state": "paused_for_user"}),
        ("ship", "", {"_state": "paused_for_user"}),
        ("ship", "human review required",
         {"requires_human_review": True}),
    ]:
        d = decide(phase=phase, error=error, context=ctx)
        assert d["action"] == "hard_gate", (phase, error, d)


def test_verify_and_verifier_pauses_replan():
    assert classify_blocker(
        "verify", "", {"_state": "paused_for_user"}) == "verify_failed"
    assert classify_blocker(
        "ship", "", {"_state": "paused_for_user",
                     "independent_verifier": {"verdict": "no"}}
    ) == "verifier_rejected"


def test_feedback_keeps_goal_and_bans_old_method():
    d = decide(phase="execute", error="no usable content",
               history=[{"strategy_id": "one_file_at_a_time"}])
    fb = build_feedback(task="Fix SPG login", phase="execute",
                        error="no usable content", decision=d,
                        history=[{"strategy_id": "one_file_at_a_time"}])
    assert "Fix SPG login" in fb
    assert "one_file_at_a_time" in fb
    assert "do not ask the user" in fb
    assert "colours/design untouched" in fb


def test_repair_criteria_drops_folder_and_temp():
    plan = {
        "files_to_change": ["backend/auth.py"],
        "acceptance_criteria": [
            {"id": "ac1", "check": {"type": "grep_count",
                                    "path": "backend/src/modules/auth"}},
            {"id": "ac2", "check": {"type": "file_exists",
                                    "path": ".diff-colour-check.tmp"}},
        ],
    }
    repair_acceptance_criteria(plan)
    assert plan["acceptance_criteria"] == [
        {"id": "ac1", "text": "backend/auth.py exists",
         "check": {"type": "file_exists", "path": "backend/auth.py"}}]


def test_engine_wired_no_manual_click():
    assert "_apply_auto_replan" in ENGINE
    assert "Trying a better way" in ENGINE
    assert "auto_replan_feedback" in ENGINE
    # Plan failures and pipeline blockers both route through decide().
    assert ENGINE.count("_auto_replan_decision") >= 3
    assert ENGINE.count("_apply_auto_replan") >= 3
