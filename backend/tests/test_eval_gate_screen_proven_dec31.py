"""Eval gate + screen-proven harness controls (Teji 2026-12-31).

Fixture numbers ONLY: the 50-case fixture below is generated in-test to
prove the gate arithmetic. It is NOT the human eval seed and must never
be quoted as an Ora pass score. The shipped seed stays empty until a
human writes and approves the real 50 tasks (bot apna paper nahi likhe).
"""
import copy
import json
from pathlib import Path

import pytest

from evals.gate import (
    FAIL_DROP_POINTS,
    PASS_TOLERANCE_POINTS,
    TARGET_CASES,
    canonical_sha256,
    evaluate_gate,
    make_baseline_record,
    validate_seed,
)
from evals.screen_proven import STEPS, render_checklist, validate_screen_run

EVALS_DIR = Path(__file__).resolve().parents[1] / "evals"
REPO_ROOT = Path(__file__).resolve().parents[2]


def fixture_seed(n=TARGET_CASES):
    return {
        "seed_version": "fixture-1",
        "status": "FIXTURE_ONLY",
        "target_cases": TARGET_CASES,
        "cases": [
            {
                "id": f"fx-{i:02d}",
                "task": f"fixture task {i}",
                "expected": f"fixture expected {i}",
                "human_approved": True,
                "approved_by": "Fixture Human",
                "approved_at": "2026-12-31",
                "time_budget_s": 60,
                "cost_budget_usd": 0.10,
            }
            for i in range(n)
        ],
    }


def fixture_results(seed, passed, commit="cand111", duration_s=10, cost_usd=0.01):
    return {
        "run_id": "fixture-run",
        "commit": commit,
        "seed_version": seed["seed_version"],
        "seed_sha256": canonical_sha256(seed),
        "cases": [
            {
                "id": c["id"],
                "passed": i < passed,
                "duration_s": duration_s,
                "cost_usd": cost_usd,
            }
            for i, c in enumerate(seed["cases"])
        ],
    }


def pinned_baseline(seed, score=45):
    base = make_baseline_record(seed, score_points=score, commit="base000",
                                run_id="fixture-baseline")
    assert base["status"] == "PINNED"
    return base


# ── thresholds are the ordered numbers ──────────────────────────────
def test_thresholds_are_3_and_1_and_target_50():
    assert TARGET_CASES == 50
    assert FAIL_DROP_POINTS == 3
    assert PASS_TOLERANCE_POINTS == 1


# ── Case A: kharab change -> FAIL ───────────────────────────────────
def test_case_a_bad_change_drop_5_fails_and_blocks_merge():
    seed = fixture_seed()
    v = evaluate_gate(seed, pinned_baseline(seed, 45),
                      fixture_results(seed, passed=40))
    assert v["verdict"] == "FAIL"
    assert v["drop_points"] == 5
    assert v["merge_allowed"] is False


def test_case_a_drop_exactly_3_fails():
    seed = fixture_seed()
    v = evaluate_gate(seed, pinned_baseline(seed, 45),
                      fixture_results(seed, passed=42))
    assert v["verdict"] == "FAIL"
    assert v["merge_allowed"] is False


# ── Case B: achha change -> PASS (tolerance 1) ──────────────────────
def test_case_b_good_change_improvement_passes():
    seed = fixture_seed()
    v = evaluate_gate(seed, pinned_baseline(seed, 45),
                      fixture_results(seed, passed=47))
    assert v["verdict"] == "PASS"
    assert v["drop_points"] == -2
    assert v["merge_allowed"] is True


def test_case_b_drop_exactly_1_passes_within_tolerance():
    seed = fixture_seed()
    v = evaluate_gate(seed, pinned_baseline(seed, 45),
                      fixture_results(seed, passed=44))
    assert v["verdict"] == "PASS"
    assert v["merge_allowed"] is True


def test_drop_2_is_hold_not_pass_not_mergeable():
    seed = fixture_seed()
    v = evaluate_gate(seed, pinned_baseline(seed, 45),
                      fixture_results(seed, passed=43))
    assert v["verdict"] == "HOLD"
    assert v["merge_allowed"] is False


# ── Case C: revert / fake-pass guards ───────────────────────────────
def test_case_c_revert_to_baseline_score_passes_with_zero_delta():
    seed = fixture_seed()
    v = evaluate_gate(seed, pinned_baseline(seed, 45),
                      fixture_results(seed, passed=45, commit="base000"))
    assert v["verdict"] == "PASS"
    assert v["drop_points"] == 0


def test_case_c_same_commit_claiming_improvement_is_fake_fail():
    seed = fixture_seed()
    v = evaluate_gate(seed, pinned_baseline(seed, 45),
                      fixture_results(seed, passed=48, commit="base000"))
    assert v["verdict"] == "FAIL"
    assert "fake_improvement_same_commit" in v["reasons"]
    assert v["merge_allowed"] is False


