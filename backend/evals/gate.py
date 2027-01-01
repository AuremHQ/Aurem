"""backend/evals/gate.py — 50-kaam eval merge gate (Teji 2026-12-31).

Sach pehle: the shipped seed (eval_seed.json) is EMPTY on purpose. The
50 real tasks and their expected answers are written and approved by a
HUMAN — bot apna paper nahi likhe. Until that seed exists and a baseline
run is pinned, every verdict here is NOT_MEASURED, never a fake PASS.

Gate rules (ordered numbers):
  * target set        = 50 human-approved cases, each with a time
                        budget (seconds) and a cost budget (USD)
  * baseline B        = pinned set: seed_version + sha256 of the seed +
                        baseline score. Editing expected answers breaks
                        the pin and FAILs (fake-pass guard).
  * drop >= 3 points  = FAIL, merge blocked        (Case A kharab change)
  * drop <= 1 point   = PASS, tolerance            (Case B achha change)
  * drop == 2 points  = HOLD, merge blocked, human decides / rerun
  * revert to baseline score = PASS with delta 0; same commit claiming
    a higher score = FAIL fake improvement          (Case C)
  * a case over its time/cost budget does not count as passed, and a
    result without duration/cost FAILs — time + kharcha lazmi hai.

CLI:
  python -m evals.gate [--seed F] [--baseline F] [--results F]
                       [--allow-not-measured]
Exit: 0 PASS, 1 FAIL/HOLD, 2 NOT_MEASURED. --allow-not-measured exits 0
for CI harness runs but the printed verdict stays NOT_MEASURED — a green
harness job is NOT an eval pass. Make this a required merge check only
after the human seed + pinned baseline exist.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

TARGET_CASES = 50
FAIL_DROP_POINTS = 3
PASS_TOLERANCE_POINTS = 1

_HERE = Path(__file__).resolve().parent
# A case approved by any of these is a bot writing its own paper.
_BOT_APPROVERS = {
    "bot", "claude", "muse", "ai", "ora", "dot", "system", "auto",
    "automatic", "llm", "gpt", "agent",
}


def canonical_sha256(obj) -> str:
    """sha256 of canonical JSON (sorted keys) — key order cannot dodge it."""
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_seed(seed) -> list[str]:
    """Structural + human-approval errors. Empty list = seed is usable."""
    errors: list[str] = []
    if not isinstance(seed, dict):
        return ["seed_not_a_dict"]
    if not str(seed.get("seed_version") or "").strip():
        errors.append("seed_version_missing")
    cases = seed.get("cases")
    if not isinstance(cases, list):
        return errors + ["cases_not_a_list"]
    seen: set[str] = set()
    for i, case in enumerate(cases):
        if not isinstance(case, dict):
            errors.append(f"case[{i}]_not_a_dict")
            continue
        cid = str(case.get("id") or "").strip()
        if not cid:
            errors.append(f"case[{i}]_id_missing")
        elif cid in seen:
            errors.append(f"case[{cid}]_duplicate_id")
        seen.add(cid)
        for field in ("task", "expected"):
            if not str(case.get(field) or "").strip():
                errors.append(f"case[{cid or i}]_{field}_missing")
        if case.get("human_approved") is not True:
            errors.append(f"case[{cid or i}]_not_human_approved")
        approver = str(case.get("approved_by") or "").strip()
        if not approver or approver.lower() in _BOT_APPROVERS:
            errors.append(f"case[{cid or i}]_approved_by_not_human")
        if not str(case.get("approved_at") or "").strip():
            errors.append(f"case[{cid or i}]_approved_at_missing")
        tb = case.get("time_budget_s")
        if not isinstance(tb, (int, float)) or isinstance(tb, bool) or tb <= 0:
            errors.append(f"case[{cid or i}]_time_budget_s_invalid")
        cb = case.get("cost_budget_usd")
        if not isinstance(cb, (int, float)) or isinstance(cb, bool) or cb < 0:
            errors.append(f"case[{cid or i}]_cost_budget_usd_invalid")
    return errors


def make_baseline_record(seed, score_points=None, commit="", run_id="",
                         total_duration_s=None, total_cost_usd=None) -> dict:
    """Pin baseline B to this exact seed (version + sha256).

    No score, or an incomplete seed, can only ever pin NOT_MEASURED —
    there is no way to manufacture a baseline number here.
    """
    cases = seed.get("cases") if isinstance(seed, dict) else None
    complete = (
        isinstance(cases, list) and len(cases) >= TARGET_CASES
        and not validate_seed(seed)
    )
    pinned = complete and isinstance(score_points, (int, float)) \
        and not isinstance(score_points, bool)
    return {
        "status": "PINNED" if pinned else "NOT_MEASURED",
        "seed_version": (seed or {}).get("seed_version"),
        "seed_sha256": canonical_sha256(seed) if isinstance(seed, dict) else None,
        "score_points": score_points if pinned else None,
        "total_cases": len(cases) if isinstance(cases, list) else 0,
        "target_cases": TARGET_CASES,
        "commit": commit or None,
        "run_id": run_id or None,
        "total_duration_s": total_duration_s,
        "total_cost_usd": total_cost_usd,
    }


def _verdict(verdict, reasons, **extra):
    out = {
        "verdict": verdict,
        "merge_allowed": verdict == "PASS",
        "reasons": reasons,
        "score_points": None,
        "baseline_score_points": None,
        "drop_points": None,
        "total_duration_s": None,
        "total_cost_usd": None,
        "budget_failures": [],
    }
    out.update(extra)
    return out


def evaluate_gate(seed, baseline, results) -> dict:
    """Compare candidate results against pinned baseline B. Pure, no LLM."""
    cases = seed.get("cases") if isinstance(seed, dict) else None
    if not isinstance(cases, list) or len(cases) < TARGET_CASES:
        n = len(cases) if isinstance(cases, list) else 0
        return _verdict("NOT_MEASURED",
                        [f"seed_incomplete_{n}_of_{TARGET_CASES}_human_cases"])
    seed_errors = validate_seed(seed)
    if seed_errors:
        return _verdict("FAIL", ["seed_invalid"] + seed_errors[:10])
    if not isinstance(baseline, dict) or baseline.get("status") != "PINNED" \
            or baseline.get("score_points") is None:
        return _verdict("NOT_MEASURED", ["baseline_not_pinned_no_score"])
    seed_sha = canonical_sha256(seed)
    if baseline.get("seed_sha256") != seed_sha \
            or baseline.get("seed_version") != seed.get("seed_version"):
        # Expected answers changed after pinning = fake-pass attempt.
        return _verdict("FAIL", ["seed_sha_mismatch_baseline"],
                        baseline_score_points=baseline.get("score_points"))
    if not isinstance(results, dict) or not isinstance(results.get("cases"), list):
        return _verdict("NOT_MEASURED", ["no_candidate_results"],
                        baseline_score_points=baseline.get("score_points"))
    if results.get("seed_sha256") != seed_sha:
        return _verdict("FAIL", ["seed_sha_mismatch_results"],
                        baseline_score_points=baseline.get("score_points"))

    by_id = {c["id"]: c for c in cases}
    seen: set[str] = set()
    score = 0
    total_duration = 0.0
    total_cost = 0.0
    budget_failures: list[str] = []
    for row in results["cases"]:
        if not isinstance(row, dict) or row.get("id") not in by_id \
                or row.get("id") in seen:
            return _verdict("FAIL", ["incomplete_results"],
                            baseline_score_points=baseline["score_points"])
        seen.add(row["id"])
        dur, cost = row.get("duration_s"), row.get("cost_usd")
        if not isinstance(dur, (int, float)) or isinstance(dur, bool) \
                or not isinstance(cost, (int, float)) or isinstance(cost, bool) \
                or dur < 0 or cost < 0:
            return _verdict("FAIL", ["missing_time_or_cost"],
                            baseline_score_points=baseline["score_points"])
        total_duration += float(dur)
        total_cost += float(cost)
        case = by_id[row["id"]]
        over = dur > case["time_budget_s"] or cost > case["cost_budget_usd"]
        if over:
            budget_failures.append(row["id"])
        if row.get("passed") is True and not over:
            score += 1
    if seen != set(by_id):
        return _verdict("FAIL", ["incomplete_results"],
                        baseline_score_points=baseline["score_points"])
    claimed = results.get("claimed_score_points")
    if claimed is not None and claimed != score:
        return _verdict("FAIL", ["claimed_score_mismatch"],
                        score_points=score,
                        baseline_score_points=baseline["score_points"])

    base_score = baseline["score_points"]
    drop = base_score - score
    common = dict(score_points=score, baseline_score_points=base_score,
                  drop_points=drop, total_duration_s=round(total_duration, 6),
                  total_cost_usd=round(total_cost, 6),
                  budget_failures=budget_failures)
    if results.get("commit") and baseline.get("commit") \
            and results["commit"] == baseline["commit"] and score > base_score:
        # Same code cannot improve on itself; a revert lands at delta 0.
        return _verdict("FAIL", ["fake_improvement_same_commit"], **common)
    if drop >= FAIL_DROP_POINTS:
        return _verdict("FAIL", [f"drop_{drop}_gte_{FAIL_DROP_POINTS}"], **common)
    if drop <= PASS_TOLERANCE_POINTS:
        return _verdict("PASS", [f"drop_{drop}_within_tolerance_"
                                 f"{PASS_TOLERANCE_POINTS}"], **common)
    return _verdict("HOLD", [f"drop_{drop}_between_tolerance_and_fail_"
                             "human_decides_or_rerun"], **common)


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Ora 50-kaam eval gate")
    ap.add_argument("--seed", default=str(_HERE / "eval_seed.json"))
    ap.add_argument("--baseline", default=str(_HERE / "baseline.json"))
    ap.add_argument("--results", default=None,
                    help="candidate results JSON; omit = no run yet")
    ap.add_argument("--allow-not-measured", action="store_true",
                    help="CI harness mode: exit 0, verdict stays NOT_MEASURED")
    args = ap.parse_args(argv)
    seed = _load(args.seed)
    baseline = _load(args.baseline)
    results = _load(args.results) if args.results else None
    verdict = evaluate_gate(seed, baseline, results)
    print(json.dumps(verdict, indent=2, sort_keys=True))
    if verdict["verdict"] == "PASS":
        return 0
    if verdict["verdict"] == "NOT_MEASURED":
        return 0 if args.allow_not_measured else 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
