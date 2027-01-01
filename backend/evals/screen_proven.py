"""backend/evals/screen_proven.py — screen-PROVEN run harness (2026-12-31).

Chain jo screen par dikhni chahiye, ek record me:
  user bole -> scope+kharcha screen -> user haan -> tool chuna ->
  kaam hua -> asal kharcha -> proof

PROVEN sirf tab jab har kadam ka saboot record me ho, sahi kram me.
Koi record nahi = NOT_MEASURED. Aadha record = INCOMPLETE. Ye harness
code me hai; asal screen run merge/deploy ke bina NOT MEASURED hai —
koi number yahan se screen-proven claim nahi ban sakta.

CLI:
  python -m evals.screen_proven [--record run.json] [--allow-not-measured]
Exit: 0 PROVEN, 1 INCOMPLETE/INVALID, 2 NOT_MEASURED.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

STEPS = (
    "user_says",
    "scope_cost_shown",
    "user_approved",
    "tool_selected",
    "work_done",
    "actual_cost",
    "proof",
)

_LABELS = {
    "user_says": "user ne bola (asal shabdon me)",
    "scope_cost_shown": "scope + kharcha andaza screen par dikha",
    "user_approved": "user ne haan bola (scope ke baad)",
    "tool_selected": "tool chuna gaya",
    "work_done": "kaam hua",
    "actual_cost": "asal kharcha likha (source ke saath)",
    "proof": "proof joda (screenshot/log/file/url)",
}


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0


def _step_ok(step: str, entry) -> bool:
    if not isinstance(entry, dict):
        return False
    if step == "user_says":
        return bool(str(entry.get("text") or "").strip())
    if step == "scope_cost_shown":
        return bool(str(entry.get("scope") or "").strip()) \
            and _is_number(entry.get("estimate_usd"))
    if step == "user_approved":
        return entry.get("approved") is True
    if step == "tool_selected":
        return bool(str(entry.get("tool") or "").strip())
    if step == "work_done":
        return bool(str(entry.get("summary") or "").strip())
    if step == "actual_cost":
        return _is_number(entry.get("actual_usd")) \
            and bool(str(entry.get("source") or "").strip())
    if step == "proof":
        return bool(str(entry.get("proof_ref") or "").strip()) \
            and str(entry.get("proof_kind") or "").strip() in (
                "screenshot", "log", "file", "url")
    return False


def _parse_at(entry):
    raw = entry.get("at") if isinstance(entry, dict) else None
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return "invalid"


def validate_screen_run(record) -> dict:
    """Verdict for one screen run record. Pure; never invents proof."""
    if not isinstance(record, dict) or not record:
        return {"verdict": "NOT_MEASURED", "missing": list(STEPS),
                "errors": [], "cost_variance_usd": None}
    missing = [s for s in STEPS if not _step_ok(s, record.get(s))]
    errors: list[str] = []
    # Kram: timestamps jahan diye hain, peeche nahi ja sakte — haan scope
    # dikhne se pehle nahi ho sakti.
    last_step, last_at = None, None
    for step in STEPS:
        at = _parse_at(record.get(step) or {})
        if at == "invalid":
            errors.append(f"{step}_timestamp_invalid")
            continue
        if at is not None and last_at is not None:
            try:
                if at < last_at:
                    errors.append(f"{step}_before_{last_step}")
            except TypeError:
                errors.append(f"{step}_timestamp_tz_mismatch")
        if at is not None:
            last_step, last_at = step, at
    variance = None
    shown, actual = record.get("scope_cost_shown") or {}, record.get("actual_cost") or {}
    if _is_number(shown.get("estimate_usd")) and _is_number(actual.get("actual_usd")):
        variance = round(float(actual["actual_usd"]) - float(shown["estimate_usd"]), 6)
    if errors:
        verdict = "INVALID"
    elif missing:
        verdict = "INCOMPLETE"
    else:
        verdict = "PROVEN"
    return {"verdict": verdict, "missing": missing, "errors": errors,
            "cost_variance_usd": variance}


def render_checklist(record) -> str:
    v = validate_screen_run(record)
    lines = ["SCREEN-PROVEN CHECKLIST"]
    for step in STEPS:
        mark = "[ ]" if step in v["missing"] else "[x]"
        lines.append(f"{mark} {step}: {_LABELS[step]}")
    if v["cost_variance_usd"] is not None:
        lines.append(f"kharcha farak (asal - andaza): {v['cost_variance_usd']:+.4f} USD")
    label = "NOT MEASURED" if v["verdict"] == "NOT_MEASURED" else v["verdict"]
    lines.append(f"SCREEN: {label}")
    if v["verdict"] == "NOT_MEASURED":
        lines.append("asal screen run merge/deploy ke bina NOT MEASURED hai")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Ora screen-proven checklist")
    ap.add_argument("--record", default=None, help="screen run record JSON")
    ap.add_argument("--allow-not-measured", action="store_true")
    args = ap.parse_args(argv)
    record = None
    if args.record:
        record = json.loads(Path(args.record).read_text(encoding="utf-8"))
    print(render_checklist(record))
    verdict = validate_screen_run(record)["verdict"]
    if verdict == "PROVEN":
        return 0
    if verdict == "NOT_MEASURED":
        return 0 if args.allow_not_measured else 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
