"""Approve once, auto-approve retries in the same task scope.

Rule (2027-01-01): approval must not be asked again and again.
When the user approves a plan once, that approval covers every
retry / replan / ship attempt for the SAME task scope: same
project, same approved file set (subsets allowed, expansion not).

Hard gates always stop for the user, approval or not:
money / cost cap, delete, public release, credentials / auth,
security scan findings, and scope expansion (new files, new
project, new repo/branch).

Pure module: no DB, no LLM, no I/O.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Optional

HARD_GATES = {
    "money", "cost_cap", "delete", "public", "credentials",
    "auth", "security", "scope_expansion", "scope_drift",
}
# Gates a once-approval covers inside the approved scope.
COVERED_GATES = {"plan", "plan_retry", "retry", "replan", "ship",
                 "human_review", "confirm_ship"}


def _norm_files(files) -> list[str]:
    return sorted({str(f).strip() for f in (files or []) if str(f).strip()})


def scope_hash(*, project_id: str, files, task: str = "") -> str:
    payload = json.dumps(
        {"project_id": project_id or "", "files": _norm_files(files),
         "task": (task or "").strip()[:500]},
        sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:24]


def make_grant(*, project_id: str, files, task: str = "",
               approved_at: str = "") -> dict[str, Any]:
    """Record the user's one approval for this task scope."""
    return {
        "project_id": project_id or "",
        "files": _norm_files(files),
        "scope_hash": scope_hash(project_id=project_id, files=files,
                                 task=task),
        "approved_at": approved_at,
        "gates": sorted(COVERED_GATES),
    }


def decide(grant: Optional[dict], *, gate: str, project_id: str = "",
           files=None) -> dict[str, Any]:
    """Auto-approve this gate, or stop for the user.

    Returns {"action": "auto_approve"|"ask_user", "reason": str}.
    """
    gate = (gate or "").strip().lower()
    if gate in HARD_GATES:
        return {"action": "ask_user",
                "reason": f"Hard gate ({gate}) always needs the user."}
    if gate not in COVERED_GATES:
        return {"action": "ask_user",
                "reason": f"Gate ({gate or 'unknown'}) is not covered."}
    if not grant:
        return {"action": "ask_user",
                "reason": "No approval yet for this task."}
    if (grant.get("project_id") or "") != (project_id or ""):
        return {"action": "ask_user",
                "reason": "Different project than the approved one."}
    approved_files = set(grant.get("files") or [])
    asked_files = set(_norm_files(files))
    if asked_files and not asked_files.issubset(approved_files):
        extra = sorted(asked_files - approved_files)
        return {"action": "ask_user",
                "reason": "Scope expanded beyond approved files: "
                          + ", ".join(extra[:5])}
    return {"action": "auto_approve",
            "reason": "Already approved once for this task scope."}