def test_case_c_editing_expected_answers_breaks_pin_and_fails():
    seed = fixture_seed()
    base = pinned_baseline(seed, 45)
    tampered = copy.deepcopy(seed)
    tampered["cases"][0]["expected"] = "easier answer"
    v = evaluate_gate(tampered, base, fixture_results(tampered, passed=50))
    assert v["verdict"] == "FAIL"
    assert "seed_sha_mismatch_baseline" in v["reasons"]


def test_results_against_other_seed_sha_fail():
    seed = fixture_seed()
    res = fixture_results(seed, passed=50)
    res["seed_sha256"] = "0" * 64
    v = evaluate_gate(seed, pinned_baseline(seed, 45), res)
    assert v["verdict"] == "FAIL"
    assert "seed_sha_mismatch_results" in v["reasons"]


def test_claimed_score_lie_fails():
    seed = fixture_seed()
    res = fixture_results(seed, passed=40)
    res["claimed_score_points"] = 50
    v = evaluate_gate(seed, pinned_baseline(seed, 45), res)
    assert v["verdict"] == "FAIL"
    assert "claimed_score_mismatch" in v["reasons"]


def test_missing_case_results_fail_never_pass():
    seed = fixture_seed()
    res = fixture_results(seed, passed=50)
    res["cases"] = res["cases"][:49]
    v = evaluate_gate(seed, pinned_baseline(seed, 45), res)
    assert v["verdict"] == "FAIL"
    assert "incomplete_results" in v["reasons"]


# ── time + kharcha are part of the gate ─────────────────────────────
def test_missing_time_or_cost_fails():
    seed = fixture_seed()
    res = fixture_results(seed, passed=50)
    res["cases"][3]["cost_usd"] = None
    v = evaluate_gate(seed, pinned_baseline(seed, 45), res)
    assert v["verdict"] == "FAIL"
    assert "missing_time_or_cost" in v["reasons"]


def test_over_budget_cases_do_not_count_as_passed():
    seed = fixture_seed()
    # all 50 "passed" but 5 blew the cost budget -> gate score 45
    res = fixture_results(seed, passed=50)
    for c in res["cases"][:5]:
        c["cost_usd"] = 0.50
    v = evaluate_gate(seed, pinned_baseline(seed, 45), res)
    assert v["score_points"] == 45
    assert len(v["budget_failures"]) == 5
    assert v["total_cost_usd"] == pytest.approx(5 * 0.50 + 45 * 0.01)
    assert v["total_duration_s"] == pytest.approx(500)


def test_over_time_budget_also_counts():
    seed = fixture_seed()
    res = fixture_results(seed, passed=50, duration_s=61)
    v = evaluate_gate(seed, pinned_baseline(seed, 40), res)
    assert v["score_points"] == 0
    assert v["verdict"] == "FAIL"


# ── seed honesty: human-only, 50, no fake pass ──────────────────────
def test_empty_seed_is_not_measured_never_pass():
    seed = {"seed_version": "0.1.0", "target_cases": 50, "cases": []}
    base = make_baseline_record(seed, score_points=None, commit="x")
    v = evaluate_gate(seed, base, None)
    assert v["verdict"] == "NOT_MEASURED"
    assert v["merge_allowed"] is False
    assert v["score_points"] is None


def test_49_cases_is_not_measured():
    seed = fixture_seed(49)
    v = evaluate_gate(seed, pinned_baseline(fixture_seed(), 45),
                      fixture_results(seed, passed=49))
    assert v["verdict"] in ("NOT_MEASURED", "FAIL")
    assert v["merge_allowed"] is False


def test_bot_approved_case_is_rejected():
    seed = fixture_seed()
    seed["cases"][0]["approved_by"] = "Claude"
    errors = validate_seed(seed)
    assert any("approved_by" in e for e in errors)
    v = evaluate_gate(seed, pinned_baseline(fixture_seed(), 45),
                      fixture_results(seed, passed=50))
    assert v["merge_allowed"] is False
    assert v["verdict"] != "PASS"


def test_unapproved_case_is_rejected():
    seed = fixture_seed()
    seed["cases"][0]["human_approved"] = False
    assert validate_seed(seed)


def test_duplicate_case_ids_rejected():
    seed = fixture_seed()
    seed["cases"][1]["id"] = seed["cases"][0]["id"]
    assert validate_seed(seed)


def test_baseline_without_score_is_not_measured():
    seed = fixture_seed()
    base = make_baseline_record(seed, score_points=None, commit="base000")
    assert base["status"] == "NOT_MEASURED"
    v = evaluate_gate(seed, base, fixture_results(seed, passed=50))
    assert v["verdict"] == "NOT_MEASURED"
    assert v["merge_allowed"] is False


def test_baseline_pin_carries_sha_and_version():
    seed = fixture_seed()
    base = pinned_baseline(seed, 45)
    assert base["seed_sha256"] == canonical_sha256(seed)
    assert base["seed_version"] == seed["seed_version"]
    assert base["score_points"] == 45


