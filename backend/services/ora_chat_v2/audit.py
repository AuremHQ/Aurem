"""
services/ora_chat_v2/audit.py — Admin ORA Chat rebuild, P4.

`ora_chat_actions` collection: every propose/approve/reject/execute/
fail event, logged. This is the audit trail the "Recent ORA actions"
list on the chat page reads (read-only).
"""
from __future__ import annotations

import time
import uuid


async def log_event(db, *, admin_id: str, action_id: str, params: dict,
                     proposed_by: str, event_type: str,
                     proposal_id: str | None = None,
                     approved_ts: float | None = None,
                     result: dict | None = None,
                     error: str | None = None,
                     project_id: str | None = None) -> str:
    """event_type in (proposed, approved, rejected, executed, failed).

    2026-11-29 ORA Dot P0 GitHub wiring — `project_id` is stored on
    the row when given (the proposal's session-pinned project) so the
    approve endpoint can re-resolve the repo from the proposal
    itself, never from model params. get_proposal merges rows by
    taking rows[0] and only updating event_type from later rows, so
    project_id set on the proposed row survives.
    """
    proposal_id = proposal_id or uuid.uuid4().hex[:12]
    doc = {
        "ts": time.time(),
        "admin_id": admin_id,
        "action_id": action_id,
        "params": params or {},
        "proposed_by": proposed_by,
        "event_type": event_type,
        "proposal_id": proposal_id,
        "approved_ts": approved_ts,
        "result": result,
        "error": error,
    }
    if project_id:
        doc["project_id"] = project_id
    await db.ora_chat_actions.insert_one(doc)
    return proposal_id


async def recent_actions(db, limit: int = 20) -> list:
    cur = db.ora_chat_actions.find({}, {"_id": 0}).sort("ts", -1).limit(limit)
    return [row async for row in cur]


async def recent_proposals(db, limit: int = 20) -> list:
    """One row per proposal_id — the LATEST event's status/result/error,
    sorted by that latest event's ts desc. Feeds the "Recent ORA
    actions" list (drawer panel + /admin/ora-chat), so the founder sees
    one line per decision instead of every propose/approve/execute row."""
    cur = db.ora_chat_actions.find({}, {"_id": 0}).sort("ts", 1)
    by_id: dict[str, dict] = {}
    async for row in cur:
        pid = row.get("proposal_id")
        if not pid:
            continue
        by_id.setdefault(pid, {}).update(row)
    rows = sorted(by_id.values(), key=lambda r: r.get("ts", 0), reverse=True)
    return rows[:limit]


async def get_proposal(db, proposal_id: str) -> dict | None:
    """Latest event for a proposal_id (used to fetch the pending
    action_id/params when approving/rejecting)."""
    cur = db.ora_chat_actions.find(
        {"proposal_id": proposal_id}, {"_id": 0}
    ).sort("ts", 1)
    rows = [r async for r in cur]
    if not rows:
        return None
    merged = dict(rows[0])
    for r in rows[1:]:
        merged["event_type"] = r["event_type"]
    return merged
