"""
routers/user_rollback.py — Iter 366 · User-facing rollback (REAL, not staged)

Non-admin, per-loop rollback. A Pro/Team user who just shipped a loop
can revert THEIR OWN latest ship with one call — the actual git-revert
commit is created via `services/loop_rollback.run_rollback()` in a
background task (the SAME workhorse `POST /loop/{loop_id}/rollback`
already uses).

Endpoints:
  GET  /rollback/candidates          — user's last 5 unreverted ships
  POST /rollback/revert-last-ship    — fires a real GitHub revert on
                                        the most recent unreverted loop

Guards:
  - Auth required (`current_dev`).
  - Only the loop's own `user_id` can revert it.
  - Free/Starter tier locked — Pro/Team/founder only.
  - Loop must have a persisted `commit_sha` (recorded via
    `record_shipped_commit`) and `reverted=False`.

Iter 367 (audit fix) — Previously wrote to a `rollback_trigger`
collection expecting a "deployer daemon" to pick it up. No such
daemon exists; the endpoint returned 200-success while doing nothing.
Now calls `run_rollback()` directly so a real revert commit is created
on GitHub before the client can consider the request "done".
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Header

from cto_services.auth import current_dev
from cto_services.db import require_db
from services.team_permissions import check_permission

logger = logging.getLogger("aurem.user_rollback")

router = APIRouter(prefix="/rollback", tags=["User Rollback"])


def _tier_allowed(tier: str) -> bool:
    return (tier or "").lower() in ("pro", "team", "founder")


async def _gate(authorization: Optional[str], level: str):
    """2026-09-26 P0 RBAC fix (Task 2) — every handler below used to
    read/write `user["user_id"]` (the caller's own login) directly,
    so a team member with real "loop" access on the owner's account
    got 404s on the OWNER's ships/loops instead of the account's real
    rollback candidates, while a viewer-role member could still fire
    a real GitHub revert with zero enforcement. Resolves permission
    + the effective (owner) account id in one place, and the tier
    check is against the ACCOUNT's own plan (the owner's `dev_users`
    row), never the individual caller's own tier field."""
    user = await current_dev(authorization)
    db = require_db()
    ctx = await check_permission(user, "loop", level, db=db)
    owner_id = ctx["effective_account_id"]
    if ctx["is_owner"]:
        tier = user.get("tier")
    else:
        owner_doc = await db.dev_users.find_one(
            {"user_id": owner_id}, {"_id": 0, "tier": 1, "email": 1},
        ) or {}
        from services.usage import is_founder_email
        tier = "founder" if is_founder_email(owner_doc.get("email")) else (owner_doc.get("tier") or "free")
        if tier == "founder" and not is_founder_email(owner_doc.get("email")):
            tier = "free"
    if not _tier_allowed(tier):
        raise HTTPException(403, {
            "error":  "rollback_locked",
            "tier":   tier,
            "message": ("Rollback is a Pro/Team feature. Upgrade to "
                        "revert a shipped loop with one click."),
        })
    return user, db, owner_id


@router.get("/candidates")
async def rollback_candidates(authorization: Optional[str] = Header(None)):
    """List up to 5 of the account's own recently-shipped loops that are
    eligible for a one-click revert."""
    user, db, owner_id = await _gate(authorization, "read")
    out = []
    try:
        # Iter 367 audit fix — was filtering `shipped: True` which no
        # loop_outcomes doc ever has (record_shipped_commit doesn't
        # write that field). The correct filter is unreverted rows —
        # every row in loop_outcomes IS a shipped commit by construction.
        async for d in db.loop_outcomes.find(
            {"user_id": owner_id,
             "reverted": {"$ne": True}},
            {"_id": 0, "loop_id": 1, "user_id": 1, "project_id": 1,
             "shipped_at": 1, "commit_sha": 1, "file_paths": 1,
             "repeat_touch": 1},
        ).sort("shipped_at", -1).limit(5):
            files = d.get("file_paths") or []
            out.append({
                "loop_id":     d.get("loop_id"),
                "project_id":  d.get("project_id"),
                "commit_sha":  d.get("commit_sha"),
                "summary":     (f"{len(files)} file(s) changed"
                                if files else "no files recorded"),
                "shipped_at":  d.get("shipped_at"),
                "repeat_touch": bool(d.get("repeat_touch")),
            })
    except Exception as e:
        logger.warning("rollback candidates query failed: %r", e)
    return {"candidates": out, "count": len(out)}