def test_canonical_sha_ignores_key_order_but_not_content():
    a = {"x": 1, "y": [1, 2]}
    b = {"y": [1, 2], "x": 1}
    assert canonical_sha256(a) == canonical_sha256(b)
    assert canonical_sha256(a) != canonical_sha256({"x": 2, "y": [1, 2]})


# ── shipped files: seed khaali, baseline NOT_MEASURED ───────────────
def test_shipped_seed_is_empty_and_awaiting_human():
    seed = json.loads((EVALS_DIR / "eval_seed.json").read_text())
    assert seed["cases"] == []
    assert seed["target_cases"] == 50
    assert "HUMAN" in seed["status"]


def test_shipped_baseline_matches_seed_and_is_not_measured():
    seed = json.loads((EVALS_DIR / "eval_seed.json").read_text())
    base = json.loads((EVALS_DIR / "baseline.json").read_text())
    assert base["seed_sha256"] == canonical_sha256(seed)
    assert base["seed_version"] == seed["seed_version"]
    assert base["status"] == "NOT_MEASURED"
    assert base["score_points"] is None
    v = evaluate_gate(seed, base, None)
    assert v["verdict"] == "NOT_MEASURED"
    assert v["merge_allowed"] is False


def test_ci_wiring_documented_not_measured_until_seed():
    # Workflow file is NOT in this PR: the GitHub integration used to
    # push it has no workflows permission (403, 2026-12-31). The exact
    # workflow text lives in EVAL_GATE.md for whoever can add it; if it
    # has been added since, it must still say NOT_MEASURED.
    doc = (EVALS_DIR / "EVAL_GATE.md").read_text()
    assert "NOT_MEASURED" in doc
    assert ".github/workflows/eval-gate.yml" in doc
    assert "test_eval_gate_screen_proven_dec31" in doc
    wf = REPO_ROOT / ".github" / "workflows" / "eval-gate.yml"
    if wf.is_file():
        assert "NOT_MEASURED" in wf.read_text()


# ── screen-proven harness ───────────────────────────────────────────
def full_screen_record():
    return {
        "user_says": {"text": "login bug fix karo", "at": "2026-12-31T10:00:00"},
        "scope_cost_shown": {
            "scope": "sirf login file, test ke saath",
            "estimate_usd": 0.20,
            "at": "2026-12-31T10:01:00",
        },
        "user_approved": {"approved": True, "at": "2026-12-31T10:02:00"},
        "tool_selected": {"tool": "patch_repo_file", "at": "2026-12-31T10:03:00"},
        "work_done": {"summary": "fix + test pass", "at": "2026-12-31T10:10:00"},
        "actual_cost": {"actual_usd": 0.17, "source": "task_record",
                        "at": "2026-12-31T10:11:00"},
        "proof": {"proof_ref": "screenshot://run-1", "proof_kind": "screenshot",
                  "at": "2026-12-31T10:12:00"},
    }


def test_screen_steps_are_the_ordered_chain():
    assert STEPS == (
        "user_says", "scope_cost_shown", "user_approved", "tool_selected",
        "work_done", "actual_cost", "proof",
    )


def test_screen_full_record_is_proven_with_variance():
    v = validate_screen_run(full_screen_record())
    assert v["verdict"] == "PROVEN"
    assert v["missing"] == []
    assert v["cost_variance_usd"] == pytest.approx(-0.03)


def test_screen_no_record_is_not_measured():
    for rec in (None, {}):
        v = validate_screen_run(rec)
        assert v["verdict"] == "NOT_MEASURED"
        assert v["missing"] == list(STEPS)


def test_screen_missing_approval_is_incomplete_never_proven():
    rec = full_screen_record()
    del rec["user_approved"]
    v = validate_screen_run(rec)
    assert v["verdict"] == "INCOMPLETE"
    assert "user_approved" in v["missing"]


def test_screen_approval_before_scope_shown_is_invalid():
    rec = full_screen_record()
    rec["user_approved"]["at"] = "2026-12-31T09:59:00"
    v = validate_screen_run(rec)
    assert v["verdict"] != "PROVEN"
    assert v["errors"]


def test_screen_actual_cost_needs_source_and_number():
    rec = full_screen_record()
    rec["actual_cost"] = {"actual_usd": None, "source": ""}
    v = validate_screen_run(rec)
    assert v["verdict"] != "PROVEN"
    assert "actual_cost" in v["missing"]


def test_screen_proof_ref_required():
    rec = full_screen_record()
    rec["proof"] = {"proof_ref": "", "proof_kind": "screenshot"}
    v = validate_screen_run(rec)
    assert v["verdict"] != "PROVEN"
    assert "proof" in v["missing"]


def test_screen_checklist_text_shows_not_measured_when_empty():
    text = render_checklist(None)
    assert "NOT MEASURED" in text
    assert text.count("[ ]") == len(STEPS)


def test_screen_checklist_full_shows_proven():
    text = render_checklist(full_screen_record())
    assert "PROVEN" in text
    assert text.count("[x]") == len(STEPS)
