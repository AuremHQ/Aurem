"""services/loop_rollback.py — Iter 329 · Deploy 3-A · Iter 330 · SSE

Real, non-force-push, history-preserving revert of a loop's shipped
GitHub commit. Wires the same `github_api_writer.revert_commit`
workhorse used by `cto_projects._run_rollback_via_api` so the loop-
mode revert produces a **new commit** on the branch (revert of the
target SHA), not a force-push.

Why this exists: pre-Iter-329, `ShipConfirmModal`'s Rollback button
was dead-clickable for every loop-mode ship (it pointed at
`/cto/tasks/{task_id}/rollback`, but loop mode never creates a
`cto_tasks` row). The button silently did nothing. This module +
the new `POST /loop/{loop_id}/rollback` route give loop-mode a REAL
rollback path for the first time.

Iter 330 · SSE Integration
--------------------------
Rollback progress now emits onto the same SSE plumbing ship events
use — via `sse_replay_buffer.record()` + `loop_sessions.last_event`
Mongo write. Consumers (frontend `OperationHistory`) reopen the
existing `GET /loop/{loop_id}/stream` after ship-terminal and the
engine=None Mongo-poll branch delivers rollback events with
`phase="rollback"`.

Architectural note (documented after cross-checking loop_engine
lifecycle): the LoopEngine has already **self-deregistered** from
`_LIVE` by the time rollback fires (loop is COMPLETED). Therefore
`eng.lookup(loop_id).queue` is NOT available for rollback — the
live-queue path is impossible. The record+last_event path IS the
only viable delivery mechanism, and it's the same fallback the
existing `/stream` endpoint already uses for cross-worker cases.

Public surface:
    run_rollback(db, loop_id, project, commit_sha, user_token) → None
        Background-task worker. Fire-and-forget; persists progress
        onto `loop_sessions.rollback_*` fields AND emits SSE events.
        Never raises.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Optional

from services.bg_safe import safe_bg
from services.project_versions import mark_rolled_back

logger = logging.getLogger(__name__)


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _emit_rollback_event(
    db,
    loop_id: str,
    step: int,
    total_steps: int,
    message: str,
    data: Optional[dict] = None,
    state_str: str = "executing",
) -> None:
    """Iter 330 · rollback SSE emit.

    Uses the same wire shape as ship events (`_new_event` in
    loop_engine.py) so frontend consumers can flow both through
    the same `/loop/{id}/stream` endpoint, differentiating only
    by `phase == "rollback"`.

    Delivery mechanism (per Iter 330 architecture note above):
      1. sse_replay_buffer.record() — synchronous ring-buffer store
         with seq assignment, so reconnecting clients replay any
         missed rollback events via Last-Event-ID.
      2. loop_sessions.last_event Mongo write — so the /stream
         endpoint's engine=None Mongo-poll branch picks up
         rollback events every ~2s (cross-worker friendly).

    Never raises: rollback correctness must never depend on the
    telemetry channel being healthy. `pass`-on-exception mirrors
    the fail-open discipline the engine itself uses.
    """
    if db is None:
        return
    try:
        # Import lazily to avoid circular imports (loop_engine imports
        # things that indirectly touch this module's caller chain).
        from services.loop_engine import _new_event, LoopState
        from services import sse_replay_buffer as _sse_buf

        # Map string → LoopState enum member. Fallback keeps us fail-
        # open if the caller passes an unknown value.
        state_enum = {
            "executing": LoopState.EXECUTING,
            "completed": LoopState.COMPLETED,
            "failed":    LoopState.FAILED,
        }.get((state_str or "executing").lower(), LoopState.EXECUTING)

        ev = _new_event(
            loop_id=loop_id,
            state=state_enum,
            phase="rollback",
            step=step,
            total_steps=total_steps,
            message=message,
            data=data or {},
        )
        # (1) replay buffer — sync API returns (seq, id_str); we
        # don't need the return values here, they're used by the
        # /stream endpoint when it builds the SSE `id:` line.
        try:
            _sse_buf.record(loop_id, ev)
        except Exception as e:                                  # noqa: BLE001
            logger.debug("[loop-rollback %s] replay record failed: %r",
                         loop_id, e)

        # (2) Mongo last_event — same field the ship pipeline writes
        # via _persist_session; /stream's engine=None poll reads
        # this every ~2s and streams changes to the client.
        try:
            await db.loop_sessions.update_one(
                {"loop_id": loop_id},
                # 2026-08-27 — TTL fix: real BSON Date (was `_iso()`
                # string — the `loop_sessions.updated_at` TTL index
                # (365d) never expired rows touched by this SSE-emit
                # path during rollback).
                {"$set": {"last_event": ev,
                          "updated_at": datetime.now(timezone.utc)}},
            )
        except Exception as e:                                  # noqa: BLE001
            logger.debug("[loop-rollback %s] last_event write failed: %r",
                         loop_id, e)
    except Exception as e:                                      # noqa: BLE001
        # Absolute fail-open: SSE emit must NEVER break rollback.
        logger.debug("[loop-rollback %s] emit skipped: %r", loop_id, e)


async def _set_fields(db, loop_id: str, **fields) -> None:
    """Merge-set rollback_* fields onto the loop_sessions doc."""
    if db is None:
        return
    try:
        await db.loop_sessions.update_one(
            {"loop_id": loop_id},
            {"$set": fields},
        )
    except Exception as e:                                  # noqa: BLE001
        logger.warning("[loop-rollback %s] persist failed: %r", loop_id, e)


async def _log_step(db, loop_id: str, step: str, status: str = "info") -> None:
    """Append a step to rollback_steps array on the loop doc.
    Also mirrors as a loop_run_log entry for cross-collection audit."""
    if db is None:
        return
    try:
        await db.loop_sessions.update_one(
            {"loop_id": loop_id},
            {"$push": {"rollback_steps": {
                "step":   step,
                "status": status,
                "ts":     time.time(),
            }}},
        )
        # Iter 329 · new loop_run_log kind — captured in SYSTEM_INVENTORY
        # via the auto-append on next boot.
        await db.loop_run_log.insert_one({
            "loop_id":    loop_id,
            "phase":      "rollback",
            "kind":       "loop_rollback_step",
            "step":       step,
            "status":     status,
            # 2026-08-27 — TTL fix: real BSON Date (was `time.time()`
            # float — the `loop_run_log.created_at` TTL index never
            # expired these rows).
            "created_at": datetime.now(timezone.utc),
        })
    except Exception as e:                                  # noqa: BLE001
        logger.debug("[loop-rollback %s] log_step failed: %r", loop_id, e)


async def run_rollback(
    db,
    loop_id:    str,
    project:    dict,
    commit_sha: str,
    user_token: str,
    author_name:  Optional[str] = None,
    author_email: Optional[str] = None,
) -> None:
    """Perform the real GitHub revert. Runs as a BackgroundTask kicked
    from the router. NEVER raises — persists a `rollback_status=failed`
    row on any exception.

    Iter 386 · Error-Handling-Item-1: this function is also invoked via
    FastAPI `BackgroundTasks.add_task` from three routers (loop.py,
    user_rollback.py, admin_qa.py→rollback_manager.py). A `@safe_bg`
    outer envelope (see `run_rollback_bg` alias below) guarantees any
    exception that leaks past the internal try/except (e.g. a DB write
    failure while persisting the failed-state row itself) is still
    captured by Sentry with `kind=bg_task_failed` instead of vanishing
    into the FastAPI background-runner void.
    """
    from services.github_api_writer import revert_commit as gh_api_revert

    owner  = project.get("github_owner") or project.get("owner")
    repo   = project.get("github_repo")  or project.get("repo")
    branch = project.get("branch", "main")

    def _scrub(s: str) -> str:
        # Never let PAT leak into stored errors.
        return (s or "").replace(user_token or "", "***PAT***") \
            if user_token else (s or "")

    # Iter 330 · running step counter for SSE emits. Total is unknown
    # up front (gh_api_revert fires its own progress callbacks) so we
    # bump `total` to match `step` on every call — frontend sees an
    # honest running count instead of a fake percentage. The final
    # terminal emit carries the true final count.
    _step_ctr = {"n": 0}

    async def _prog(step: str, status: str = "info"):
        await _log_step(db, loop_id, step, status)
        # Iter 330 — mirror onto SSE. Fail-open by design.
        _step_ctr["n"] += 1
        n = _step_ctr["n"]
        await _emit_rollback_event(
            db=db, loop_id=loop_id,
            step=n, total_steps=n,
            message=step,
            data={"status": status},
            state_str="executing",
        )

    await _set_fields(
        db, loop_id,
        rollback_status="running",
        rollback_started_at=time.time(),
        rollback_commit_sha=commit_sha,
    )

    # Pillar 1 (2026-06) — rollback_attempts ledger row for the legacy
    # git-revert path (snapshot-based path writes its own rows in
    # services/rollback_two_phase.py).
    import uuid as _uuid
    _attempt_id = f"rba_{_uuid.uuid4().hex[:16]}"
    try:
        _sess = await db.loop_sessions.find_one(
            {"loop_id": loop_id}, {"pre_ship_snapshot_id": 1}) or {}
        await db.rollback_attempts.insert_one({
            "attempt_id":     _attempt_id,
            "snapshot_id":    _sess.get("pre_ship_snapshot_id"),
            "mechanism":      "git_revert",
            "initiated_by":   f"loop_rollback:{loop_id}",
            "target_commit":  commit_sha,
            "result":         "running",
            "failure_reason": None,
            "timestamp":      _iso(),
        })
    except Exception as _le:  # noqa: BLE001
        logger.warning("[loop-rollback %s] ledger insert failed: %r",
                       loop_id, _le)

    async def _ledger_final(result: str, **extra):
        try:
            await db.rollback_attempts.update_one(
                {"attempt_id": _attempt_id},
                {"$set": {"result": result, "finished_at": _iso(), **extra}},
            )
        except Exception as _le:  # noqa: BLE001
            logger.warning("[loop-rollback %s] ledger update failed: %r",
                           loop_id, _le)

    try:
        await _prog("kicking off revert via github api", "info")
        # Resolve real dev identity if not passed in.
        if not author_name or not author_email:
            try:
                from services.git_identity import resolve_git_identity
                author_name, author_email = await resolve_git_identity(
                    db, project.get("user_id") or "",
                )
            except Exception as e:                          # noqa: BLE001
                logger.debug(
                    "[loop-rollback %s] identity resolve failed: %r",
                    loop_id, e,
                )
                author_name = author_name or "AUREM"
                author_email = author_email or "cto@aurem.dev"

        result = await gh_api_revert(
            owner=owner, repo=repo, branch=branch, token=user_token,
            commit_sha=commit_sha, progress=_prog,
            author_name=author_name, author_email=author_email,
        )
        rb_sha = result.get("sha") or ""
        rb_full_sha = result.get("full_sha") or rb_sha
        rb_html_url = result.get("html_url") or (
            f"https://github.com/{owner}/{repo}/commit/{rb_sha}"
            if rb_sha else None
        )

        # T2/R10 fix (2026-08-30) — the ref-advance PATCH inside
        # revert_commit() already returned 2xx, but per the founder's
        # own spec this is not enough: bounded-poll (≤10 attempts /
        # ~60s) to CONFIRM the new commit is actually reachable at
        # `branch`'s HEAD before reporting "done". A verification
        # failure must never be reported as success.
        await _prog("verifying revert landed on branch head…", "info")
        from services.github_api_writer import verify_branch_head as _verify_head
        verify = await _verify_head(owner, repo, branch, rb_full_sha, user_token)
        if not verify.get("verified"):
            reason = (
                f"Revert commit {(rb_sha or '')[:7]} was pushed to GitHub but could "
                f"not be confirmed as {branch}'s HEAD within 60s (last observed HEAD: "
                f"{(verify.get('last_sha') or 'unknown')[:7]}). It may still be "
                f"in-flight — check https://github.com/{owner}/{repo}/commit/{rb_full_sha} "
                f"before retrying (retrying blindly risks a duplicate revert commit)."
            )
            await _set_fields(
                db, loop_id,
                rollback_status="failed",
                rollback_candidate_sha=rb_full_sha,
                rollback_verified=False,
                rollback_error=reason,
                rollback_completed_at=time.time(),
            )
            await _prog(f"❌ {reason}", "error")
            await _ledger_final("failed", failure_reason=reason[:500])
            try:
                from services.trust_surface_events import log_trust_event
                await log_trust_event(
                    db, "ship_rollback_failed",
                    user_id=project.get("user_id") or "",
                    project_id=project.get("project_id"),
                    loop_id=loop_id, reason="verify_timeout",
                    candidate_sha=rb_full_sha,
                )
            except Exception as e:                          # noqa: BLE001
                logger.debug("[loop-rollback %s] trust event failed: %r", loop_id, e)
            _n = _step_ctr["n"]
            await _emit_rollback_event(
                db=db, loop_id=loop_id,
                step=_n, total_steps=_n,
                message="Rollback failed — could not verify revert landed",
                data={"error": reason, "status": "error",
                      "candidate_sha": rb_full_sha},
                state_str="failed",
            )
            return

        await _set_fields(
            db, loop_id,
            rollback_status="done",
            rollback_sha=rb_sha,
            rollback_verified=True,
            rollback_html_url=rb_html_url,
            rollback_completed_at=time.time(),
        )
        # Part 2c B2 — Project Versions. This is the ONE existing
        # function that reverts a merged ship (shared by the G12
        # admin path and the R10 user one-click path) — mark the
        # corresponding version row rolled_back HERE, at the single
        # point a revert is actually CONFIRMED landed, rather than
        # building any new rollback logic. Best-effort, never raises.
        await mark_rolled_back(db, loop_id=loop_id)
        # SIM (2026-12-01) — the rolled-back fix is a failed attempt:
        # record the SIM entry behind the reverted commit as
        # reverted, so the same proposal is not re-proposed without
        # a new reason. Best-effort, never raises.
        try:
            from services.ora_fix_learning import (
                sim_record_revert_for_commit,
            )
            await sim_record_revert_for_commit(
                db, commit_sha,
                "rollback of %s completed (revert commit %s)"
                % (commit_sha[:7], (rb_sha or "")[:7]))
        except Exception as e:                              # noqa: BLE001
            logger.debug("[loop-rollback %s] SIM record skipped: %r",
                         loop_id, e)
        await _prog(f"reverted → {(rb_sha or '')[:7]}", "success")
        await _ledger_final("success", restored_commit_sha=rb_sha)
        # ORA Brain Part 4, F2 — objective outcome signal: a completed
        # rollback is the strongest possible negative signal and MUST
        # override any earlier positive outcome (pr_merged,
        # tests_passed, …) already attached to this loop's brain_calls
        # rows — see attach_outcome_for_task's precedence rule. loop_id
        # is the same identifier current_surface_context() falls back
        # to as task_id, so this reaches the rows from the ORIGINAL
        # fix/ship, in a completely separate request/background task.
        try:
            from services.brain_gateway import attach_outcome_for_task
            await attach_outcome_for_task(
                db, task_id=loop_id, outcome="rolled_back",
                user_id=project.get("user_id"),
            )
        except Exception as e:                              # noqa: BLE001
            logger.debug("[loop-rollback %s] brain outcome attach "
                         "skipped: %r", loop_id, e)
        # Iter 330 · terminal SSE emit — carries state="completed"
        # which the frontend consumer uses to close its OperationHistory
        # live-op card and add it to the collapsed history stack. Also
        # carries commit_sha + html_url so the UI can link to the revert.
        _n = _step_ctr["n"]
        await _emit_rollback_event(
            db=db, loop_id=loop_id,
            step=_n, total_steps=_n,
            message=f"Rollback finished — reverted to {(rb_sha or '')[:7]}",
            data={
                "commit_sha": rb_sha,
                "html_url":   rb_html_url,
                "status":     "success",
            },
            state_str="completed",
        )
        logger.info(
            "[loop-rollback %s] SUCCESS · reverted %s → %s",
            loop_id, commit_sha, rb_sha,
        )
    except Exception as e:                                  # noqa: BLE001
        safe = _scrub(str(e))
        logger.exception("[loop-rollback %s] failed", loop_id)
        await _ledger_final("failed", failure_reason=safe[:500])
        await _prog(f"❌ {safe}", "error")
        await _set_fields(
            db, loop_id,
            rollback_status="failed",
            rollback_error=safe,
            rollback_completed_at=time.time(),
        )
        # Iter 330 · terminal SSE emit — carries state="failed"
        # + the scrubbed error string so the frontend can display it
        # without needing a second Mongo poll.
        _n = _step_ctr["n"]
        await _emit_rollback_event(
            db=db, loop_id=loop_id,
            step=_n, total_steps=_n,
            message="Rollback failed",
            data={"error": safe, "status": "error"},
            state_str="failed",
        )



# ── Iter 386 · Error-Handling-Item-1 · BG-task safety envelope ─────────
#
# `run_rollback` above has its own broad try/except that persists
# `rollback_status=failed` on any exception. That's the FIRST line of
# defence — user-visible state is always well-defined.
#
# `run_rollback_bg` is the SECOND line of defence: if the DB write that
# persists the "failed" row itself throws (Mongo down, pymongo write-
# concern timeout, etc.) the inner except body will re-raise. Without
# this outer wrapper that exception would be caught by FastAPI's
# BackgroundTasks runner and dropped on the floor — never reaching
# Sentry.
#
# `safe_bg` wraps sync + async transparently; `run_rollback` is async
# so the returned wrapper is also async. Callers that need the raw,
# throw-if-broken version (unit tests, `asyncio.create_task` inside
# `rollback_manager` where the exception is surfaced by the task's
# `.exception()` accessor) should keep importing `run_rollback`.
# Router `bg.add_task` sites SHOULD import `run_rollback_bg` instead.
run_rollback_bg = safe_bg(run_rollback)