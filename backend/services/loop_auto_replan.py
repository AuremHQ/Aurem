"""Automatic replan when a Loop approach is blocked.

Root rule (2027-01-01): a blocked approach is not a stop and not a
manual "try a different approach" click. Ora must classify the
blocker, pick a genuinely different strategy, replan itself, and
continue the same task. Only hard gates stop for the user: money /
cost cap, credentials / auth, security, scope expansion, human
review, and ship approval.

Pure module: no DB, no LLM, no I/O. The engine owns execution; this
module owns the decision, so it is unit-testable in isolation.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Optional

MAX_AUTO_REPLANS = int(os.getenv("LOOP_AUTO_REPLAN_MAX", "4"))

# Ordered, genuinely different strategies per blocker kind. A strategy
# id is never reused in one loop: repeating the same method is the
# exact failure this module exists to kill.
_STRATEGIES: dict[str, list[dict[str, str]]] = {
    "planner_format": [
        {"id": "typed_ac_only",
         "instruction": "Return ONLY the plan JSON. Every acceptance "
                        "criterion uses a typed registry check with a "
                        "real file path from files_to_change. No prose, "
                        "no folder paths, no invented check types."},
        {"id": "smaller_plan",
         "instruction": "Make a smaller plan: at most 3 files, one "
                        "change per bullet, typed acceptance criteria "
                        "only. Split the rest into a later step."},
        {"id": "files_first_plan",
         "instruction": "Plan files first, bullets second. Name only "
                        "paths that exist or will be created, then one "
                        "typed check per file."},
    ],
    "planner_timeout": [
        {"id": "short_plan",
         "instruction": "Answer with the shortest valid plan: title, "
                        "at most 3 files, 3 bullets, typed criteria. "
                        "No analysis text."},
        {"id": "one_file_first",
         "instruction": "Plan only the first file that unblocks the "
                        "task. Everything else is a follow-up step."},
    ],
    "no_usable_content": [
        {"id": "one_file_at_a_time",
         "instruction": "Generate ONE file at a time, smallest first. "
                        "Complete file body, no placeholders, no "
                        "elision markers."},
        {"id": "patch_hunks",
         "instruction": "Use targeted SEARCH/REPLACE hunks instead of "
                        "rewriting whole files. Touch only the lines "
                        "the task needs."},
        {"id": "split_scope",
         "instruction": "Split the work: finish the smallest file "
                        "that proves the chain, ship that step, then "
                        "continue with the remaining files."},
    ],
    "large_file": [
        {"id": "patch_hunks",
         "instruction": "Never rewrite the large file whole. Use "
                        "targeted SEARCH/REPLACE hunks on the exact "
                        "functions that must change."},
        {"id": "extract_helper",
         "instruction": "Put new logic in a small new helper file and "
                        "make only a tiny wiring edit in the large "
                        "file."},
    ],
    "verify_failed": [
        {"id": "fix_first_error_only",
         "instruction": "Fix only the first verify error, re-verify, "
                        "then move to the next. Do not rewrite files "
                        "that already pass."},
        {"id": "smaller_diff",
         "instruction": "Make a smaller diff: revert to the minimal "
                        "change that satisfies the task and re-verify "
                        "each file after editing it."},
        {"id": "root_cause_first",
         "instruction": "State the root cause of each failing check "
                        "in one line, fix the cause, not the symptom, "
                        "and add a regression test."},
    ],
    "verifier_rejected": [
        {"id": "answer_verifier_reason",
         "instruction": "Address the verifier's exact reason first. "
                        "Change the approach it rejected; do not "
                        "resubmit the same diff with new wording."},
        {"id": "evidence_first",
         "instruction": "Add proof before code: a failing test that "
                        "shows the bug, then the smallest fix that "
                        "makes it pass."},
    ],
    "ship_criteria": [
        {"id": "repair_criteria_paths",
         "instruction": "Repair acceptance criteria: every check "
                        "points at a real file in files_to_change. "
                        "Folders, temp files and missing paths are "
                        "not valid checks."},
        {"id": "file_exists_criteria",
         "instruction": "Replace invalid criteria with typed "
                        "file_exists / grep checks on the shipped "
                        "files only."},
    ],
    "phase_timeout": [
        {"id": "smaller_batches",
         "instruction": "Work in smaller batches: fewer files per "
                        "pass, verify each batch before the next."},
        {"id": "one_file_at_a_time",
         "instruction": "One file at a time, smallest first, with a "
                        "check after each file."},
    ],
    "network": [
        {"id": "retry_after_backoff",
         "instruction": "Transient network failure. Retry the same "
                        "step once after a short backoff; change "
                        "nothing else."},
    ],
    "generic_blocked": [
        {"id": "smaller_scope",
         "instruction": "Shrink the scope to the smallest step that "
                        "still finishes the user's task, then do that "
                        "step completely."},
        {"id": "different_method",
         "instruction": "Use a different method than the blocked "
                        "one: different files, different order, or a "
                        "helper instead of editing the blocked file."},
        {"id": "evidence_first",
         "instruction": "Prove the blocker with a failing test or "
                        "exact error first, then fix that root cause."},
    ],
}

_HARD_GATES = [
    # 2027-01-01: ORA's own account-block wording ("credits are
    # exhausted", "daily budget is exhausted", llm_cost_cap_hit) was not
    # matched, so auto-replan kept re-planning after the balance ended.
    ("cost_cap", re.compile(r"cost[ _]cap|budget.*(exceeded|exhausted)|credits?.*(exhausted|depleted)|out of credits|insufficient.*(credit|token|balance)|payment required", re.I)),
    ("auth", re.compile(r"github app auth|auth(entication)? failed|credential|unauthorized|401|403|install the github app|reconnect|rejected the api key", re.I)),
    ("security", re.compile(r"vanguard.*(critical|block)|security scan.*block|critical.*security", re.I)),
    ("scope_drift", re.compile(r"scope drift|expanded scope|approve the expanded", re.I)),
    ("human_review", re.compile(r"human review required|test/fixture files were modified", re.I)),
    ("ship_approval", re.compile(r"awaiting.*(ship|approval)|approve.*to ship|ship gate", re.I)),
]

_RECOVERABLE = [
    ("ship_criteria", re.compile(r"acceptance_criteria|grep_count|file missing|/dev/stdin|\.diff-colour-check|missing.*criteri", re.I)),
    ("planner_format", re.compile(r"non-json|not json|invalid json|planner returned|empty plan|zero-file|no files_to_change", re.I)),
    ("planner_timeout", re.compile(r"plan.*timed out|planner timed out", re.I)),
    ("large_file", re.compile(r"too large for single-pass|file too large|stub|truncated.*rewrite|1049 lines", re.I)),
    ("no_usable_content", re.compile(r"no usable|usable content|empty output|generation failed", re.I)),
    ("verify_failed", re.compile(r"verify failed|self-heal.*exhaust|global heal cap|heal cap reached|lint|syntax", re.I)),
    ("verifier_rejected", re.compile(r"verifier rejected|independent verifier", re.I)),
    ("phase_timeout", re.compile(r"timed out|timeout|exceeded .*budget", re.I)),
    ("network", re.compile(r"network|unreachable|connection.*(closed|reset|refused)|502|503|429", re.I)),
]


def classify_blocker(phase: str, error: str,
                     context: Optional[dict] = None) -> str:
    """Blocker kind, or 'hard_gate:<name>' when only the user can act."""
    ctx = context or {}
    text = f"{phase} {error or ''} {ctx.get('error_code') or ''}"
    if ctx.get("error_code") == "COST_CAP_REACHED":
        return "hard_gate:cost_cap"
    if ctx.get("requires_human_review"):
        return "hard_gate:human_review"
    for name, pat in _HARD_GATES:
        if pat.search(text):
            return f"hard_gate:{name}"
    # Phase pauses with a known meaning in loop_engine. A pause is
    # the user gate; a failure is a blocked approach to replan.
    if ctx.get("_state") == "paused_for_user":
        if phase == "verify":
            return "verify_failed"
        if phase == "ship" and ctx.get("independent_verifier"):
            return "verifier_rejected"
        if phase == "ship":
            return "hard_gate:ship_approval"
        if phase == "execute":
            return "hard_gate:scope_drift"
        if phase == "scan":
            return "hard_gate:security"
    if phase == "verify":
        return "verify_failed"
    if phase == "ship" and ctx.get("independent_verifier"):
        return "verifier_rejected"
    if phase == "execute" and not error:
        return "hard_gate:scope_drift"
    if phase == "scan":
        return "hard_gate:security"
    for kind, pat in _RECOVERABLE:
        if pat.search(text):
            return kind
    if phase == "plan":
        return "planner_format"
    return "generic_blocked"


def blocker_fingerprint(kind: str, error: str) -> str:
    norm = re.sub(r"\d+", "#", (error or "").lower())[:200]
    return hashlib.sha256(f"{kind}|{norm}".encode()).hexdigest()[:16]


def decide(*, phase: str, error: str, context: Optional[dict] = None,
           history: Optional[list] = None,
           max_attempts: int = MAX_AUTO_REPLANS) -> dict[str, Any]:
    """Decide: auto-replan with a new strategy, or stop at a hard gate.

    Never repeats a strategy id. Exhaustion is reported honestly
    after max_attempts different approaches, never silently.
    """
    history = history or []
    kind = classify_blocker(phase, error, context)
    if kind.startswith("hard_gate:"):
        return {"action": "hard_gate", "kind": kind,
                "reason": "Only the user can clear this gate."}
    if len(history) >= max_attempts:
        return {"action": "exhausted", "kind": kind,
                "reason": f"{max_attempts} different approaches tried."}
    used = {h.get("strategy_id") for h in history}
    for strategy in _STRATEGIES.get(kind, _STRATEGIES["generic_blocked"]):
        if strategy["id"] not in used:
            return {"action": "auto_replan", "kind": kind,
                    "strategy": dict(strategy),
                    "attempt": len(history) + 1,
                    "max_attempts": max_attempts,
                    "fingerprint": blocker_fingerprint(kind, error)}
    # Every strategy for this kind used: fall through to generic ones.
    for strategy in _STRATEGIES["generic_blocked"]:
        if strategy["id"] not in used:
            return {"action": "auto_replan", "kind": kind,
                    "strategy": dict(strategy),
                    "attempt": len(history) + 1,
                    "max_attempts": max_attempts,
                    "fingerprint": blocker_fingerprint(kind, error)}
    return {"action": "exhausted", "kind": kind,
            "reason": "No untried approach left for this blocker."}


def build_feedback(*, task: str, phase: str, error: str,
                   decision: dict, history: Optional[list] = None) -> str:
    """Replan instruction injected into the next attempt.

    The user's goal never changes. Only the method changes.
    """
    history = history or []
    banned = ", ".join(h.get("strategy_id", "?") for h in history) or "none"
    strategy = decision.get("strategy") or {}
    return (
        "AUTO-REPLAN: the previous approach was blocked. Do not stop, "
        "do not ask the user, and do not repeat the blocked method.\n"
        f"Original task (unchanged): {task}\n"
        f"Blocked phase: {phase}\n"
        f"Blocker: {(error or '')[:500]}\n"
        f"Already tried (banned): {banned}\n"
        f"New approach ({strategy.get('id', '?')}): "
        f"{strategy.get('instruction', '')}\n"
        "Rules: colours/design untouched. No money, delete, public, "
        "credential or scope-expansion step without user GO. Finish "
        "the whole task, then prove it with tests or exact output."
    )


def repair_acceptance_criteria(plan: dict) -> dict:
    """Drop invalid ship criteria, keep typed checks on real files.

    A folder, temp file, or path outside files_to_change can never
    pass a file check; keeping it blocks ship forever (2027-01-01
    SPG loop). Replace with file_exists on each shipped file.
    """
    if not isinstance(plan, dict):
        return plan
    files = [str(p) for p in (plan.get("files_to_change") or []) if str(p)]
    kept = []
    for ac in plan.get("acceptance_criteria") or []:
        if not isinstance(ac, dict):
            continue
        check = ac.get("check") or {}
        path = str(check.get("path") or "")
        if path and path in files and not path.endswith("/"):
            kept.append(ac)
    if kept:
        plan["acceptance_criteria"] = kept
        return plan
    plan["acceptance_criteria"] = [
        {"id": f"ac{i + 1}", "text": f"{p} exists",
         "check": {"type": "file_exists", "path": p}}
        for i, p in enumerate(files[:5])
    ]
    return plan