@router.post("/revert-last-ship")
async def revert_last_ship(
    bg: BackgroundTasks,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Reverts the account's MOST RECENT unreverted shipped loop by firing
    a REAL github_api_writer.revert_commit() via loop_rollback."""
    user, db, owner_id = await _gate(authorization, "write")

    # 1) Find latest unreverted ship for this account.
    latest = await db.loop_outcomes.find_one(
        {"user_id": owner_id, "reverted": {"$ne": True}},
        sort=[("shipped_at", -1)],
    )
    if not latest:
        raise HTTPException(404, {
            "error":   "no_recent_ship",
            "message": "No recently-shipped loop found to revert.",
        })

    loop_id    = latest.get("loop_id")
    project_id = latest.get("project_id")
    # R10 — for PR ships revert the LANDED merge commit (`merged_sha`,
    # captured from the pull_request webhook), never the pre-merge head.
    # An unmerged PR has nothing on the base branch to revert.
    pr_status = latest.get("pr_status")
    if latest.get("ship_branch") and pr_status != "merged":
        raise HTTPException(409, {
            "error": "pr_not_merged",
            "message": ("This ship is a pull request that hasn't merged"
                        + (" — it was closed without merging, so nothing landed."
                           if pr_status == "closed" else
                           " yet — close or merge the PR on GitHub instead.")),
        })
    commit_sha = latest.get("merged_sha") or latest.get("commit_sha")
    if not (loop_id and project_id and commit_sha):
        raise HTTPException(500, {
            "error": "outcome_row_incomplete",
            "message": ("The most recent ship row is missing loop_id/"
                        "project_id/commit_sha — cannot resolve revert "
                        "context. Contact support."),
        })

    # 2) Idempotence — refuse if already rolled back or in flight on
    #    the loop_sessions doc.
    sess = await db.loop_sessions.find_one(
        {"loop_id": loop_id, "user_id": owner_id},
    )
    if not sess:
        raise HTTPException(404, {
            "error":   "session_not_found",
            "message": ("Loop session missing — cannot rollback "
                        "without repo/PAT context."),
        })
    if sess.get("rollback_sha"):
        raise HTTPException(409, "Loop already rolled back")
    rb_status = sess.get("rollback_status")
    if rb_status in ("queued", "running"):
        raise HTTPException(409, "Rollback already in progress")
    if rb_status == "failed":
        raise HTTPException(
            409, "Previous rollback failed — manual intervention required",
        )

    # 3) Load project + PAT via the same helpers cto_projects uses so
    #    encryption + fallback rules stay consistent with /loop/{id}/rollback.
    proj = await db.cto_projects.find_one(
        {"project_id": project_id, "user_id": owner_id},
        {"_id": 0, "repo_index_summary": 0, "brain_text": 0,
         "repo_index_blocks": 0, "last_commit_diff": 0},
    )
    if not proj:
        raise HTTPException(404, {
            "error":   "project_not_found",
            "message": "Parent project not found — cannot resolve repo.",
        })
    # 2026-02-11 · Phase 3b (Bug 2 fix) — get_repo_token unifies PAT
    # + github_app auth so App-installed projects can rollback too.
    # 2026-06 PAT-removal — App-only, typed fail-closed errors.
    from services.pat_vault import get_repo_token_or_error
    user_token, _auth_err, _auth_detail = await get_repo_token_or_error(proj)
    if not user_token:
        raise HTTPException(403, {
            "error":   _auth_err or "app_installation_missing",
            "message": _auth_detail or
                       "Connect this repo via the AUREM GitHub App.",
        })

    # 4) Stage state + fire the REAL rollback background task.
    import time as _time
    await db.loop_sessions.update_one(
        {"loop_id": loop_id},
        {"$set": {"rollback_status":     "queued",
                  "rollback_started_at": _time.time(),
                  "rollback_commit_sha": commit_sha,
                  "rollback_triggered_by": "user_revert_last_ship"}},
    )
    from services.loop_rollback import run_rollback_bg
    bg.add_task(
        run_rollback_bg,
        db=db, loop_id=loop_id, project=proj,
        commit_sha=commit_sha, user_token=user_token,
    )
    logger.info(
        "[user_rollback] queued real revert for loop=%s user=%s sha=%s",
        loop_id, user["user_id"], commit_sha,
    )
    return {
        "ok":               True,
        "loop_id":          loop_id,
        "project_id":       project_id,
        "commit_sha":       commit_sha,
        "rollback_status":  "queued",
        "poll_hint":        f"/loop/{loop_id}",
    }
