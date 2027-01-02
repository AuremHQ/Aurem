"""
services/loop_engine.py — Iter 212m-60 (Loop Mode Phase B)

Production state machine for ORA's 5-phase loop pipeline:

    PLAN → EXECUTE → VERIFY → SCAN → SHIP

Reliability guarantees (G1–G5 from the founder's spec):
  G1 no silent failures   — every exception is caught, logged to the
                            `loop_errors` collection, and surfaced as
                            an SSE event with `requires_user_action`.
  G2 no infinite loops    — each phase has a hard time budget; on
                            timeout we transition to PAUSED_FOR_USER.
  G3 resume capability    — `resume_stale()` is called on boot and
                            picks up any EXECUTING/VERIFYING session
                            whose `updated_at` is more than 2 minutes
                            old.  Picks resume from the last completed
                            step; never restarts from scratch.
  G4 idempotent writes    — `record_backup(loop_id, file, content)`
                            stores the pre-write copy in
                            `loop_backups`; `rollback(loop_id)`
                            restores everything on abort.  (Phase C
                            wires this into the actual file-write
                            path.)
  G5 context preservation — `LoopContext` is a typed dict carried
                            across phases and serialised into Mongo
                            on every transition, so every LLM call
                            sees the full history of what the loop
                            has done.

This module is the brain only — it never calls fastapi.  The thin
router in `routers/loop.py` is the HTTP surface; this file is the
SSE-streaming orchestrator that the router awaits.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import socket
import time
from datetime import datetime, timezone
from enum import Enum
from typing import AsyncIterator, Optional

# 2026-08-26 — safe mechanical extraction (zero logic change): standalone
# helpers that don't touch LoopEngine's internal state or the module-level
# `_LIVE` registry, moved to services/loop_engine_helpers.py to shrink this
# file. Re-exported here so every existing bare-name call site inside
# LoopEngine's methods (and resume_stale/sweep_expired_awaiting_confirmations
# below, which stay in this file) keep resolving them unchanged. See PRD.md
# 2026-08-26 entry — the LoopEngine class itself is a separate future item.
from services.loop_engine_helpers import (
    PLAN_TTL_S,  # noqa: F401 — re-export (public constant)
    _now, _iso, _new_event,
    _persist_session, _log_error, _save_plan, _td,
    record_backup, load_session, _commit_message,
    _run_security_scan, _run_diff_security_scan,
    rollback, new_loop_id,  # noqa: F401 — public facade (tests/callers use loop_engine.rollback / new_loop_id)
)
from core.boundaries import coerce
from core.errors import ContractError

# P1H extraction (2026-11-25) — plan-phase LLM adapter moved verbatim
# to services/loop_engine_plan.py; re-exported here so every existing
# bare-name call site keeps resolving unchanged.
from services.loop_engine_plan import (
    PLAN_LLM_TIMEOUT_S,  # noqa: F401 — re-export (plan-phase LLM timeout)
    _CostCapPaused, _generate_plan,
)

_PID = os.getpid()

# P1g — durable job queue: worker identity stamped on every claimed
# job record so a later worker can tell "running HERE" from "owner
# dead". Best-effort hostname; the pid alone is enough on one host,
# the hostname disambiguates across hosts sharing one Mongo.
try:
    _WORKER_ID = f"{socket.gethostname()}:{_PID}"
except Exception:                                        # noqa: BLE001
    _WORKER_ID = f"unknown:{_PID}"

# 2026-08-27 — "Show the Outcome, Never the Engine" P0c. `_narrate()`'s
# own design invariant #4 says live-feed text must be plain-language,
# but never enforced it — this is that enforcement, a defense-in-depth
# backstop on top of fixing known call sites directly (e.g. _do_scan).
# Deliberately narrow: only known internal codenames/jargon, never a
# broad path-stripping regex (a narration legitimately says "Committing
# N file(s) to {owner}/{repo}" — the user's OWN repo name, not leaked
# engine machinery). "Vanguard" is DELIBERATELY EXCLUDED from this
# list — see ci_check_machinery_leak_copy.py's investigation: it is
# the product's own public, marketed feature name (landing page,
# security-scan UI all show it openly), not an internal codename.
_ENGINE_LEAK_PATTERNS = [
    (re.compile(r"\be2b\b", re.IGNORECASE), "sandbox"),
    (re.compile(r"\bdisabled by admin\b", re.IGNORECASE), "unavailable right now"),
]


def _strip_engine_leak_tokens(text: str) -> str:
    for pattern, replacement in _ENGINE_LEAK_PATTERNS:
        text = pattern.sub(replacement, text)
    return text

# ─── SIM (Self-Improvement Memory) — 2026-12-01 ─────────────────────────
#
# Loop heals are attempts like any other fix: begin_attempt BEFORE
# the healer runs (predicted fixed first), record_outcome AFTER
# verification with the MEASURED numbers (re-scan / re-verify).
# No block is enforced inside the engine — in-run retries are by
# design (MAX_SELF_HEALS rounds); the block lives at the propose
# doors (finding_fix_applier + fix_triage). All helpers are
# best-effort and never raise.

def _sim_begin(problem, change, rationale, predicted, proposal_id):
    """begin_attempt, best-effort. Returns the entry or None."""
    try:
        from services import sim as _sim
        return _sim.begin_attempt(problem, change, rationale, predicted,
                                  proposal_id=proposal_id)
    except Exception:  # noqa: BLE001
        return None


def _sim_outcome(entry, observed, status):
    """record_outcome, best-effort. Returns True when appended."""
    if entry is None:
        return False
    try:
        from services import sim as _sim
        return bool(_sim.record_outcome(entry["id"], observed, status))
    except Exception:  # noqa: BLE001
        return False


def _sim_sig(text):
    """Short stable hash of free text (proposal identity)."""
    import hashlib as _hashlib
    return _hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]


def _sim_rule_code(error_text):
    """First linter rule code in free text (E402, F841, ...) else
    'lint' — the recurring-problem key for verify heals."""
    match = re.search(r"\b([A-Z]\d{3})\b", error_text or "")
    return match.group(1) if match else "lint"

logger = logging.getLogger(__name__)

# Phase budgets in seconds (G2). Iter 212m-131 — Re-balanced after deep
# RCA found the verify storm: 5 files × 3 internal retries × ~25s self-
# heal LLM = ~375s which always blew the previous 180s budget, causing
# the phase to be auto-restarted twice for a total of ~9 min of WASTED
# work (same files, same LLM calls, same failure). Two changes:
#   1. Verify budget raised to 360s — covers MAX_SELF_HEALS=2 attempts
#      across up to 6 files realistically (~5×30s + lint overhead).
#   2. Execute budget raised to 420s for the same reason — 8 files at
#      LOOP_EXECUTE_PER_FILE_TIMEOUT_S=60s × ceil(8/3 parallelism) = 180s
#      worst case, plus diagnose-first overhead.
# The auto-restart MAX_PHASE_RESTARTS is also now ONE (not two) so a
# stuck phase doesn't burn 3× the time before _fail() — false hope
# is worse than honest failure.
PHASE_TIMEOUTS_S: dict[str, int] = {
    "plan":      120,
    "execute":   420,
    "verify":    360,
    "scan":      180,
    "ship":      120,
    "self_heal": 180,
}
# Iter 212m-131 — One restart is enough. A phase that times out twice
# in a row was wasting 3×budget worth of time without making progress
# (see bug #2 + #7 in iter 131 RCA — phase coroutines re-run from
# scratch with the same context every restart). Cutting to 1 restart
# bounds the worst case at 2×budget.
MAX_PHASE_RESTARTS = 1
# Iter 364 — Total wall-clock cap on the EXECUTE→VERIFY→SCAN→SHIP
# pipeline. Belt-and-suspenders on top of per-phase budgets so a
# pathological restart-chain (execute 420s × 2 + verify 360s × 2 …)
# can never eat >30 min of wall-clock. On breach we _fail() the loop
# with resume_reason="total_budget_exceeded" so the frontend + Guard
# 19 stuck-detector can identify the class.
LOOP_TOTAL_BUDGET_S = int(os.environ.get("LOOP_TOTAL_BUDGET_S", "1800"))
# PLAN_LLM_TIMEOUT_S lives in services/loop_engine_plan.py (P1H
# extraction) and is re-exported above; _generate_plan is its only user.
# A session whose Mongo doc hasn't been updated in this long while in
# EXECUTING/VERIFYING is treated as orphaned by resume_stale().
# Iter 308 — MUST be strictly greater than any phase's own timeout,
# otherwise the reaper can kill a legitimately-progressing phase before
# its own `_with_budget` timeout fires. The largest phase budget is
# `execute` at 420 s; +60 s safety margin.
STALE_AFTER_S = max(PHASE_TIMEOUTS_S.values()) + 60
# Iter 308 v2 — Hard startup invariant so a future engineer bumping
# any PHASE_TIMEOUTS_S entry without adjusting STALE_AFTER_S gets a
# LOUD import-time failure instead of a silent regression. This
# `assert` runs when `loop_engine` is first imported by main.py,
# guaranteeing prod can never boot with a broken invariant.
assert STALE_AFTER_S > max(PHASE_TIMEOUTS_S.values()), (
    f"STALE_AFTER_S ({STALE_AFTER_S}s) must exceed the largest "
    f"phase budget ({max(PHASE_TIMEOUTS_S.values())}s) — otherwise "
    "the resume_stale reaper can kill a legitimately-progressing "
    "phase (iter 308 root cause of the 2.5-hr stuck-execute bug)."
)
# P1g — durable job queue (Mongo `loop_sessions.job`, no new store).
# The session doc already persists state, but carries no liveness:
# a healthy pipeline refreshes `updated_at` every ≤6 s (the
# `_with_budget` heartbeat `_emit`s), yet `resume_stale()` only
# rescues docs stale for STALE_AFTER_S (480 s) — so after a worker
# restart a mid-execution loop 404s for up to ~8 min, and a loop
# that dies mid-plan is never rescued at all (PLANNING isn't in the
# rescue set). The job record fixes both: `confirm()`/`start()`
# claim it BEFORE the background task starts, the owner refreshes
# `job.heartbeat_at` every JOB_HEARTBEAT_S, and a job whose
# heartbeat is older than JOB_STALE_AFTER_S is provably ownerless.
# 90 s = 3 missed 30 s beats (a live worker cannot miss 3 — the
# heartbeat only awaits a sleep + one small update_one), and far
# below STALE_AFTER_S, so the fast path can never fire on a live
# worker while the 480 s legacy path still covers pre-upgrade docs
# that have no job record at all.
JOB_HEARTBEAT_S = int(os.environ.get("LOOP_JOB_HEARTBEAT_S", "30"))
JOB_STALE_AFTER_S = int(os.environ.get("LOOP_JOB_STALE_AFTER_S", "90"))
assert JOB_STALE_AFTER_S > JOB_HEARTBEAT_S * 2, (
    f"JOB_STALE_AFTER_S ({JOB_STALE_AFTER_S}s) must exceed 2x "
    f"JOB_HEARTBEAT_S ({JOB_HEARTBEAT_S}s) — otherwise one slow "
    "heartbeat tick orphans a live worker."
)
assert JOB_STALE_AFTER_S < STALE_AFTER_S, (
    f"JOB_STALE_AFTER_S ({JOB_STALE_AFTER_S}s) must be below "
    f"STALE_AFTER_S ({STALE_AFTER_S}s) — otherwise the job-lease "
    "fast path rescues nothing sooner than the legacy reaper."
)
# Iter 212m-172 — Awaiting-confirmation / paused-for-user auto-expiry.
# A loop that sits in AWAITING_CONFIRMATION or PAUSED_FOR_USER for more
# than AWAITING_CONFIRM_MAX_S is auto-cancelled, its lock released,
# and the user sees a clean "Loop expired" state on next fetch instead
# of a silent hang.  Envelope-tunable so PROD can widen the window.
AWAITING_CONFIRM_MAX_S = int(
    os.getenv("LOOP_AWAITING_CONFIRM_MAX_S", "600")  # 10 min default
)
# Iter 212m-131 — Self-heal cap. SOURCE OF TRUTH for the verify inner
# loop. The old code had MAX_VERIFY_RETRIES=3 + MAX_SELF_HEALS=2 with
# a fragile "attempt >= MAX_SELF_HEALS + 1" check that worked ONLY
# because the constants happened to align (3 == 2+1). Now: one cap,
# one loop, no coincidence.
MAX_SELF_HEALS = 2
# Iter 212m-131 — Per-self-heal-call timeout. The old `self_heal()`
# in loop_verify.py had NO timeout — a stalled LLM streaming response
# could hang the entire verify phase until the OUTER 360s budget
# tripped. 60s is generous; LLM_HTTP_TIMEOUT_S is already 25s + we
# allow one retry inside the LLM service.
SELF_HEAL_LLM_TIMEOUT_S = 60
# Iter 212m-131 — Engine silence watchdog. If no SSE event has been
# emitted in this long mid-phase, we emit a synthetic `engine_silent`
# event so the frontend's heartbeat dot doesn't lie about progress.
ENGINE_SILENT_WARN_S = 45
# PLAN_TTL_S (24 h loop_plans TTL) is defined in loop_engine_helpers and
# re-exported via the import block above.
# Iter 278 — heartbeat cadence during slow single-file LLM generation.
# Named constant (not a magic literal) so future tuning is greppable
# and CI-invariants can lock the value against silent regressions.
# 6s pairs with the frontend LoopLiveFeed's 10s gap threshold — at
# most one keepalive shows before real progress or the gap fallback.
HEARTBEAT_INTERVAL_S = 6.0


class LoopState(str, Enum):
    IDLE                   = "idle"
    PLANNING               = "planning"
    AWAITING_CONFIRMATION  = "awaiting_confirmation"
    EXECUTING              = "executing"
    VERIFYING              = "verifying"
    SCANNING               = "scanning"
    SHIPPING               = "shipping"
    SELF_HEALING           = "self_healing"
    PAUSED_FOR_USER        = "paused_for_user"
    COMPLETED              = "completed"
    FAILED                 = "failed"
    ABORTED                = "aborted"
    # Iter 212m-172 — Auto-expiry state.  Distinct from ABORTED so
    # the UI can render "Loop expired — restart if you still want to
    # run it" instead of "Loop cancelled by user".
    EXPIRED                = "expired"


# _CostCapPaused lives in services/loop_engine_plan.py (P1H extraction)
# and is re-exported above.


# ─── P1g — durable job queue: orphan test + CAS reconcile ─────────
# States in which a pipeline (or the plan phase) can be in flight.
# IDLE is deliberately absent: start() stamps PLANNING before it
# claims, so a durable doc never legitimately sits in IDLE.
_JOB_RUNNING_STATES = frozenset({
    LoopState.PLANNING.value,
    LoopState.EXECUTING.value,
    LoopState.VERIFYING.value,
    LoopState.SCANNING.value,
    LoopState.SHIPPING.value,
    LoopState.SELF_HEALING.value,
})


def _coerce_utc(value) -> Optional[datetime]:
    """Motor returns naive UTC datetimes; treat naive as UTC so
    lease comparisons never raise TypeError (naive vs aware)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    return None


def _job_is_orphaned(doc: dict, now: Optional[datetime] = None) -> bool:
    """Pure predicate: is this session's owner provably dead?

    * Job record present + status running: orphaned iff the owner's
      heartbeat is older than JOB_STALE_AFTER_S (or missing — a
      claim always writes one, so a missing heartbeat means the
      claim never completed).
    * Job already marked orphaned: still orphaned (re-reconcile is
      idempotent).
    * No job record (pre-upgrade doc): same bar `resume_stale()`
      has always used — `updated_at` older than STALE_AFTER_S.
    * Any other state: never orphaned (terminal/paused docs are
      owned by nobody and need no rescue; refusing here is what
      keeps a FAILED loop from being resurrected).
    """
    if not isinstance(doc, dict):
        return False
    if doc.get("state") not in _JOB_RUNNING_STATES:
        return False
    now = now or _now()
    job = doc.get("job") or {}
    if isinstance(job, dict):
        if job.get("status") == "orphaned":
            return True
        if job.get("status") == "running":
            hb = _coerce_utc(job.get("heartbeat_at"))
            return hb is None or hb < now - _td(JOB_STALE_AFTER_S)
    upd = _coerce_utc(doc.get("updated_at"))
    return upd is not None and upd < now - _td(STALE_AFTER_S)


def _job_final_status(state: LoopState) -> str:
    """Job-record status for a pipeline that just stopped owning the
    loop. Terminal states keep their name; a pause keeps the loop
    retryable ("paused"); anything else means the task vanished
    without a clean ending ("interrupted")."""
    if state in _TERMINAL:
        return state.value
    if state in {LoopState.AWAITING_CONFIRMATION, LoopState.PAUSED_FOR_USER}:
        return "paused"
    return "interrupted"


async def _reconcile_orphaned_job(db, doc: dict) -> Optional[dict]:
    """Atomically reconcile one orphaned session. Returns the
    reconciled doc, or None when the doc isn't orphaned (any more).

    * Mid-pipeline orphan → PAUSED_FOR_USER with
      resume_reason="worker_restart_mid_loop": the plan + context
      are durable, so the user retries via the existing
      pause-response path, which re-runs the pipeline from
      EXECUTE (the established retry semantics — true mid-phase
      resume is NOT attempted: phases aren't idempotent across
      restarts, see MAX_PHASE_RESTARTS).
    * Mid-plan orphan → FAILED with
      resume_reason="worker_restart_mid_plan": no plan exists yet
      (the plan-complete persist flips the state to
      AWAITING_CONFIRMATION), so there is nothing to resume and
      retrying would run EXECUTE with plan=None. The loop stays
      visible (no 404), the lock is released, the user starts
      fresh. The router's terminal guard turns a retry into a
      409 `loop_terminal` instead of a misleading 404.

    The staleness predicate is IN the update filter (CAS), so two
    workers racing to reconcile — or a live owner heartbeating
    late — cannot both win: a live owner has a fresh heartbeat
    AND a fresh updated_at, so neither $or branch matches it.
    """
    if not isinstance(doc, dict):
        return None
    loop_id = doc.get("loop_id")
    state = doc.get("state")
    if not loop_id or state not in _JOB_RUNNING_STATES:
        return None
    now = _now()
    if not _job_is_orphaned(doc, now):
        return None
    phase = doc.get("phase") or "?"
    if state == LoopState.PLANNING.value:
        target_state = LoopState.FAILED.value
        resume_reason = "worker_restart_mid_plan"
        message = ("Server restarted while drafting the plan; the "
                   "run did not finish — start a fresh loop.")
    else:
        target_state = LoopState.PAUSED_FOR_USER.value
        resume_reason = "worker_restart_mid_loop"
        message = (f"Server restarted mid-{phase}; session paused — "
                   "retry when ready.")
    rescue_event = _new_event(
        loop_id, LoopState(target_state), phase,
        step=0, total_steps=5, message=message,
        requires_user_action=True,
        data={"sub_step": "rescued_stale", "rescued": True,
              "resume_reason": resume_reason},
    )
    res = await db.loop_sessions.update_one(
        {"loop_id": loop_id, "state": state,
         "$or": [
             {"job.heartbeat_at": {"$lt": now - _td(JOB_STALE_AFTER_S)}},
             {"updated_at": {"$lt": now - _td(STALE_AFTER_S)}},
         ]},
        {"$set": {"state": target_state,
                  "resume_reason": resume_reason,
                  "updated_at": now,
                  "last_event": rescue_event,
                  "job.status": "orphaned"}},
    )
    if (getattr(res, "modified_count", 0) or 0) == 0:
        return None
    await _log_error(
        db, loop_id, phase,
        "Server restarted mid-loop; session paused."
        if target_state == LoopState.PAUSED_FOR_USER.value
        else "Server restarted mid-plan; loop failed.",
    )
    if target_state == LoopState.FAILED.value:
        # No plan to retry: release the concurrent-loop lock so a
        # fresh /loop/start on the same project succeeds at once
        # (best-effort — the lock TTL clears it anyway).
        try:
            from services.loop_safety import release_loop_lock
            await release_loop_lock(
                db, doc.get("project_id") or "_no_project",
                doc.get("user_id") or "", loop_id,
            )
        except Exception:                              # noqa: BLE001
            pass
    return await load_session(db, loop_id)


# ─── Resume after crash (G3) ──────────────────────────────────────────

async def resume_stale(db) -> int:
    """Iter 308 v2 — Called every 60 s by main.py's background sweeper
    (previously ONLY at startup, which is what allowed the 2.5 hr
    stuck-execute prod bug to fester). Find any session stuck in
    EXECUTING/VERIFYING/SCANNING whose `updated_at` is older than
    STALE_AFTER_S and flip it to PAUSED_FOR_USER with a clear message.

    Iter 308 v3 — MUST ALSO PERSIST `last_event` with the rescue signal,
    otherwise cross-worker SSE clients polling Mongo's `last_event`
    field never see the rescue (they keep seeing the stale
    "EXECUTE START" for the rest of eternity, which is exactly what
    the founder's screenshot showed for 2.5 hours). Every rescue now
    writes a real event dict into `last_event` with:
      * state       = paused_for_user
      * phase       = the frozen phase (execute / verify / scan / ship)
      * message     = human-readable "server restarted mid-loop"
      * data.rescued = true (frontend flag)
      * requires_user_action = true (unlocks the retry CTA)

    Returns the count of sessions that were rescued.

    P1g — fast path first: a session with a claimed job
    (`loop_sessions.job.status == "running"`) whose owner's
    heartbeat is older than JOB_STALE_AFTER_S is rescued on
    this tick — including PLANNING, which the legacy path never
    covered. A mid-plan orphan fails (no plan exists to resume);
    a mid-pipeline orphan pauses for retry. The legacy
    `updated_at` path below is unchanged for pre-upgrade docs
    with no job record.
    """
    # P1g — fast path: a claimed job whose owner missed 3 heartbeats
    # is provably dead NOW (a live pipeline heartbeats every
    # JOB_HEARTBEAT_S and _emits every ≤6 s). Rescue it on this
    # tick instead of waiting out STALE_AFTER_S (480 s). Runs
    # first: the legacy query below only matches running states,
    # so a doc rescued here (now PAUSED/FAILED) can't be
    # double-counted. This runs on the first housekeeping tick at
    # startup (main.py `_loop_housekeeping`), so this IS the
    # startup reconciliation for running jobs.
    rescued = 0
    _job_cutoff = _now() - _td(JOB_STALE_AFTER_S)
    async for doc in db.loop_sessions.find({
        "state": {"$in": [LoopState.PLANNING.value,
                          LoopState.EXECUTING.value,
                          LoopState.VERIFYING.value,
                          LoopState.SCANNING.value,
                          LoopState.SHIPPING.value,
                          LoopState.SELF_HEALING.value]},
        "job.status": "running",
        "job.heartbeat_at": {"$lt": _job_cutoff},
    }):
        if await _reconcile_orphaned_job(db, doc) is not None:
            rescued += 1
    cutoff = _now() - _td(STALE_AFTER_S)
    async for doc in db.loop_sessions.find({
        "state": {"$in": [LoopState.PLANNING.value,
                          LoopState.EXECUTING.value,
                          LoopState.VERIFYING.value,
                          LoopState.SCANNING.value,
                          LoopState.SHIPPING.value,
                          LoopState.SELF_HEALING.value]},
        "updated_at": {"$lt": cutoff},
    }):
        loop_id = doc.get("loop_id")
        if doc.get("state") == LoopState.PLANNING.value:
            # P1g — a plan-less legacy orphan fails honestly (see
            # _reconcile_orphaned_job); never pause a loop whose
            # retry would run EXECUTE with plan=None.
            if await _reconcile_orphaned_job(db, doc) is not None:
                rescued += 1
            continue
        frozen_phase = doc.get("phase") or "?"
        rescue_event = _new_event(
            loop_id,
            LoopState.PAUSED_FOR_USER,
            frozen_phase,
            step=0,
            total_steps=5,
            message=(f"Server restarted mid-{frozen_phase}; "
                     "session paused — retry when ready."),
            requires_user_action=True,
            data={"sub_step": "rescued_stale",
                  "rescued":  True,
                  "resume_reason": "server_restart_mid_loop"},
        )
        await db.loop_sessions.update_one(
            {"loop_id": loop_id},
            {"$set": {"state": LoopState.PAUSED_FOR_USER.value,
                      "resume_reason": "server_restart_mid_loop",
                      "updated_at":  _now(),
                      "last_event":  rescue_event}},
        )
        await _log_error(
            db, loop_id, frozen_phase,
            "Server restarted mid-loop; session paused.",
        )
        rescued += 1
    if rescued:
        logger.info("loop_engine: rescued %d stale session(s)", rescued)
    return rescued


# ─── Iter 212m-172 — Auto-expiry sweeper for user-paused loops ──────

async def sweep_expired_awaiting_confirmations(db) -> int:
    """Auto-expire loops that have been PAUSED waiting for a user
    decision for longer than AWAITING_CONFIRM_MAX_S.

    A user-paused loop that never gets confirmed holds the loop_lock
    for its (project_id, user_id) tuple forever — blocking fresh
    `/loop/start` calls for up to STALE_S.  The founder QA repeatedly
    hit "loop_already_running" with no active pipeline actually doing
    work.

    Design:
      • state IN (awaiting_confirmation, paused_for_user) AND
        updated_at older than the cutoff.
      • Flip to EXPIRED with resume_reason="awaiting_confirmation_timeout".
      • Release the (project_id, user_id) loop_lock so a new /start on
        the same project succeeds on the next request.
      • Return the count for the caller to log.

    Called every 60 s by the lifespan background task.  Also safe to
    call ad-hoc from tests.
    """
    cutoff = _now() - _td(AWAITING_CONFIRM_MAX_S)
    expired = 0
    try:
        cursor = db.loop_sessions.find({
            "state": {"$in": [
                LoopState.AWAITING_CONFIRMATION.value,
                LoopState.PAUSED_FOR_USER.value,
            ]},
            "updated_at": {"$lt": cutoff},
        })
    except Exception as e:
        logger.warning("sweep_expired_awaiting_confirmations: cursor open failed: %r", e)
        return 0
    async for doc in cursor:
        loop_id     = doc.get("loop_id") or ""
        user_id     = doc.get("user_id") or ""
        project_id  = doc.get("project_id") or None
        try:
            await db.loop_sessions.update_one(
                {"loop_id": loop_id},
                {"$set": {
                    "state":         LoopState.EXPIRED.value,
                    "resume_reason": "awaiting_confirmation_timeout",
                    "updated_at":    _now(),
                }},
            )
            # Best-effort lock release.  If loop_safety fails to import
            # (test env), the loop_lock TTL will still clear it after
            # STALE_S — this is just to make it prompt.
            #
            # 2026-08-27 · I1 fix — this call was missing `loop_id`
            # (release_loop_lock() requires 4 positional args: db,
            # project_id, user_id, loop_id). Every call here raised
            # TypeError, silently swallowed by the except below, so the
            # sweep NEVER actually released the lock on a real expiry —
            # the user was blocked from starting a new loop on the same
            # project for up to STALE_S (15 min). `loop_id` is already
            # in scope from the cursor doc a few lines up.
            try:
                from services.loop_safety import release_loop_lock
                await release_loop_lock(db, project_id, user_id, loop_id)
            except Exception as _e:
                logger.debug("release_loop_lock on expired loop failed: %r", _e)
            await _log_error(
                db, loop_id, doc.get("phase", "?"),
                "Awaiting-confirmation timeout — loop auto-expired.",
            )
            # Drop from in-process registry so a follow-up lookup
            # doesn't rehydrate a stale engine.
            _LIVE.pop(loop_id, None)
            expired += 1
        except Exception as e:
            logger.warning(
                "sweep_expired_awaiting_confirmations: update failed for %s: %r",
                loop_id, e,
            )
    if expired:
        logger.info(
            "loop_engine: expired %d awaiting_confirmation session(s)",
            expired,
        )
    return expired


# ─── The engine class ────────────────────────────────────────────────

class LoopEngine:
    """One instance per loop run.  Owns the event queue, the state
    transitions, and the LLM/tool calls."""

    def __init__(self, db, loop_id: str, user_id: str,
                 project_id: Optional[str], user_message: str,
                 bin_ctx=None, session_id: Optional[str] = None,
                 source_findings: Optional[list] = None,
                 mode: Optional[str] = None):
        self.db = db
        self.loop_id = loop_id
        self.user_id = user_id
        self.project_id = project_id
        self.user_message = user_message
        # Part XIII · 2(a) — review mode threaded from /loop/start
        # (swift / pro / maxx, same vocabulary as /chat/stream).
        # None = full Council, exactly as before this change — no new
        # engine behaviour is invented here; the mode is accepted,
        # stored, persisted (see _doc) and restored on rehydrate so
        # single-model routing can read it.
        self.mode = (mode or "").strip().lower() or None
        # 2026-08-27 · P2 — Plan↔Scan Consistency Contract. When this
        # loop was started by resolving a confirmatory reply ("yes")
        # against a prior scan's findings (see services/
        # intent_grounding.py), those EXACT findings ride along here so
        # `_do_plan` can block a plan that drifts onto files the scan
        # never flagged, instead of trusting the planner LLM's re-
        # derivation from prose.
        self.source_findings = source_findings
        # Iter 339d — chat session this loop belongs to. At terminal we
        # persist a compact user+assistant turn pair into
        # db.chat_sessions so loop runs survive a page reload.
        self.session_id = session_id
        self._chat_turns_saved = False
        # Iter 212m-169 — BINContext is the single source of truth for
        # this loop's user + project + PAT + is_founder flag.  Built
        # ONCE at the router entry point (see routers/loop.py) and
        # never re-fetched from the DB inside the pipeline.  Older
        # code paths that still call self.user_id / self.project_id
        # are kept for backward compat but any NEW code MUST read
        # from self.bin_ctx.
        self.bin_ctx = bin_ctx
        self.state = LoopState.IDLE
        self.phase = "idle"
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        # G5 context — accreted across phases, dumped to Mongo on each
        # transition so resume gets the full picture.
        self.context: dict = {
            "original_request":      user_message,
            "plan":                  None,
            "files_changed":         [],
            "errors_encountered":    [],
            "self_heals_performed":  [],
            "verification_results":  {},
            "scan_results":          {},
            "commit":                None,
        }
        self._cancelled = False
        # Iter 364 — wall-clock start marker for total-budget guard
        # and Phase-3 loop_execution_log duration_s field.
        self._started_at: float = time.time()
        # Iter 364 — Maxx / parallel-agent flags. Set from the router
        # when the request specifies them; logged into
        # loop_execution_log on terminal.
        self.used_maxx: bool = False
        self.used_parallel_agents: bool = False
        self.agent_count: int = 0
        # Iter 332 — stall detector ring: last N narration keys. If the
        # same 3-key sequence repeats twice back-to-back, auto-abort.
        self._narration_ring: list = []
        # Iter 212m-131 — Hold a strong reference to the pipeline task
        # so the asyncio GC can't reap it mid-flight. The old code
        # called `asyncio.create_task(self._run_pipeline())` in
        # `confirm()` and dropped the result — Python 3.11's docs
        # explicitly warn that "the event loop only keeps weak refs
        # to tasks" and a long-running task without an owning
        # reference can disappear during GC. We now own it on `self`
        # AND `cancel()` actually cancels it instead of just setting
        # a flag the inner phases check between LLM calls.
        self._pipeline_task: Optional[asyncio.Task] = None
        # P1g — durable job record (Mongo `loop_sessions.job`).
        # `_job` mirrors the persisted job subdocument: claimed
        # BEFORE a background task starts, refreshed by the
        # heartbeat while it runs, released to its final status
        # when the task ends. Empty until claimed; `_doc()` omits
        # the key while empty so unclaimed engines change nothing.
        self._job: dict = {}
        self._job_heartbeat_task: Optional[asyncio.Task] = None
        # Last event timestamp — used by the silence watchdog to
        # detect a phase coroutine that is technically "running" but
        # not emitting any progress.
        self._last_event_at: float = time.time()
        # ── Iter 328 · Deploy 2 — in-memory pre-execution content cache.
        # Populated during EXECUTE from the `current` file body fetched
        # for the parliament prompt. Used by _do_ship to compute the
        # per-file line-diff summary that ShipPendingCard renders
        # BEFORE the founder approves the ship. NOT persisted to Mongo
        # (context row bloat + PAT-adjacent data hygiene) — falls back
        # to `original_bytes_by_path` byte-delta after cross-worker
        # rehydration.
        self._orig_content_cache: dict[str, str] = {}


    # ── Auto-replan (2027-01-01) ────────────────────────────────────
    # A blocked approach replans itself with a different strategy and
    # continues. Manual "try a different approach" is not required.
    # Hard gates (cost/auth/security/scope/human/ship approval) still
    # pause for the user. Decision logic: services/loop_auto_replan.
    def _auto_replan_decision(self, phase: str, error: str) -> dict:
        from services.loop_auto_replan import decide
        return decide(phase=phase, error=error or "",
                      context={**self.context,
                               "_state": self.state.value},
                      history=self.context.get("auto_replan_history") or [])

    # ── Approve once (2027-01-01) ───────────────────────────────────
    # One approval covers every retry/replan/ship in the same task
    # scope. Hard gates (money/delete/public/credentials/security/
    # scope expansion) still stop. Logic: services/loop_approval_once.
    def _record_approval_once(self) -> None:
        from services.loop_approval_once import make_grant
        plan = self.context.get("plan") or {}
        self.context["approval_once"] = make_grant(
            project_id=self.project_id or "",
            files=plan.get("files_to_change") or [],
            task=self.context.get("original_request") or self.user_message,
            approved_at=_iso())

    def _approval_once_decision(self, gate: str, files=None) -> dict:
        from services.loop_approval_once import decide
        return decide(self.context.get("approval_once"), gate=gate,
                      project_id=self.project_id or "", files=files)

    async def _apply_auto_replan(self, phase: str, error: str,
                                 decision: dict) -> str:
        from services.loop_auto_replan import (
            build_feedback, repair_acceptance_criteria)
        strategy = decision.get("strategy") or {}
        history = list(self.context.get("auto_replan_history") or [])
        history.append({
            "phase": phase, "kind": decision.get("kind"),
            "strategy_id": strategy.get("id"),
            "fingerprint": decision.get("fingerprint"),
            "error": (error or "")[:300], "ts": _iso(),
        })
        self.context["auto_replan_history"] = history
        feedback = build_feedback(
            task=self.context.get("original_request") or self.user_message,
            phase=phase, error=error or "", decision=decision,
            history=history[:-1])
        self.context["auto_replan_feedback"] = feedback
        plan = self.context.get("plan")
        if isinstance(plan, dict):
            repair_acceptance_criteria(plan)
            bullets = list(plan.get("bullets") or [])
            bullets.append(
                f"Auto-replan {decision.get('attempt')}/"
                f"{decision.get('max_attempts')}: "
                f"{strategy.get('instruction', '')}")
            plan["bullets"] = bullets
            plan["auto_replan"] = {
                "attempt": decision.get("attempt"),
                "strategy_id": strategy.get("id"),
                "kind": decision.get("kind")}
            self.context["plan"] = plan
        # Clean scratch so the new approach is not poisoned by the old.
        self.context["submitted_files"] = []
        self.context["files_changed"] = []
        self.context["verification_results"] = {}
        self.context["scan_results"] = {}
        self.context.pop("error_code", None)
        self.context.pop("independent_verifier", None)
        self.state = LoopState.SELF_HEALING
        self.phase = "self_heal"
        await _persist_session(self.db, self._doc())
        await self._emit(
            LoopState.SELF_HEALING, "self_heal",
            message=("That way did not work. Trying a better way "
                     "automatically…"),
            data={"kind": "auto_replan", "phase": phase,
                  "attempt": decision.get("attempt"),
                  "max_attempts": decision.get("max_attempts"),
                  "strategy_id": strategy.get("id"),
                  "blocker_kind": decision.get("kind")},
        )
        return feedback

    # ── Public API ────────────────────────────────────────────────────
    async def start(self) -> AsyncIterator[dict]:
        """Run PLAN → wait for confirmation event → continue.  This is
        an async generator so the router can stream events directly to
        the client."""
        # P1g — claim the durable job record BEFORE any background
        # work, so the loop is visible in Mongo from the first
        # persist even if this worker dies mid-plan. State is
        # stamped PLANNING first: a durable doc must never sit in
        # IDLE (the reconciler only rescues in-flight states).
        self.state = LoopState.PLANNING
        self.phase = "plan"
        await self._claim_job("plan")
        try:
            await self._emit(LoopState.PLANNING, "plan",
                             message="Reading the request and drafting a plan…")
            _original_message = self.user_message
            while True:
                try:
                    from services.loop_token_ledger import loop_call_context
                    async with loop_call_context(
                        loop_id=self.loop_id, phase_tag="plan",
                        user_id=self.user_id,
                    ):
                        await asyncio.wait_for(
                            self._do_plan(),
                            timeout=PHASE_TIMEOUTS_S["plan"],
                        )
                    break
                except _CostCapPaused as e:
                    await self._pause_for_cost_cap("plan", e.message)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:                      # noqa: BLE001
                    _msg = (str(e) if isinstance(e, (RuntimeError, asyncio.TimeoutError))
                            else f"{e!r}")
                    if isinstance(e, asyncio.TimeoutError):
                        _msg = (f"Planner timed out after "
                                f"{PHASE_TIMEOUTS_S['plan']}s")
                    if "timed out" in _msg:
                        await self._record_timeout_stat()
                    _decision = self._auto_replan_decision("plan", _msg)
                    if _decision.get("action") != "auto_replan":
                        # The raw error goes to the log; the user gets plain words.
                        logger.warning("[loop %s] plan failed: %r", self.loop_id, e)
                        from services.loop_engine_plan import plan_failure_message
                        await self._fail("plan", (
                            f"Plan generation exceeded the {PHASE_TIMEOUTS_S['plan']}s "
                            "budget and was stopped. Try again — or rephrase with a "
                            "shorter, more specific request."
                        ) if isinstance(e, asyncio.TimeoutError) else plan_failure_message(e))
                        break
                    _feedback = await self._apply_auto_replan(
                        "plan", _msg, _decision)
                    self.state = LoopState.PLANNING
                    self.phase = "plan"
                    self.user_message = (
                        f"{_original_message}\n\n{_feedback}")
            self.user_message = _original_message
        finally:
            # Plan work is done (awaiting confirmation, failed, or
            # paused) — or start() itself blew up. Either way the
            # lease ends here: stop the heartbeat and mark the job
            # record (terminal → its state, awaiting → "paused").
            # Without this, a start() crash would leak a heartbeat
            # task that keeps refreshing a dead loop's lease.
            await self._release_job()
        # The plan phase ends in AWAITING_CONFIRMATION; the router waits
        # for the user to POST /confirm.  Yield buffered events here.
        while not self.queue.empty():
            yield await self.queue.get()

    # ── Phase 1 — Plan ────────────────────────────────────────────────
    async def _do_plan(self) -> None:
        """Generate the plan via the existing LLM service.  We import
        lazily so this module stays unit-testable without the full app
        bootstrap.

        Iter 212m-115 safety #1 — PAT pre-flight. We validate the
        user's GitHub token at the START of the loop (before spending
        LLM tokens) so an expired/revoked PAT fails-fast in <2 s
        instead of crashing at SHIP after Plan + Execute + Verify +
        Scan have completed. Only runs when project_id is set."""
        if self.project_id:
            try:
                proj = await self.db.cto_projects.find_one(
                    {"project_id": self.project_id, "user_id": self.user_id},
                    {"_id": 0, "github_owner": 1, "github_repo": 1,
                     "github_branch": 1, "github_token": 1,
                     "auth_method": 1, "installation_id": 1, "user_id": 1},
                )
                if proj and proj.get("github_owner") and proj.get("github_repo"):
                    # 2026-06 PAT-removal — App-only preflight with honest,
                    # method-correct errors. A NETWORK failure is retryable
                    # and must never be presented as a revoked connection.
                    from services.pat_vault import get_repo_token_or_error
                    token, _auth_err, _auth_detail = (
                        await get_repo_token_or_error(proj)
                    )
                    if _auth_err:
                        await self._fail("plan",
                                         f"GitHub App auth failed "
                                         f"({_auth_err}): {_auth_detail}")
                        return
                    if token:
                        from services.loop_safety import validate_github_token
                        ok, err = await validate_github_token(
                            proj["github_owner"], proj["github_repo"], token,
                        )
                        if not ok and err == "network_error":
                            await self._fail(
                                "plan",
                                "GitHub is unreachable right now (network "
                                "timeout). This is temporary — your repo "
                                "connection is fine. Retry in a moment.",
                            )
                            return
                        if not ok:
                            await self._fail(
                                "plan",
                                f"GitHub auth preflight failed ({err}). "
                                "Check the GitHub App installation for "
                                "this repo, then retry.",
                            )
                            return
            except Exception as e:                          # noqa: BLE001
                # Preflight is best-effort. Don't block the loop on
                # an unexpected error in the preflight code itself.
                logger.warning("[loop %s] PAT preflight skipped: %r",
                               self.loop_id, e)

        plan = await _generate_plan(
            self.user_id, self.project_id, self.user_message,
        )

        # ── Iter 322 — Plan-phase latency profile persistence ──────
        # `_generate_plan` attaches `_profile` with per-segment
        # wall-clock (graph refresh vs repo map read vs LLM call).
        # Persist to loop_run_log so the speed-diagnostic dashboard
        # can identify where the 21s went in loop_678eea28436c4e-
        # class incidents. Stripped from `plan` before shipping to
        # the frontend so the approval card stays clean.
        try:
            _prof = None
            if isinstance(plan, dict):
                _prof = plan.pop("_profile", None)
            if _prof:
                await self.db.loop_run_log.insert_one({
                    "loop_id":     self.loop_id,
                    "user_id":     self.user_id,
                    "project_id":  self.project_id,
                    "kind":        "plan_latency_profile",
                    "profile":     _prof,
                    "ts":          _iso(),
                    # 2026-08-27 — TTL fix: real BSON Date so
                    # `loop_run_log.created_at` TTL index (90d) can
                    # actually expire this row (previously missing).
                    "created_at":  _now(),
                })
        except Exception as e:                          # noqa: BLE001
            logger.debug(
                "[loop %s] plan latency profile persistence "
                "skipped (non-fatal): %r", self.loop_id, e,
            )

        # ── Iter 289 — Plan-phase path grounding diagnostic ─────────
        # The plan prompt says "Do NOT invent paths" but nothing
        # ENFORCES it. If loop_1f8/loop_bff class of failures had the
        # planner emitting paths that do not exist in the connected
        # repo, we currently discover it only when Parliament produces
        # 0 files (or worse, silently creates orphan files). Compute
        # the intersection of the plan's files_to_change against the
        # repo map and attach `ungrounded_paths` + `known_paths` to
        # the plan so the approval UI + audit log carry the evidence.
        # This is diagnostic-only in this iter — it does NOT block —
        # so a legitimate "create new file" plan still works. But it
        # ends the "did the LLM invent paths?" ambiguity for good.
        try:
            if self.project_id and isinstance(plan, dict):
                plan_paths = [str(p).strip() for p in
                              (plan.get("files_to_change") or [])
                              if str(p).strip()]
                if plan_paths:
                    from services.repo_map import build_repo_map as _brm
                    _rm = await _brm(self.db, self.project_id, self.user_id)
                    map_text = (_rm or {}).get("map_text") or ""
                    known: set[str] = set()
                    for line in map_text.splitlines():
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        # Each map line begins with "<path> [<layer>] · ..."
                        head = line.split(" ", 1)[0]
                        if head:
                            known.add(head)
                    ungrounded = [p for p in plan_paths if p not in known]
                    plan["ungrounded_paths"] = ungrounded
                    plan["known_paths_count"] = len(known)
                    if ungrounded:
                        logger.warning(
                            "[loop %s] PLAN grounding — %d/%d paths not in "
                            "repo map (may be new files or hallucinations): %s",
                            self.loop_id, len(ungrounded), len(plan_paths),
                            ungrounded[:8],
                        )
                        try:
                            await self.db.loop_run_log.insert_one({
                                "loop_id":    self.loop_id,
                                "user_id":    self.user_id,
                                "project_id": self.project_id,
                                "kind":       "plan_ungrounded_paths",
                                "plan_paths":       plan_paths,
                                "ungrounded_paths": ungrounded,
                                "known_paths_count": len(known),
                                "ts":         _iso(),
                                "created_at": _now(),
                            })
                        except Exception as e:                # noqa: BLE001
                            logger.debug(
                                "[loop %s] plan-grounding audit write "
                                "failed (non-fatal): %r",
                                self.loop_id, e,
                            )
        except Exception as e:                                # noqa: BLE001
            # Never block Plan on a grounding hiccup — this is
            # strictly additive. Log and continue.
            logger.debug(
                "[loop %s] plan-grounding check skipped: %r",
                self.loop_id, e,
            )

        # ── 2026-08-27 · P2 — Plan↔Scan Consistency Contract ─────────
        # When this loop was started from a resolved scan confirmation
        # (self.source_findings set by services/intent_grounding.py),
        # enforce IN CODE — not by prompt alone — that every planned
        # file cites a real finding from that scan. A planned file with
        # no citable finding BLOCKS the plan here, before the user ever
        # sees an "awaiting approval" card for the wrong files. This is
        # the direct fix for the transcript bug: a plan that silently
        # targeted 4 files the scan never flagged and dropped 6 of 9
        # findings with no visible trace.
        if self.source_findings and isinstance(plan, dict):
            from services.plan_scan_contract import (
                check_plan_scan_consistency, render_mismatch_message,
            )
            coverage = check_plan_scan_consistency(plan, self.source_findings)
            plan["scan_coverage"] = coverage
            if coverage["mismatched_files"]:
                finding_files = sorted({
                    f.get("filepath") for f in self.source_findings
                    if f.get("filepath")
                })
                try:
                    from services import loop_audit_log as _lal
                    await _lal.log(
                        self.db, loop_id=self.loop_id, phase="plan",
                        kind="plan_scan_mismatch",
                        verdict=_lal.VERDICT_FAIL,
                        detail={"mismatched_files": coverage["mismatched_files"],
                                "finding_files": finding_files},
                    )
                except Exception:
                    pass
                await self._fail(
                    "plan",
                    render_mismatch_message(coverage["mismatched_files"], finding_files),
                )
                return

        self.context["plan"] = plan
        await _save_plan(self.db, self.loop_id, plan)

        # ── Iter 272 Feature 1.1 — freeze the task spec BEFORE the
        # user's confirmation. The frozen snapshot is what the
        # independent verifier (Iter 272 Feature 1.3) will judge the
        # final diff against. Fixing agents must not see or mutate
        # this row for the rest of the run.
        try:
            from services import loop_task_specs as _lts
            await _lts.freeze(
                self.db,
                loop_id=self.loop_id,
                task_id=getattr(self, "task_id", None),
                user_id=self.user_id,
                project_id=self.project_id,
                user_message=self.user_message,
                plan=plan,
            )
        except Exception as e:                                # noqa: BLE001
            # Never block the pipeline on a spec-freeze failure — but
            # DO surface it in the audit log so it's visible.
            logger.warning("[loop %s] task spec freeze failed: %r",
                           self.loop_id, e)
            try:
                from services import loop_audit_log as _lal
                await _lal.log(
                    self.db, loop_id=self.loop_id, phase="plan",
                    kind="task_spec_freeze",
                    verdict=_lal.VERDICT_WARN,
                    detail={"error": repr(e)},
                )
            except Exception:
                pass

        self.state = LoopState.AWAITING_CONFIRMATION
        self.phase = "plan"
        await _persist_session(self.db, self._doc())
        await self._emit(
            LoopState.AWAITING_CONFIRMATION, "plan",
            step=1, total_steps=5,
            message="Plan ready — awaiting your approval.",
            data={"plan": plan},
            requires_user_action=True,
        )

    # ── Confirmation handler (router calls this) ─────────────────────
    async def confirm(self, approved: bool, feedback: str = "") -> None:
        # 2026-08-27 · Restart-loop honesty fix — [Restart loop] on the
        # D1 Expired card used to be UI-only (never resubmitted). This
        # reuses the confirm gate itself: an EXPIRED session still has
        # its plan/context (dumped to Mongo on every transition, see
        # G5 above) and its lock already released — revive it back to
        # AWAITING_CONFIRMATION so the SAME plan re-presents; the user
        # must still press Confirm again for real (no auto-execute).
        if self.state == LoopState.EXPIRED and approved:
            from services.loop_safety import acquire_loop_lock
            ok, existing = await acquire_loop_lock(
                self.db, self.project_id or "_no_project", self.user_id, self.loop_id)
            if not ok:
                raise ValueError(
                    f"project busy with loop {(existing or {}).get('loop_id')}")
            self.state = LoopState.AWAITING_CONFIRMATION
            _plan_files = (self.context.get("plan") or {}).get(
                "files_to_change") or []
            if self._approval_once_decision(
                    "plan_retry", _plan_files)["action"] != "auto_approve":
                await _persist_session(self.db, self._doc())
                await self._emit(
                    LoopState.AWAITING_CONFIRMATION, "plan",
                    message="Plan restored — review and confirm to continue.",
                    data={"plan": self.context.get("plan"), "revived": True})
                return
            # Already approved once in this scope: fall through and
            # continue without asking again.
        if self.state != LoopState.AWAITING_CONFIRMATION:
            raise ValueError(
                f"cannot confirm in state {self.state.value}",
            )
        if not approved:
            self.state = LoopState.ABORTED
            await _persist_session(self.db, self._doc())
            await self._emit(LoopState.ABORTED, "plan",
                             message=f"Loop cancelled by user: {feedback}")
            return
        # Approve once: this approval covers retries in this scope.
        self._record_approval_once()
        # Iter 212m-117 — Trust-level branching.
        # L1: Plan-only — skip Execute/Verify/Scan/Ship and mark COMPLETED.
        # L2: Standard pipeline with manual Ship gate (default).
        # L3: Pipeline with auto-ship (skips the manual confirmation pause).
        try:
            from routers.trust_level import get_user_trust_level  # arch: allow-router-import — router owns the canonical trust ladder
            level = await get_user_trust_level(self.db, self.user_id)
        except Exception:
            level = "L2"
        self.context["trust_level"] = level
        if level == "L1":
            self.state = LoopState.COMPLETED
            self.phase = "plan"
            await _persist_session(self.db, self._doc())
            try:
                from services.loop_safety import release_loop_lock
                await release_loop_lock(
                    self.db, self.project_id or "_no_project",
                    self.user_id, self.loop_id,
                )
            except Exception:
                pass
            await self._emit(
                LoopState.COMPLETED, "plan",
                step=1, total_steps=5,
                message="L1 report-only mode — plan ready, no code changes will be written. "
                        "Upgrade to L2 in Settings to execute the plan.",
                data={"trust_level": "L1",
                      "plan": self.context.get("plan")},
            )
            return
        # L2 + L3 — fire the EXECUTE phase as a background task.
        # Iter 212m-131 — bug #1 fix: HOLD the task reference on
        # `self` so the asyncio GC can't reap it. The old code
        # dropped the create_task() return value, which Python's
        # docs explicitly warn against ("the event loop only keeps
        # weak refs to tasks"). Add a done-callback to also clear
        # the ref on completion so we don't leak a Task per loop.
        # P1g — claim the durable job record BEFORE the pipeline
        # task starts. If the persist fails, confirm() raises and
        # NO task is created: a pipeline without a durable record
        # is exactly the orphan this fix removes.
        await self._claim_job("pipeline")
        task = asyncio.create_task(self._run_pipeline())
        self._pipeline_task = task

        def _on_pipeline_done(t: asyncio.Task) -> None:
            self._pipeline_task = None
            # Surface a truly unhandled exception as a FAILED event —
            # _run_pipeline wraps its own logic in try/except, but a
            # bug in the wrapper itself or an exception raised during
            # _fail() would otherwise be invisible.
            if not t.cancelled() and t.exception():
                exc = t.exception()
                logger.error(
                    "[loop %s] pipeline task crashed unhandled: %r",
                    self.loop_id, exc,
                )
                # Best-effort emit — we're not in an async context here.
                try:
                    self.queue.put_nowait(_new_event(
                        self.loop_id, LoopState.FAILED, self.phase or "?",
                        message=f"Pipeline crashed: {exc!r}",
                        requires_user_action=True,
                    ))
                except Exception:
                    pass
        task.add_done_callback(_on_pipeline_done)

    async def _run_pipeline(self) -> None:
        """EXECUTE → VERIFY → SCAN → SHIP, each wrapped in its own
        timeout + try/except so G1 + G2 hold.

        Iter 212m-131 — explicit CancelledError handling. When
        `cancel()` runs `task.cancel()`, this will be raised into
        whichever phase coroutine is currently awaiting. We let it
        propagate cleanly (no _fail() — cancel != failure) so the
        loop's terminal state reflects the user's intent (ABORTED,
        not FAILED). The user already saw the ABORTED event from
        cancel() itself.

        Iter 364 — Wrapped in a total wall-clock guard
        (LOOP_TOTAL_BUDGET_S, default 1800s) so a pathological
        restart-chain across phases cannot exceed 30 min end-to-end.
        On breach we mark FAILED with resume_reason="total_budget_
        exceeded" so downstream (Guard 19 stuck-loop counter) can
        pick it up."""
        try:
            await asyncio.wait_for(
                self._run_pipeline_inner(),
                timeout=LOOP_TOTAL_BUDGET_S,
            )
        except asyncio.TimeoutError:
            logger.error(
                "[loop %s] total wall-clock budget %ss exceeded — "
                "failing loop",
                self.loop_id, LOOP_TOTAL_BUDGET_S,
            )
            try:
                await self.db.loop_sessions.update_one(
                    {"loop_id": self.loop_id},
                    {"$set": {"resume_reason": "total_budget_exceeded"}},
                )
            except Exception:
                pass
            await self._fail(
                self.phase or "pipeline",
                f"Loop exceeded total {LOOP_TOTAL_BUDGET_S}s wall-clock "
                "budget and was auto-stopped. Break the task into a "
                "smaller change and try again.",
            )
        except asyncio.CancelledError:
            # Bubble up so the Task transitions to cancelled state.
            # cancel() has already persisted ABORTED + emitted the
            # event, so nothing more to do here.
            logger.info("[loop %s] pipeline task cancelled cleanly", self.loop_id)
            raise
        finally:
            # P1g — the pipeline task is done (completed / failed /
            # cancelled): stop the job heartbeat and mark the job
            # record with the engine's final state. Runs even when
            # the task was cancelled — cancel() already persisted
            # ABORTED, so the record lands as "aborted".
            await self._release_job()

    # ── P1g — durable job queue ──────────────────────────────────────
    async def _claim_job(self, phase: str) -> None:
        """Persist the durable job record BEFORE the background task
        starts, then start the lease heartbeat.

        The record lives on the session doc (`loop_sessions.job` —
        no new collection): status "running", this worker's id,
        claim + heartbeat timestamps, and the phase being run.
        A worker restart leaves exactly this record behind, which
        is what lets another worker tell a dead owner from a live
        one. Raises if the persist fails — the caller must NOT
        start the task then (confirm() propagates the raise before
        create_task; start() fails before any plan work).
        """
        now = _now()
        self._job = {
            "status":       "running",
            "worker_id":    _WORKER_ID,
            "claimed_at":   now,
            "heartbeat_at": now,
            "phase":        phase,
        }
        try:
            await _persist_session(self.db, self._doc())
        except Exception:
            self._job = {}
            raise
        self._job_heartbeat_task = asyncio.create_task(
            self._job_heartbeat_loop(),
        )

    async def _job_heartbeat_loop(self) -> None:
        """Refresh `job.heartbeat_at` every JOB_HEARTBEAT_S while a
        claimed task is in flight. Stops itself the moment the
        lease is lost (tick returns False) so a reconciled-away
        loop is never kept "alive" by a stale owner."""
        try:
            while True:
                await asyncio.sleep(JOB_HEARTBEAT_S)
                if not await self._job_heartbeat_tick():
                    return
        except asyncio.CancelledError:
            raise

    async def _job_heartbeat_tick(self) -> bool:
        """One lease refresh. Returns False when this worker no
        longer owns the job (doc gone, job no longer "running", or
        claimed by another worker) — the caller then stops ticking.
        DB errors return True (keep trying; a transient outage
        must not kill the pipeline, and the 90 s lease tolerates
        a few missed beats)."""
        try:
            now = _now()
            res = await self.db.loop_sessions.update_one(
                {"loop_id": self.loop_id,
                 "job.status": "running",
                 "job.worker_id": _WORKER_ID},
                {"$set": {"job.heartbeat_at": now,
                          "updated_at": now}},
            )
            if (getattr(res, "modified_count", 0) or 0) == 0:
                return False
            self._job["heartbeat_at"] = now
            return True
        except Exception as _e:                               # noqa: BLE001
            logger.debug("[loop %s] job heartbeat tick failed: %r",
                         self.loop_id, _e)
            return True

    async def _release_job(self) -> None:
        """End the lease: stop the heartbeat task, mark the job
        record with the engine's final state, persist once.
        Best-effort throughout — releasing must never raise into
        a pipeline finally block. No-op when nothing was claimed."""
        task = self._job_heartbeat_task
        self._job_heartbeat_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):      # noqa: BLE001
                pass
        if not self._job:
            return
        self._job["status"] = _job_final_status(self.state)
        try:
            await _persist_session(self.db, self._doc())
        except Exception as _e:                               # noqa: BLE001
            logger.debug("[loop %s] job release persist failed: %r",
                         self.loop_id, _e)

    async def _run_pipeline_inner(self) -> None:
        """The original phase pipeline — extracted so `_run_pipeline`
        can wrap it in the total-budget wait_for (Iter 364)."""
        try:
            while True:
                await self._with_budget("execute", self._do_execute)
                if not self._should_stop():
                    await self._with_budget("verify",  self._do_verify)
                if not self._should_stop():
                    await self._with_budget("scan",    self._do_scan)
                if not self._should_stop():
                    await self._with_budget("ship",    self._do_ship)
                if not self._should_stop():
                    return
                # Blocked: replan with a different approach and
                # continue automatically. Hard gates stop here.
                if self._cancelled or self.state in (
                        LoopState.COMPLETED, LoopState.ABORTED):
                    return
                _errors = self.context.get("errors_encountered") or []
                _last_error = (_errors[-1].get("error", "")
                               if _errors else "")
                if self.phase == "verify":
                    _last_error = (
                        "Verify failed after self-heal attempts: "
                        + "; ".join(str(x) for x in
                                    (self.context.get(
                                        "verify_last_errors") or [])[:5]))
                elif self.phase == "ship" and self.context.get(
                        "independent_verifier"):
                    _last_error = (
                        "Independent verifier rejected the diff: "
                        + str((self.context.get("independent_verifier")
                               or {}).get("reason", "")))
                _decision = self._auto_replan_decision(
                    self.phase or "execute", _last_error)
                if _decision.get("action") != "auto_replan":
                    return
                await self._apply_auto_replan(
                    self.phase or "execute", _last_error, _decision)
                if self.state == LoopState.FAILED:
                    # _fail released the loop lock; re-acquire before
                    # continuing or another loop could race this one.
                    try:
                        from services.loop_safety import acquire_loop_lock
                        _ok, _existing = await acquire_loop_lock(
                            self.db,
                            self.project_id or "_no_project",
                            self.user_id, self.loop_id)
                        if not _ok:
                            return
                    except Exception:
                        return
                self.state = LoopState.EXECUTING
                self.phase = "execute"
        except asyncio.CancelledError:
            raise
        except Exception as e:                           # noqa: BLE001
            # Iter 272 Feature 1.5 — no silent check skipping. Every
            # pipeline-level exception, even one that was fully caught
            # here and translated into a graceful _fail() event, MUST
            # leave a row in loop_run_log so drift jobs can see it.
            try:
                from services import loop_audit_log as _lal
                await _lal.log(
                    self.db, loop_id=self.loop_id,
                    phase=self.phase or "?",
                    kind=_lal.KIND_SILENT_CATCH,
                    verdict=_lal.VERDICT_FAIL,
                    detail={"exception": repr(e)[:400]},
                )
            except Exception:
                pass
            await self._fail(self.phase or "?", repr(e))

    def _should_stop(self) -> bool:
        """A phase that ended in PAUSED_FOR_USER must NOT advance — we
        need explicit user input to resume.  Same goes for terminal
        states + cancellation."""
        return (
            self._cancelled
            or self.state in _TERMINAL
            or self.state == LoopState.PAUSED_FOR_USER
        )

    async def _with_budget(self, phase: str, coro) -> None:
        """Iter 212m-131 — Auto-restart on phase timeout, hardened.

        Iter 308 v2 — Now ALSO runs a background heartbeat task for
        the entire duration of the phase. Every HEARTBEAT_INTERVAL_S
        seconds while the phase is in flight, we _emit() an
        EXECUTING/VERIFYING/SCANNING/SHIPPING event with
        `data.sub_step="heartbeat"` and `data.elapsed_s` populated.
        This keeps `last_event` in Mongo fresh, so cross-worker SSE
        clients polling last_event never see a stale event for the
        entire phase duration. Root cause of the user's 2.5 hr
        "stuck on execute — no live details" report: without this
        heartbeat, `generate_files`' internal asyncio.gather()
        blocked silently for up to 60 s × ceil(N/3) with zero
        emission, so watchers saw a frozen UI.

        Changes from iter 212m-112:
          • MAX_PHASE_RESTARTS reduced 2 → 1 (see module docstring —
            phase coroutines aren't idempotent across restarts).
          • CancelledError propagates cleanly (not retried).
          • State is set to the phase's RUNNING state BEFORE we emit
            the SELF_HEALING auto-restart event (was: after, which
            briefly leaked the wrong state).
          • Phase-specific context keys are RESET on restart so the
            second attempt sees a clean slate instead of a partially
            self-healed mess that confused the next iteration.
        """
        budget = PHASE_TIMEOUTS_S[phase]
        last_err: Optional[str] = None
        # Iter 308 — canonical phase → LoopState so the heartbeat
        # event carries the correct enum value for the frontend
        # LoopStepBar (matches PHASE_TO_STEP).
        _PHASE_STATE = {
            "plan":      LoopState.PLANNING,
            "execute":   LoopState.EXECUTING,
            "verify":    LoopState.VERIFYING,
            "scan":      LoopState.SCANNING,
            "ship":      LoopState.SHIPPING,
            "self_heal": LoopState.SELF_HEALING,
        }
        for attempt in range(MAX_PHASE_RESTARTS + 1):
            # Iter 308 — Generic heartbeat wrapper. Fires alongside
            # every phase; visible to SSE clients + LoopLiveFeed.
            _hb_done = asyncio.Event()
            _hb_t0   = time.time()

            async def _heartbeat_loop():
                i = 0
                while not _hb_done.is_set():
                    try:
                        await asyncio.wait_for(_hb_done.wait(),
                                               HEARTBEAT_INTERVAL_S)
                        return
                    except asyncio.TimeoutError:
                        pass
                    i += 1
                    elapsed = int(time.time() - _hb_t0)
                    # Iter 308 — only heartbeat while the phase is
                    # actually in flight; a phase that legitimately
                    # transitioned to PAUSED_FOR_USER inside its
                    # coroutine (e.g. scope drift, test-file lock)
                    # must NOT be visually flipped back to a running
                    # state by our heartbeat.
                    if self.state != _PHASE_STATE.get(phase):
                        continue
                    try:
                        # Iter 308 v2 — explicit human-readable
                        # gerund per phase so the "still N..."
                        # message never renders as "executeing".
                        _phase_gerund = {
                            "plan":      "planning",
                            "execute":   "executing",
                            "verify":    "verifying",
                            "scan":      "scanning",
                            "ship":      "shipping",
                            "self_heal": "self-healing",
                        }.get(phase, phase)
                        await self._emit(
                            _PHASE_STATE.get(phase, self.state),
                            phase,
                            step={"plan":1,"execute":2,"verify":3,
                                  "scan":4,"ship":5}.get(phase, 0),
                            total_steps=5,
                            message=(f"Still {_phase_gerund} — {elapsed}s elapsed…"),
                            data={"sub_step":  "heartbeat",
                                  "keepalive": True,
                                  "phase":     phase,
                                  "elapsed_s": elapsed,
                                  "hb_tick":   i},
                        )
                    except Exception as _hbe:                    # noqa: BLE001
                        logger.debug(
                            "[loop %s] heartbeat emit failed "
                            "(phase=%s): %r", self.loop_id, phase, _hbe,
                        )

            _hb_task = asyncio.create_task(_heartbeat_loop())
            try:
                try:
                    # Iter 309 · Pre-Phase-1 — Loop-token accounting.
                    # Wrap the phase coroutine in a contextvar scope so
                    # every downstream LLM call (Council A, Parliament,
                    # verify_agent, healer) writes a `loop.<phase>` row
                    # into `ora_chat_usage`.  Zero API-surface change
                    # for non-loop LLM callers.
                    from services.loop_token_ledger import loop_call_context
                    async with loop_call_context(
                        loop_id=self.loop_id,
                        phase_tag=phase,
                        user_id=self.user_id,
                    ):
                        await asyncio.wait_for(coro(), timeout=budget)
                    if attempt > 0:
                        logger.info(
                            "[loop %s] phase=%s recovered on attempt %d/%d",
                            self.loop_id, phase, attempt + 1,
                            MAX_PHASE_RESTARTS + 1,
                        )
                    return
                except asyncio.CancelledError:
                    # User cancel must NOT trigger an auto-restart.
                    raise
                except asyncio.TimeoutError:
                    last_err = (f"Phase {phase} exceeded {budget}s budget "
                                f"(attempt {attempt + 1}/{MAX_PHASE_RESTARTS + 1})")
                    logger.warning("[loop %s] %s", self.loop_id, last_err)
                if attempt < MAX_PHASE_RESTARTS:
                    backoff = 2 ** (attempt + 1)
                    # Bug #10 fix — set state BEFORE emitting the event
                    # so SSE consumers don't observe a half-truth.
                    self.state = LoopState.SELF_HEALING
                    self.phase = "self_heal"
                    # Bug #7 fix — clear phase-specific scratch keys so
                    # the next attempt isn't confused by stale partial
                    # data from the timed-out one. Plan stays (it's
                    # locked-in user-approved content).
                    if phase == "execute":
                        self.context["submitted_files"] = []
                        self.context["files_changed"]   = []
                    elif phase == "verify":
                        self.context["verification_results"] = {}
                    elif phase == "scan":
                        self.context["scan_results"] = {}
                    await self._emit(
                        LoopState.SELF_HEALING, "self_heal",
                        message=(
                            f"Phase {phase} timed out — auto-restarting "
                            f"(attempt {attempt + 2}/{MAX_PHASE_RESTARTS + 1}) "
                            f"in {backoff}s…"
                        ),
                        data={"phase": phase, "attempt": attempt + 1,
                              "max":   MAX_PHASE_RESTARTS + 1,
                              "kind":  "phase_auto_restart"},
                    )
                    await asyncio.sleep(backoff)
                    # Reset state to the phase's running state so the
                    # next attempt looks like a fresh run to the
                    # frontend's LoopStepBar.
                    self.state = {
                        "plan":    LoopState.PLANNING,
                        "execute": LoopState.EXECUTING,
                        "verify":  LoopState.VERIFYING,
                        "scan":    LoopState.SCANNING,
                        "ship":    LoopState.SHIPPING,
                    }.get(phase, self.state)
                    continue
                # Exhausted — surface to user.
                await self._fail(phase, last_err or
                                 f"Phase {phase} exceeded {budget}s budget.")
                return
            finally:
                # Iter 308 — ALWAYS stop the heartbeat before leaving
                # this iteration (return, raise, retry, or fall-through).
                # Without this the heartbeat task leaks into the next
                # phase and continues emitting stale "still executing"
                # events after we've moved on to verify.
                _hb_done.set()
                if not _hb_task.done():
                    try:
                        await asyncio.wait_for(_hb_task, timeout=0.5)
                    except (asyncio.TimeoutError, asyncio.CancelledError,
                            Exception):
                        _hb_task.cancel()

    # ── Phase 2 — Execute (LLM generates file content) ─────────────
    async def _do_execute(self) -> None:
        self.state = LoopState.EXECUTING
        self.phase = "execute"
        plan = self.context.get("plan") or {}
        from services.interaction_contract import forbids_writes
        # Checked again here: a stored or revived plan may still list files.
        files = [] if forbids_writes(self.user_message) else (plan.get("files_to_change") or [])
        total = max(len(files), 1)
        logger.info("[loop %s] EXECUTE START — %d file(s) planned", self.loop_id, len(files))
        await self._emit(LoopState.EXECUTING, "execute",
                         step=2, total_steps=5,
                         message=f"Executing — {total} file(s) planned…",
                         data={"total_files": total})

        # Iter 331 · Bug 1 fix — the engine never emitted a step="plan"
        # narration, so LoopStepBar's stepTones.plan stayed unset and
        # raw-phase hydration paths rendered PLAN gray during EXECUTE.
        # Emitted HERE (after state=EXECUTING) — emitting inside
        # confirm() would carry state=awaiting_confirmation and flip
        # ChatPanel back to plan_pending (PlanApprovalCard regression).
        await self._narrate("plan", "success",
                            "Plan approved — execution started.")

        if not files:
            # Iter 331 · read-only loop fix (founder-reported, prod loop
            # 6de15d4c): "list files"/"explain X" style tasks produce a
            # valid plan with ZERO files_to_change. Failing here punished
            # the most common query use-case. A plan with no file edits
            # is a REPORT — terminate the loop COMPLETED with the plan as
            # the deliverable. The iter212m-131 bug #6 concern (silent
            # progression to a fake "Ship complete") does not apply:
            # state=COMPLETED is terminal, so _should_stop() halts the
            # pipeline and Verify/Scan/Ship never run.
            logger.info("[loop %s] EXECUTE — plan has no files_to_change; "
                        "completing as read-only report", self.loop_id)
            await self._narrate("execute", "success",
                                "No code changes required — read-only task; "
                                "the plan itself is the deliverable.")
            self.state = LoopState.COMPLETED
            self.phase = "execute"
            await _persist_session(self.db, self._doc())
            try:
                from services.loop_safety import release_loop_lock
                await release_loop_lock(
                    self.db, self.project_id or "_no_project",
                    self.user_id, self.loop_id,
                )
            except Exception:
                pass
            await self._emit(
                LoopState.COMPLETED, "execute",
                step=2, total_steps=5,
                message="Task complete — no code changes required. "
                        "This was a read-only/report task; nothing to ship.",
                data={"read_only": True,
                      "plan": self.context.get("plan")},
            )
            return

        # Iter 212m-109 — Real code generation. Previously this loop
        # only emitted synthetic events without ever populating
        # `submitted_files`, so SHIP found nothing to commit and the
        # user saw "Ship complete" with no real GitHub commit.
        # Now: for each planned file, fetch current content from
        # GitHub, ask the LLM to rewrite it per the approved plan,
        # then feed the result into `submitted_files` so VERIFY can
        # lint it and SHIP can commit it.
        # Iter 212m-169 — Use BINContext directly.  No DB re-fetch, no
        # re-decrypt: everything was validated at loop start.
        if self.bin_ctx is not None:
            owner  = self.bin_ctx.repo_owner
            repo   = self.bin_ctx.repo_name
            branch = self.bin_ctx.branch
            token  = self.bin_ctx.pat
        else:
            # Legacy fallback for loop sessions started before bin_ctx
            # was mandatory.  Kept behind a warning so we notice if
            # anything still hits it.
            logger.warning(
                "[loop %s] EXECUTE — bin_ctx is None, falling back to DB fetch",
                self.loop_id,
            )
            proj = await self.db.cto_projects.find_one(
                {"project_id": self.project_id, "user_id": self.user_id},
                {"_id": 0, "github_owner": 1, "github_repo": 1,
                 "github_branch": 1, "github_token": 1,
                 "auth_method": 1, "installation_id": 1, "user_id": 1},
            )
            if not proj:
                logger.error("[loop %s] EXECUTE — project not found, aborting", self.loop_id)
                await self._fail("execute", "Project not found for execute phase.")
                return
            owner   = proj.get("github_owner") or ""
            repo    = proj.get("github_repo")  or ""
            branch  = proj.get("github_branch") or "main"
            # 2026-06 PAT-removal — App-only, no OAuth fallback.
            from services.pat_vault import get_repo_token_or_error
            token, _auth_err, _auth_detail = await get_repo_token_or_error(proj)
        if not (owner and repo and token):
            logger.error("[loop %s] EXECUTE — GitHub App auth failed (%s)",
                         self.loop_id, _auth_err if 'proj' in dir() else 'no_project')
            await self._fail("execute",
                             f"GitHub App auth failed ({_auth_err or 'missing_repo'}): "
                             f"{_auth_detail or 'Connect this repo via the GitHub App.'}")
            return


        # Iter 212m-116 — Apply Sweep-pattern file selector: trim the
        # planner's `files_to_change` to the TOP-N most relevant by
        # keyword score against the user's task description. The
        # planner sometimes over-eagerly lists 10+ files for a simple
        # change; this cuts those down to the 5-8 that actually
        # matter, slashing Execute LLM token spend.
        try:
            from services.file_selector import select_relevant_files
            sel = await select_relevant_files(
                db=self.db,
                project_id=self.project_id,
                user_id=self.user_id,
                task_description=self.user_message,
                planner_files=plan.get("files_to_change") or [],
                top_n=10,
            )
            if sel.get("has_graph") and sel.get("candidates"):
                old_count = len(plan.get("files_to_change") or [])
                plan = {**plan, "files_to_change": sel["candidates"]}
                logger.info(
                    "[loop %s] EXECUTE — file_selector trimmed "
                    "%d → %d candidates (skipped %d)",
                    self.loop_id, old_count, len(sel["candidates"]),
                    len(sel.get("skipped") or []),
                )
        except Exception as e:                              # noqa: BLE001
            logger.debug("[loop %s] file_selector skipped: %r",
                         self.loop_id, e)

        try:
            # Iter 212m-150 — Parliament wired into the per-file LLM
            # generation step.  generate_files() still handles parallel
            # fetch + localization but each file's actual code-generation
            # LLM call is now routed through Council A (3 members @ temps
            # 0.1 / 0.2 / 0.3, CEO pick @ temp 0.0). 3-file parallel cap
            # and per-file timeout are preserved by running the parliament
            # task inside the existing semaphore + asyncio.wait_for envelope.
            from core.parliament import Parliament
            _parliament = Parliament(db=self.db)

            paths: list[str] = list((plan or {}).get("files_to_change") or [])

            # ── Iter 288 (j007) — Scope-drift block ─────────────────
            # Compare the paths Execute is about to touch against the
            # WORM-frozen file list captured at plan-approval time. If
            # anything new has appeared (file_selector expansion, a
            # mutated context.plan, a rehydrated engine that re-planned
            # implicitly), we pause the loop with a scope_drift event
            # instead of silently generating extra files. The user
            # then either re-approves or aborts. Previously the
            # verifier only caught this at ship time — after a full
            # generation had already burned tokens (see loop_1f8
            # postmortem, this iter's PRD notes).
            try:
                from services import loop_task_specs as _lts
                spec = await _lts.get(self.db, self.loop_id)
                frozen = (spec or {}).get("frozen_files_to_change") or []
                frozen_set = {str(p).strip() for p in frozen if str(p).strip()}
                if frozen_set:
                    current_set = {str(p).strip() for p in paths if str(p).strip()}
                    extras = sorted(current_set - frozen_set)
                    if extras:
                        logger.warning(
                            "[loop %s] SCOPE DRIFT — plan froze %d files, "
                            "Execute wants %d (extras: %s)",
                            self.loop_id, len(frozen_set),
                            len(current_set), extras[:10],
                        )
                        # Persist to loop_events for audit (j007
                        # traceability row references this collection).
                        try:
                            await self.db.loop_events.insert_one({
                                "loop_id":    self.loop_id,
                                "user_id":    self.user_id,
                                "project_id": self.project_id,
                                "kind":       "scope_drift",
                                "frozen":     sorted(frozen_set),
                                "extras":     extras,
                                "ts":         _iso(),
                                # 2026-08-27 — TTL fix: real BSON Date
                                # so `loop_events.created_at` TTL index
                                # (7d) can actually expire this row
                                # (previously missing on every write).
                                "created_at": _now(),
                            })
                        except Exception as e:                # noqa: BLE001
                            logger.debug(
                                "[loop %s] scope_drift audit write "
                                "failed (non-fatal): %r",
                                self.loop_id, e,
                            )
                        # Pause the loop and hand control back to the
                        # user via a paused_for_user frame — same
                        # pattern the test-file-lock gate uses.
                        self.state = LoopState.PAUSED_FOR_USER
                        await _persist_session(self.db, self._doc())
                        await self._emit(
                            LoopState.PAUSED_FOR_USER, "execute",
                            step=2, total_steps=5,
                            message=(
                                f"Scope drift — plan approved {len(frozen_set)} "
                                f"file(s); agent now wants to touch "
                                f"{len(current_set)}. Approve the expanded "
                                f"scope or abort."
                            ),
                            data={
                                "kind":        "scope_drift",
                                "frozen":      sorted(frozen_set),
                                "extras":      extras,
                                "planned_now": sorted(current_set),
                            },
                            requires_user_action=True,
                        )
                        return
            except Exception as e:                            # noqa: BLE001
                # Never block Execute on a spec-lookup hiccup; log and
                # continue with the existing (weaker) behaviour so the
                # feature is strictly additive.
                logger.warning(
                    "[loop %s] scope-drift check skipped: %r",
                    self.loop_id, e,
                )

            # EXEC_PATH_RECHECK (roadmap P5, default off) — judge the FINAL
            # paths Execute will write (traversal / protected paths), after
            # file_selector has had its say. Only "enforce" pauses the loop.
            try:
                from services.exec_path_recheck import decide as _path_decide
                _pact, _pres = _path_decide(paths)
            except Exception:                                 # noqa: BLE001
                _pact, _pres = "off", None
            if _pact in ("warn", "block"):
                logger.warning("[loop %s] exec path recheck %s: %s",
                               self.loop_id, _pact, _pres)
            if _pact == "block":
                self.state = LoopState.PAUSED_FOR_USER
                await _persist_session(self.db, self._doc())
                await self._emit(
                    LoopState.PAUSED_FOR_USER, "execute",
                    step=2, total_steps=5,
                    message=("Unsafe or protected path in the file list; "
                             "review the plan before Execute writes."),
                    data={"kind": "path_recheck", **(_pres or {})},
                    requires_user_action=True,
                )
                return

            if not paths:
                logger.warning(
                    "[loop %s] EXECUTE — plan has no files_to_change",
                    self.loop_id,
                )
                generated = []
                _cr, _cr_rules, _cr_mode = None, [], "shadow"
            else:
                # ── Iter 333 · Phase 1 + Iter 367 · Phase 2 ─────────
                # Phase 1: shadow-first — match founder-set rules
                # against the plan's file paths, log matches to
                # correction_rule_events, only inject when the
                # per-project enforce toggle is ON.
                # Phase 2 (Item C): individually-graduated rules
                # (14-day auto-graduation) get injected even when
                # the project global toggle is still OFF. So the
                # mode is now per-rule, not per-project.
                # Fail-open — a rules hiccup must never block a loop.
                _cr, _cr_rules, _cr_mode = None, [], "shadow"
                _cr_project_enforce = False
                try:
                    from services import correction_rules as _cr_mod
                    _cr_rules = await _cr_mod.load_active_rules(
                        self.db, self.user_id, self.project_id)
                    if _cr_rules:
                        _cr = _cr_mod
                        _cr_project_enforce = await _cr_mod.get_enforce(
                            self.db, self.user_id, self.project_id)
                        # Effective-mode summary for narration: enforce
                        # if project toggle on OR any rule graduated.
                        any_graduated = any(
                            _cr_mod.is_rule_effectively_enforced(
                                r, _cr_project_enforce)
                            for r in _cr_rules)
                        _cr_mode = "enforce" if any_graduated else "shadow"
                        _cr_matches = _cr_mod.match_rules(_cr_rules, paths)
                        if _cr_matches:
                            await _cr_mod.record_rule_events(
                                self.db, loop_id=self.loop_id,
                                user_id=self.user_id,
                                project_id=self.project_id,
                                phase="execute", matches=_cr_matches,
                                mode=_cr_mode)
                            await self._narrate(
                                step="execute", tone="success",
                                text=(f"{len(_cr_matches)} correction "
                                      f"rule(s) matched ({_cr_mode})"),
                                correlation_id="execute:correction_rules",
                            )
                except Exception as _cr_err:                  # noqa: BLE001
                    logger.warning(
                        "[loop %s] correction rules skipped: %r",
                        self.loop_id, _cr_err)
                    _cr, _cr_rules = None, []
                from services.loop_execute import (
                    MAX_PARALLEL_GENS, PER_FILE_TIMEOUT_S,
                )
                from services.github_api_writer import fetch_file
                from core.errors import BinaryFileError, UnsupportedEncodingError
                sem = asyncio.Semaphore(MAX_PARALLEL_GENS)
                plan_bullets = "\n".join(
                    f"- {b}" for b in (plan.get("bullets") or [])[:12]
                )
                plan_title = plan.get("title", "")
                # 2026-12-31 SPG live: read current state from the open
                # ship PR branch when one exists, not base — otherwise
                # a follow-up loop cannot see/patch its own shipped
                # state (cleanup ship failed exactly this way).
                read_branch = branch
                try:
                    from services.feature_flags import is_enabled as _ff
                    from services.loop_safety import resolve_ship_read_branch
                    read_branch = await resolve_ship_read_branch(
                        owner=owner, repo=repo, base_branch=branch,
                        project_id=self.project_id or "", token=token,
                        ship_via_pr=await _ff(
                            "ship_via_pr", user_id=self.user_id))
                    if read_branch != branch:
                        logger.info(
                            "[loop %s] EXECUTE reading from open ship "
                            "branch %s (base %s)",
                            self.loop_id, read_branch, branch)
                except Exception as _rb_err:  # noqa: BLE001
                    logger.warning(
                        "[loop %s] ship read-branch resolve skipped: %r",
                        self.loop_id, _rb_err)
                    read_branch = branch

                _fail_kind: dict = {}
                _no_council: set = set()   # paths whose retry stays single-model

                async def _gen_via_parliament(path, attempt: int = 1):
                    async with sem:
                        # Iter 276 — emit a REAL per-file event before
                        # entering the Parliament call so the frontend
                        # shows granular sub-step activity instead of a
                        # static "Executing — N file(s) planned" line
                        # for the entire per-file window (which can be
                        # 30-300s per file at PER_FILE_TIMEOUT_S).
                        await self._emit(
                            LoopState.EXECUTING, "execute",
                            step=2, total_steps=5,
                            message=f"Generating {path}…",
                            data={"file": path, "sub_step": "generating"},
                        )
                        # Iter 309 · Narration — pending "file-open".
                        # correlation_id = file path so the paired
                        # "file-write-complete" (or timeout/error)
                        # narration resolves the same line.
                        await self._narrate(
                            step="execute", tone="pending",
                            text=f"Writing {path}",
                            correlation_id=f"execute:{path}",
                        )
                        try:
                            current = await fetch_file(
                                owner, repo, path, read_branch, token,
                            ) or ""
                        except (BinaryFileError, UnsupportedEncodingError) as e:
                            # Part B · W3 · 2026-08 · R2 graceful
                            # degradation — mirrors the existing "huge
                            # file" pattern below (Iter 362): typed
                            # refusal, clear message, `return None` so
                            # this ONE path is skipped while every
                            # other planned file still generates
                            # normally. NEVER falls through to
                            # `current = ""` — that would make the LLM
                            # treat a real binary/legacy-encoded file
                            # as a brand-new empty file and overwrite
                            # it with generated text on commit.
                            _code = ("FILE_BINARY_NOT_EDITABLE"
                                     if isinstance(e, BinaryFileError)
                                     else "FILE_ENCODING_UNSUPPORTED")
                            _msg = (
                                f"{path} is a binary file — I can't "
                                f"safely edit it, so it's being skipped."
                                if isinstance(e, BinaryFileError) else
                                f"{path} isn't UTF-8 text — I can't "
                                f"safely edit it without risking "
                                f"corruption, so it's being skipped."
                            )
                            logger.warning(
                                "[parliament] %s for %s — skipping "
                                "(no edit attempted).", _code, path,
                            )
                            try:
                                await self.db.loop_run_log.insert_one({
                                    "loop_id":    self.loop_id,
                                    "user_id":    self.user_id,
                                    "project_id": self.project_id,
                                    "kind":       "executor_file_not_editable",
                                    "path":       path,
                                    "error_code": _code,
                                    "ts":         _iso(),
                                    "created_at": _now(),
                                })
                            except Exception:
                                pass
                            await self._emit(
                                LoopState.EXECUTING, "execute",
                                step=2, total_steps=5,
                                message=_msg,
                                data={"file": path,
                                      "sub_step": "file_not_editable",
                                      "error_code": _code},
                            )
                            await self._narrate(
                                step="execute", tone="danger",
                                text=_msg,
                                correlation_id=f"execute:{path}",
                            )
                            return None
                        except Exception as e:                # noqa: BLE001
                            logger.warning(
                                "[parliament] fetch_file failed for %s: "
                                "%r (treating as new file)", path, e,
                            )
                            current = ""
                        # ── Iter 318 · Bug 1b — capture repo bytes ──
                        # _do_ship + _do_verify use this to enforce the
                        # size-delta rule without a second GitHub fetch.
                        try:
                            obp = self.context.setdefault(
                                "original_bytes_by_path", {},
                            )
                            obp[path] = len(current or "")
                            # ── Iter 328 · Deploy 2 — cache pre-exec
                            # content so _do_ship can build the per-file
                            # line-diff for ShipPendingCard. In-memory
                            # only (never persisted to Mongo).
                            self._orig_content_cache[path] = current or ""
                        except Exception:
                            pass
                        # ── Iter 362 · Bug A · Dynamic output budget ──
                        # Founder-repro: existing files >~15 KB fail
                        # with "LLM produced no usable file content"
                        # because Council A's default max_tokens=4000
                        # can't fit a full-file rewrite (LLM output
                        # truncates → integrity guard rejects → CEO
                        # returns manual_review → 0 files generated).
                        #
                        # Fix: size the output budget from the CURRENT
                        # file bytes (LLM must emit the entire final
                        # body). Rule of thumb: ~3.5 chars/token for
                        # code, plus 1500-token slack for the LLM to
                        # add net-new lines. Capped at 32_000 tokens
                        # (upstream provider ceiling honoured by the
                        # gateway).
                        _cur_bytes = len(current or "")
                        _out_budget = min(
                            32_000,
                            max(4_000, (_cur_bytes // 3) + 1_500),
                        )
                        # ── Iter 362 · Graceful degradation · huge files ──
                        # Files above the upstream output ceiling
                        # (~110 KB → >32 K output tokens) cannot be
                        # rewritten in one pass no matter what budget
                        # we set. Surface a clear, actionable error
                        # BEFORE spending 3 Council LLM calls that are
                        # guaranteed to truncate. The user gets an
                        # explicit message; the per_file_diag row
                        # captures the reason for audit.
                        _HUGE_FILE_BYTES = 96_000  # ~30K output tokens
                        # Phase 2 (ORA speed plan) — flag LOOP_HUNK_PATCH,
                        # default OFF. ON: patch only the relevant slice
                        # via SEARCH/REPLACE hunks instead of skipping.
                        # Any failure falls through to the old skip below.
                        # 2026-12-31 SPG live: a 1191-line file under
                        # the 96KB ceiling was whole-file rewritten
                        # (1798 lines changed for a small edit). Large
                        # existing files are hunk-patched, never
                        # rewritten; a failed patch skips the file
                        # instead of falling through to a rewrite.
                        from services.loop_hunks import should_hunk_patch
                        if should_hunk_patch(current):
                            _hp = await self._try_hunk_patch(
                                path, current, force=True)
                            if _hp is not None:
                                return _hp
                            if _cur_bytes <= _HUGE_FILE_BYTES:
                                logger.warning(
                                    "[parliament] large_file_hunk_failed "
                                    "%s (%d bytes) — skipping, no "
                                    "whole-file rewrite", path, _cur_bytes)
                                await self._emit(
                                    LoopState.EXECUTING, "execute",
                                    step=2, total_steps=5,
                                    message=(
                                        f"Targeted patch failed on {path}; "
                                        "skipping instead of rewriting "
                                        "the whole file."),
                                    data={"file": path,
                                          "sub_step": "large_file_hunk_failed",
                                          "bytes": _cur_bytes},
                                )
                                return None
                        if _cur_bytes > _HUGE_FILE_BYTES:
                            logger.warning(
                                "[parliament] file %s is %d bytes — "
                                "exceeds single-pass rewrite ceiling "
                                "(%d B). Skipping with graceful message.",
                                path, _cur_bytes, _HUGE_FILE_BYTES,
                            )
                            try:
                                await self.db.loop_run_log.insert_one({
                                    "loop_id":     self.loop_id,
                                    "user_id":     self.user_id,
                                    "project_id":  self.project_id,
                                    "kind":        "executor_file_too_large",
                                    "path":        path,
                                    "bytes":       _cur_bytes,
                                    "ceiling":     _HUGE_FILE_BYTES,
                                    "ts":          _iso(),
                                    "created_at":  _now(),
                                })
                            except Exception:
                                pass
                            await self._emit(
                                LoopState.EXECUTING, "execute",
                                step=2, total_steps=5,
                                message=(
                                    f"{path} is {_cur_bytes // 1024} KB — "
                                    f"too large for single-pass edit "
                                    f"(cap {_HUGE_FILE_BYTES // 1024} KB). "
                                    f"Narrow the plan to touch smaller "
                                    f"files or split this one."
                                ),
                                data={"file": path,
                                      "sub_step": "file_too_large",
                                      "bytes": _cur_bytes,
                                      "ceiling_bytes": _HUGE_FILE_BYTES},
                            )
                            await self._narrate(
                                step="execute", tone="danger",
                                text=(f"{path} too large ({_cur_bytes // 1024}KB"
                                      f">{_HUGE_FILE_BYTES // 1024}KB) — split it"),
                                correlation_id=f"execute:{path}",
                            )
                            return None
                        _replan_fb = self.context.get(
                            "auto_replan_feedback") or ""
                        task_text = (
                            f"USER REQUEST:\n{self.user_message}\n\n"
                            + (f"{_replan_fb}\n\n" if _replan_fb else "")
                            + f"APPROVED PLAN:\n{plan_title}\n{plan_bullets}\n\n"
                            # Iter 333 Phase 1 + Iter 367 Phase 2:
                            # Inject block for matches where the rule
                            # is EFFECTIVELY enforced (project toggle
                            # OR individually graduated). Others stay
                            # in shadow mode — logged, not injected.
                            + (_cr.build_rules_block([
                                    m for m in _cr.match_rules(_cr_rules,
                                                               [path])
                                    if _cr.is_rule_effectively_enforced(
                                        m["rule"], _cr_project_enforce)])
                               if _cr is not None else "")
                            + f"FILE PATH: {path}\n\n"
                            f"--- CURRENT CONTENT ({len(current)} bytes) ---\n"
                            f"{current}\n"
                            f"--- END CURRENT CONTENT ---\n\n"
                            "Return the complete new content for this file. "
                            "No fences. No commentary. Just the file content.\n\n"
                            # ── Iter 318 · Bug 1a — placeholder/elision ban ──
                            # Live incident: LLM emitted "
                            # "`[Rest of existing README content remains "
                            # "unchanged...]` as the file body. The ban must "
                            # "be repeated in the task text (system prompt is "
                            # "not always honoured by every council member)."
                            "STRICT: No elision. No placeholders. Never emit "
                            "'[Rest of ... unchanged]', '... unchanged', "
                            "'<!-- snip -->', '// ... unchanged', '# ...', "
                            "or any marker meaning 'skipped for brevity'. "
                            "If a line is not being modified, INCLUDE THE "
                            "LINE VERBATIM. Output MUST be the complete "
                            "final file body — not a diff, not a summary."
                        )
                        try:
                            # Iter 309 · Batch-2 Item 5 — the per-file
                            # heartbeat (iter 278) has been REMOVED
                            # to eliminate duplicate/near-simultaneous
                            # heartbeat pairs during EXECUTE.  The
                            # generic phase-level heartbeat in
                            # `_with_budget` (iter 308, cadence
                            # HEARTBEAT_INTERVAL_S) is now the SOLE
                            # emitter of `sub_step: "heartbeat"`
                            # frames — this cleanup was demanded
                            # after the founder observed two
                            # heartbeat loops racing per file.
                            # Findings fix 2026-11-25 — single-model
                            # shortcut: swift/pro first attempt runs one
                            # call instead of the 3-member vote (see
                            # should_use_single_model). Maxx, retry
                            # attempts, and unknown modes keep the full
                            # Council. Imported lazily like Parliament
                            # itself so module import stays light.
                            from core.parliament.routing import (
                                should_use_single_model as _should_single,
                            )
                            # Retry policy: only a capability failure
                            # escalates to the Council (see
                            # services/loop_retry_policy).
                            _single_model = _should_single(
                                mode=self.mode, task_type="code_fix",
                                attempt=(1 if path in _no_council else attempt),
                            )
                            result = await asyncio.wait_for(
                                _parliament.run(
                                    task=task_text,
                                    context={
                                        # Iter 212m-160 — `council` hardcode
                                        # removed. `task_type="code_fix"`
                                        # still routes to Council A via
                                        # TaskRouter, so behaviour is
                                        # unchanged for this code-gen
                                        # path. The change unblocks
                                        # Council B/C for future callers
                                        # that pass different task_types.
                                        "file_path":       path,
                                        "task_type":       "code_fix",
                                        "loop_session_id": self.loop_id,
                                        "user_id":         self.user_id,
                                        # Findings fix 2026-11-25 —
                                        # single-model shortcut flag
                                        # (False = full Council).
                                        "single_model":    _single_model,
                                        # Iter 362 · Bug A · dynamic
                                        # output budget threaded to
                                        # Council A members via
                                        # cast_vote(). Sized from the
                                        # current file bytes so the
                                        # LLM can emit the complete
                                        # final body without truncation.
                                        "max_tokens_override": _out_budget,
                                        "current_file_bytes":  _cur_bytes,
                                    },
                                ),
                                timeout=PER_FILE_TIMEOUT_S,
                            )
                        except asyncio.TimeoutError:
                            _fail_kind[path] = "transient"
                            if current:
                                _hp = await self._try_hunk_patch(path, current, force=True)
                                if _hp is not None:
                                    return _hp
                            logger.warning(
                                "[parliament] file %s timed out (>%ds) — skipping",
                                path, PER_FILE_TIMEOUT_S,
                            )
                            # Iter 276 — surface the timeout so the user
                            # sees WHY nothing is landing, not just a
                            # silent gap.
                            await self._emit(
                                LoopState.EXECUTING, "execute",
                                step=2, total_steps=5,
                                message=(f"Timed out waiting on {path} "
                                          f"(>{PER_FILE_TIMEOUT_S}s) — skipping"),
                                data={"file": path, "sub_step": "timeout"},
                            )
                            # Iter 309 · Narration — DANGER resolves
                            # the pending "Writing {path}" line red.
                            await self._narrate(
                                step="execute", tone="danger",
                                text=f"Timed out on {path}",
                                correlation_id=f"execute:{path}",
                            )
                            return None
                        except Exception as e:                # noqa: BLE001
                            from services.loop_retry_policy import (
                                classify_failure as _cf,
                            )

                            _fail_kind[path] = _cf(e)
                            logger.exception(
                                "[parliament] file %s raised: %r", path, e,
                            )
                            await self._emit(
                                LoopState.EXECUTING, "execute",
                                step=2, total_steps=5,
                                message=f"Error generating {path}: "
                                         f"{type(e).__name__}",
                                data={"file": path, "sub_step": "error"},
                            )
                            # Iter 309 · Narration — DANGER pair.
                            await self._narrate(
                                step="execute", tone="danger",
                                text=f"Error on {path}",
                                correlation_id=f"execute:{path}",
                            )
                            return None
                        if result.get("status") == "success" and result.get("output"):
                            # 2026-12-31 SPG live: a .tsx shipped wrapped
                            # in a markdown fence with a fake Commit SHA
                            # trailer. Strip model wrapping, then syntax
                            # gate — broken bodies never enter ship.
                            try:
                                from services.loop_integrity_guard import (
                                    strip_model_wrapping as _strip_wrap,
                                )
                                if not path.endswith(
                                        (".md", ".markdown", ".mdx")):
                                    result["output"] = _strip_wrap(
                                        result.get("output") or "")
                            except Exception:
                                pass
                            from services.loop_hunks import file_syntax_ok
                            if not file_syntax_ok(
                                    path, result.get("output") or "",
                                    current):
                                logger.warning(
                                    "[parliament] %s generated body "
                                    "failed syntax gate — trying "
                                    "targeted patch", path)
                                if current:
                                    _hp = await self._try_hunk_patch(
                                        path, current, force=True)
                                    if _hp is not None:
                                        return _hp
                                return None
                            # 2026-12-30 live: truncated rewrite passed
                            # EXECUTE, died in VERIFY byte_count, self-heal
                            # repeated the same rewrite. Switch to patch.
                            from services.loop_hunks import needs_patch_fallback
                            if needs_patch_fallback(current, result.get("output")):
                                _hp = await self._try_hunk_patch(path, current, force=True)
                                if _hp is not None:
                                    return _hp
                                return None
                            # ── Iter 318 · Bug 1a — post-emission ban ──
                            # Even after the strict prompt, an LLM may
                            # still emit placeholders. Grep the content
                            # before letting it land in submitted_files;
                            # a marker hit means REGENERATE (return None
                            # so the file is skipped and surfaced in
                            # per_file_diag as skipped_or_error).
                            try:
                                from services.loop_integrity_guard import (
                                    find_elision_markers,
                                )
                                _hits = find_elision_markers(
                                    result.get("output") or "",
                                )
                            except Exception:
                                _hits = []
                            if _hits:
                                logger.error(
                                    "[loop %s] EXECUTE — %s emitted "
                                    "elision marker %s (%s...) — REJECTED "
                                    "at post-emission guard; file will "
                                    "not enter submitted_files.",
                                    self.loop_id, path,
                                    _hits[0]["pattern"],
                                    _hits[0]["match"][:60],
                                )
                                try:
                                    await self.db.loop_run_log.insert_one({
                                        "loop_id":     self.loop_id,
                                        "user_id":     self.user_id,
                                        "project_id": self.project_id,
                                        "kind":        "executor_elision_rejected",
                                        "path":        path,
                                        "pattern":     _hits[0]["pattern"],
                                        "marker_text": _hits[0]["match"],
                                        "ts":          _iso(),
                                        "created_at":  _now(),
                                    })
                                except Exception:
                                    pass
                                await self._emit(
                                    LoopState.EXECUTING, "execute",
                                    step=2, total_steps=5,
                                    message=(
                                        f"Rejected placeholder output "
                                        f"for {path} — regenerate needed"
                                    ),
                                    data={
                                        "file":     path,
                                        "sub_step": "elision_rejected",
                                        "pattern":  _hits[0]["pattern"],
                                    },
                                )
                                return None
                            # ── Iter 367 · Item D · Risk-based routing ──
                            # Score the intended change (path + before/after
                            # bytes), always record to `risk_scores`, and:
                            #   • AUTO_SHIP        → proceed silently
                            #   • WARN_SHIP        → proceed but narrate WARN
                            #   • PAUSE_FOR_FOUNDER → in shadow mode: log
                            #     only; after 2-week window: halt the file.
                            # Fail-open: scoring exceptions collapse to
                            # AUTO_SHIP + `error` signal so a scoring bug
                            # cannot break loops.
                            try:
                                from services import risk_routing as _rr
                                _rr_score = _rr.score_change(
                                    path=path,
                                    before_bytes=(current or "").encode(
                                        "utf-8", errors="ignore"),
                                    after_bytes=(result["output"] or "").encode(
                                        "utf-8", errors="ignore"),
                                )
                                await _rr.record_score(
                                    self.db,
                                    loop_id=self.loop_id,
                                    user_id=self.user_id,
                                    project_id=self.project_id,
                                    phase="execute", path=path,
                                    score=_rr_score,
                                )
                                if _rr_score.tier == _rr.TIER_WARN_SHIP:
                                    await self._narrate(
                                        step="execute", tone="warn",
                                        text=(f"risk WARN on {path} "
                                              f"(score={_rr_score.score})"),
                                        correlation_id=f"risk:{path}",
                                    )
                                elif _rr_score.tier == _rr.TIER_PAUSE_FOR_FOUNDER:
                                    if await _rr.should_halt(self.db, _rr_score):
                                        logger.warning(
                                            "[loop %s] risk PAUSE_FOR_FOUNDER "
                                            "halting file %s (score=%s)",
                                            self.loop_id, path,
                                            _rr_score.score)
                                        await self._narrate(
                                            step="execute", tone="danger",
                                            text=(f"PAUSE_FOR_FOUNDER on "
                                                  f"{path} — halted "
                                                  f"(score={_rr_score.score})"),
                                            correlation_id=f"risk:{path}",
                                        )
                                        return None
                                    # Shadow mode — narrate but proceed.
                                    await self._narrate(
                                        step="execute", tone="warn",
                                        text=(f"risk PAUSE_FOR_FOUNDER on "
                                              f"{path} (shadow mode — score="
                                              f"{_rr_score.score})"),
                                        correlation_id=f"risk:{path}",
                                    )
                            except Exception as _rr_err:      # noqa: BLE001
                                logger.warning(
                                    "[loop %s] risk_routing skipped: %r",
                                    self.loop_id, _rr_err)
                            return {"path": path, "content": result["output"]}
                        # 2026-08 hardening (F2) — additive: a cost-cap
                        # breach must PAUSE the whole loop (once), not
                        # silently skip this file and retry-cap on the
                        # next one. Distinguish it from every other
                        # manual_review/fail reason below.
                        if result.get("error_code") == "COST_CAP_REACHED":
                            raise _CostCapPaused(
                                result.get("reasoning")
                                or "Monthly task budget reached."
                            )
                        # manual_review / no usable content on an existing
                        # file → targeted patch fallback before giving up.
                        if current:
                            _hp = await self._try_hunk_patch(path, current, force=True)
                            if _hp is not None:
                                return _hp
                        # manual_review or fail → skip this file; verify
                        # phase will surface anything else that breaks.
                        logger.warning(
                            "[parliament] file %s status=%s — skipping "
                            "(reason: %s)",
                            path, result.get("status"),
                            result.get("reasoning", "")[:200],
                        )
                        return None

                # ── 2026-08-27 · P3 — per-artifact bounded retry ──────
                # Root cause fixed here: a SINGLE empty/manual-review
                # generation for one file used to end that file's
                # chances permanently on the first pass. If it was the
                # ONLY file requested, the whole loop failed with an
                # opaque message; if it was one of several, it silently
                # vanished from `submitted_files` with no trace. Two
                # tries per artifact before we give up on it — cheap
                # (no LLM cost for the deterministic binary/huge-file
                # skips, which fail identically both times) and it's
                # exactly the class of failure ("LLM produced no
                # usable content") most likely to succeed on a retry.
                _MAX_ARTIFACT_ATTEMPTS = 2

                _ckpt_ctx: dict = {"fp": "", "pre": {}}

                async def _gen_retry_core(path):
                    from services.loop_retry_policy import (
                        retry_decision as _retry_decision,
                    )

                    last_result = None
                    _no_council.discard(path)
                    for attempt in range(1, _MAX_ARTIFACT_ATTEMPTS + 1):
                        _fail_kind.pop(path, None)
                        last_result = await _gen_via_parliament(path, attempt=attempt)
                        if last_result:
                            return last_result
                        _d = _retry_decision(
                            _fail_kind.get(path, "capability"), attempt)
                        if not _d["retry"]:
                            return None     # balance/auth block: stop
                        if not _d["council"]:
                            _no_council.add(path)
                        if attempt < _MAX_ARTIFACT_ATTEMPTS:
                            await self._narrate(
                                step="execute", tone="warn",
                                text=f"Retrying {path} "
                                     f"(attempt {attempt + 1}/{_MAX_ARTIFACT_ATTEMPTS})",
                                correlation_id=f"execute:{path}",
                            )
                    return None

                async def _gen_with_bounded_retry(path):
                    from services import loop_checkpoint as _ck
                    return await _ck.generate_with_checkpoint(
                        self.db, self.loop_id, self.user_id, _ckpt_ctx["fp"],
                        path, _gen_retry_core, _ckpt_ctx["pre"])

                # Phase 1 (ORA speed plan) — checkpoint resume (flag
                # LOOP_CHECKPOINT_RESUME, default OFF: no reads/writes).
                # Load what an earlier attempt already generated; the
                # wrapper below reuses it instead of calling the LLM again.
                from services import loop_checkpoint as _ckpt
                _ckpt_ctx["fp"] = _ckpt.fingerprint(plan, self.user_message)
                _ckpt_ctx["pre"] = await _ckpt.load_files(
                    self.db, self.loop_id, self.user_id, _ckpt_ctx["fp"], list(paths))
                if _ckpt_ctx["pre"]:
                    await self._narrate(
                        step="execute", tone="pending",
                        text=(f"Resuming: {len(_ckpt_ctx['pre'])}/{len(paths)} "
                              f"file(s) already generated, skipping them"),
                        correlation_id="execute:checkpoint",
                    )
                _tasks = [_gen_with_bounded_retry(p) for p in paths]
                _results = await asyncio.gather(*_tasks, return_exceptions=False)
                generated = [r for r in _results if r]
                failed_paths = [p for p, r in zip(paths, _results) if not r]
                logger.info(
                    "[parliament] EXECUTE generated %d/%d files "
                    "(after up to %d attempts each)",
                    len(generated), len(paths), _MAX_ARTIFACT_ATTEMPTS,
                )
        except _CostCapPaused as e:
            # 2026-08 hardening (F2) — additive: budget PAUSE, not FAILED.
            await self._pause_for_cost_cap("execute", e.message)
            return
        except Exception as e:                              # noqa: BLE001
            logger.exception("[loop %s] EXECUTE — parliament raised", self.loop_id)
            await self._fail("execute", f"Code generation failed: {e}")
            return

        if not generated:
            # 2026-08-27 · P3 — honest, actionable zero-residue failure.
            # Nothing was generated → nothing will be committed (SHIP
            # never runs on a failed EXECUTE) — this loop is a true
            # zero-residue failure, and the message now says so
            # explicitly instead of the old opaque one-liner that gave
            # the user no path forward.
            per_file_diag: list[dict] = []
            for p, res in zip(paths, _results):
                if res is None:
                    per_file_diag.append({
                        "path":     p,
                        "outcome":  "skipped_or_error",
                    })
                else:
                    per_file_diag.append({
                        "path":     res.get("path"),
                        "outcome":  "success",
                        "bytes":    len((res.get("content") or "")),
                    })
            logger.warning(
                "[loop %s] EXECUTE — generate_files returned 0 files. "
                "Per-file diag: %s", self.loop_id, per_file_diag,
            )
            try:
                await self.db.loop_run_log.insert_one({
                    "loop_id":     self.loop_id,
                    "user_id":     self.user_id,
                    "project_id": self.project_id,
                    "kind":        "execute_empty_output",
                    "planned_paths": paths,
                    "per_file":     per_file_diag,
                    "ts":           _iso(),
                    "created_at":   _now(),
                })
            except Exception as e:                            # noqa: BLE001
                logger.debug(
                    "[loop %s] execute_empty_output audit write "
                    "failed (non-fatal): %r", self.loop_id, e,
                )
            _n = len(paths)
            await self._fail(
                "execute",
                (f"Couldn't generate usable content for "
                 f"{'the' if _n == 1 else 'any of the ' + str(_n)} planned "
                 f"file{'s' if _n != 1 else ''} after {_MAX_ARTIFACT_ATTEMPTS} "
                 f"attempt{'s' if _MAX_ARTIFACT_ATTEMPTS != 1 else ''} each. "
                 f"Nothing was written or committed — this run made zero "
                 f"changes to your repo. This usually means a file is too "
                 f"large for a single-pass rewrite, or the request is "
                 f"unclear to the model.\n\nOptions: retry this step, ask "
                 f"me to show exactly what failed per file, or ask me to "
                 f"re-plan with a narrower scope."),
                data={
                    "zero_residue": True,
                    "per_file_diag": per_file_diag,
                    "options": ["retry_step", "show_details", "replan"],
                },
            )
            return

        if failed_paths:
            # 2026-08-27 · P3 — honest PARTIAL-failure state. Previously
            # this case was completely silent: N-of-M files generated,
            # the rest just vanished from `submitted_files` with zero
            # trace in the UI (transcript bug: "wrote 3 of 4 files then
            # failed" with no statement of what happened to the 3).
            # Three good writes must not be burned by one empty
            # generation — we KEEP the successful files and continue,
            # but the user is told exactly what was kept vs what needs
            # review, by name, before the pipeline moves on.
            self.context["generation_failures"] = [
                {"path": p, "reason": "no usable content after "
                 f"{_MAX_ARTIFACT_ATTEMPTS} attempts"} for p in failed_paths
            ]
            _kept_msg = (
                f"Kept {len(generated)} of {len(paths)} planned file(s) — "
                f"{len(failed_paths)} need review: "
                f"{', '.join(failed_paths)} (no usable content after "
                f"{_MAX_ARTIFACT_ATTEMPTS} attempts each). Continuing with "
                f"the {len(generated)} good write(s)."
            )
            logger.warning("[loop %s] EXECUTE — partial generation: %s",
                           self.loop_id, _kept_msg)
            try:
                await self.db.loop_run_log.insert_one({
                    "loop_id":     self.loop_id,
                    "user_id":     self.user_id,
                    "project_id":  self.project_id,
                    "kind":        "execute_partial_generation",
                    "kept":        [f["path"] for f in generated],
                    "failed":      failed_paths,
                    "ts":          _iso(),
                    "created_at":  _now(),
                })
            except Exception:
                pass
            await self._emit(
                LoopState.EXECUTING, "execute",
                step=2, total_steps=5,
                message=_kept_msg,
                data={"kind": "partial_generation",
                      "kept": [f["path"] for f in generated],
                      "failed": failed_paths},
            )
            await self._narrate(
                step="execute", tone="warn", text=_kept_msg,
                correlation_id="execute:partial_generation",
            )

        # Persist + emit per-file events so the frontend can show
        # real progress.
        for i, f in enumerate(generated, start=1):
            self.context["files_changed"].append(f["path"])
            await _persist_session(self.db, self._doc())
            await self._emit(
                LoopState.EXECUTING, "execute",
                step=2, total_steps=5,
                message=f"Wrote {f['path']} ({i}/{len(generated)})",
                data={"file": f["path"], "index": i, "total": len(generated),
                      "bytes": len(f.get("content") or "")},
            )
            # Iter 309 · Narration — SUCCESS resolves the pending
            # "Writing {path}" line green (same correlation_id).
            await self._narrate(
                step="execute", tone="success",
                text=f"Wrote {f['path']}",
                correlation_id=f"execute:{f['path']}",
                extra={"index": i, "total": len(generated)},
            )

        self.context["submitted_files"] = generated
        await _persist_session(self.db, self._doc())
        from services import loop_checkpoint as _ckpt_done
        await _ckpt_done.clear(self.db, self.loop_id, self.user_id)
        logger.info("[loop %s] EXECUTE DONE — %d files in submitted_files",
                    self.loop_id, len(generated))

    async def _try_hunk_patch(self, path: str, current: str,
                              force: bool = False) -> dict | None:
        """Phase 2 — hunk-patch a file above the single-pass ceiling.
        Returns {"path", "content"} or None (flag off / could not patch).
        force=True is the failure fallback (2026-12-30 live): a whole-file
        rewrite already truncated/timed out, so targeted patching is the
        recovery path for every user, not a flag-gated experiment."""
        from services import loop_hunks as _hunks
        if not force and not _hunks.is_enabled():
            return None
        from core.parliament import Parliament
        from services.loop_execute import PER_FILE_TIMEOUT_S
        _parl = Parliament(db=self.db)

        async def _llm(prompt: str) -> str:
            res = await asyncio.wait_for(
                _parl.run(task=prompt, context={
                    "file_path": path, "task_type": "code_fix",
                    "loop_session_id": self.loop_id, "user_id": self.user_id,
                    "single_model": True, "max_tokens_override": 4_000}),
                timeout=PER_FILE_TIMEOUT_S)
            return str((res or {}).get("output") or "")

        # Plan bullets carry the exact anchors; user message alone
        # scored the hunk window onto the wrong region (SPG live).
        _plan = self.context.get("plan") or {}
        _task = "\n".join(filter(None, [
            self.user_message or "",
            str(_plan.get("title") or ""),
            "\n".join(f"- {b}" for b in (_plan.get("bullets") or [])[:12]),
            f"FILE: {path}",
        ]))
        new = await _hunks.patch_large_file(current, _task, path, _llm)
        if new is None:
            return None
        await self._narrate(
            step="execute", tone="pending",
            text=f"Patched {path} with targeted edits",
            correlation_id=f"execute:{path}")
        return {"path": path, "content": new}

    # ── Phase 3 — Verify (Phase C: real ruff/eslint + self-heal) ────
    def _apply_integrity_guard_to_report(
        self, report: dict, file_objs: list[dict],
    ) -> None:
        """Iter 318 · Bug 2 (hardened after bug_testing_agent RCA).

        In-place mutation of a verify_files() report so that:
          1. Every row is re-scanned for elision markers + size-delta
             regardless of linter status (skip / pass / fail).
          2. A guard hit downgrades the row to ok=false, attaches
             `integrity_guard` metadata, and appends a distinct
             `integrity_guard:<rule>` line to `report["errors"]`.
          3. `report["ok"]` is recomputed from the mutated results.

        Why this had to be extracted from `_do_verify`:
        the self-heal loop calls `verify_files()` again on a subset
        and merges those rows BACK into `report["results"]`. Without
        this helper being re-invoked after that merge, a fresh row
        with linter='skip' + ok:true silently overwrote the earlier
        downgrade, restoring the exact `.md skip == pass` incident
        the guard was meant to prevent (bug_testing_agent, Iter 318).
        """
        try:
            from services.loop_integrity_guard import check_file_integrity
            _orig_bytes = self.context.get("original_bytes_by_path") or {}
            _content_by_path = {
                f["path"]: (f.get("content") or "") for f in file_objs
            }
            for _row in report.get("results", []):
                _path = _row.get("path")
                _v = check_file_integrity(
                    path=_path,
                    submitted_content=_content_by_path.get(_path, ""),
                    repo_bytes=int(_orig_bytes.get(_path) or 0),
                    original_request=self.user_message or "",
                    action="edit",
                )
                if not _v:
                    continue
                _row["ok"] = False
                _row["integrity_guard"] = _v
                _reason = _v.get("rule_fired") or "integrity_guard"
                _row["stderr"] = (_row.get("stderr") or "") + (
                    f"\nintegrity_guard: {_reason} "
                    f"(path={_v.get('offending_path')})"
                )
                # Dedupe error lines so repeated sweeps don't grow
                # the error list unboundedly.
                _err_line = f"{_path}: integrity_guard:{_reason}"
                _errors = report.setdefault("errors", [])
                if _err_line not in _errors:
                    _errors.append(_err_line)
            report["ok"] = all(
                r.get("ok") for r in report.get("results", [])
            )
        except Exception as _ig_err:                          # noqa: BLE001
            logger.exception(
                "[loop %s] VERIFY integrity guard crashed: %r",
                self.loop_id, _ig_err,
            )
            report["ok"] = False
            _errors = report.setdefault("errors", [])
            _err_line = f"integrity_guard_error: {type(_ig_err).__name__}"
            if _err_line not in _errors:
                _errors.append(_err_line)

    async def _do_verify(self) -> None:
        """Iter 212m-131 — Rewritten to kill the verify-storm bug.

        Root cause being fixed (bugs #2 + #3 + #4 from RCA):
          • Old code looped `MAX_VERIFY_RETRIES = 3` times, where each
            iteration ran `verify_files()` against ALL files + called
            `self_heal()` per failing file.  5 files × 3 attempts ×
            ~25 s self-heal LLM = ~375 s; the verify phase budget was
            180 s, so the phase always timed out → `_with_budget`
            auto-restarted from scratch, repeating the same work for
            ~9 minutes before _fail().  Pure storm.
          • The two constants (`MAX_VERIFY_RETRIES=3`,
            `MAX_SELF_HEALS=2`) had a coincidental equality
            (`attempt >= MAX_SELF_HEALS + 1` == `attempt >= 3` ==
            `MAX_VERIFY_RETRIES`) that broke immediately if either was
            tuned.  Now we have a single source of truth.
          • `self_heal()` had NO timeout — a stalled LLM streaming
            response hung the whole phase.

        New design:
          • ONE pass + up to MAX_SELF_HEALS healing rounds.
          • Each `self_heal()` call is wrapped in
            asyncio.wait_for(SELF_HEAL_LLM_TIMEOUT_S=60).
          • Only re-verify files that were healed (not the ones
            already passing).  Cuts repeat work by ~70% on mixed
            pass/fail batches.
          • Cancellation is propagated cleanly (raise, don't catch).
        """
        self.state = LoopState.VERIFYING
        self.phase = "verify"
        await self._emit(LoopState.VERIFYING, "verify",
                         step=3, total_steps=5,
                         message="Verifying changes…")

        file_objs: list[dict] = list(self.context.get("submitted_files") or [])
        if not file_objs:
            # No files to verify (Phase A path / plan-only loops).
            self.context["verification_results"] = {
                "ok": True, "results": [], "errors": [],
                "skipped_no_files": True,
            }
            return

        from services.loop_verify import verify_files

        # Iter 309 · Narration — test-run-start pending.
        # correlation_id = "verify:pass_1" pairs with the first
        # verify_files() report.
        await self._narrate(
            step="verify", tone="pending",
            text="Running lint and type checks",
            correlation_id="verify:pass_1",
        )

        # Initial verify pass.
        report = await verify_files(file_objs)

        # ═══════════════════════════════════════════════════════════
        # Iter 318 · Bug 2 — Skip-linter ≠ pass  (INITIAL sweep)
        # Re-applied after every subset reverify inside the self-heal
        # loop below — see `_apply_integrity_guard_to_report`.
        # ═══════════════════════════════════════════════════════════
        self._apply_integrity_guard_to_report(report, file_objs)

        self.context["verification_results"] = report
        if report["ok"]:
            # Iter 309 · Narration — SUCCESS resolves pending line green.
            await self._narrate(
                step="verify", tone="success",
                text="All checks passed",
                correlation_id="verify:pass_1",
            )
            # Iter 272 Feature 1.5 — every Vanguard verdict is
            # audit-logged. A pass is just as important to record
            # as a fail (a drift job may notice the pass-rate
            # trending upward suspiciously).
            try:
                from services import loop_audit_log as _lal
                await _lal.log(
                    self.db, loop_id=self.loop_id, phase="verify",
                    kind=_lal.KIND_VANGUARD, verdict=_lal.VERDICT_PASS,
                    detail={"files": len(file_objs),
                             "self_heal_attempts": 0},
                )
            except Exception:
                pass
            return  # Everything passed first try.

        # Up to MAX_SELF_HEALS healing rounds.  Each round only
        # touches the files that failed in the PREVIOUS report —
        # passing files stay locked in so we don't re-lint them.
        #
        # Feb 2026 · Retry-genuinely-different bug — founder report:
        # "when the independent verifier rejects a diff, the retry
        # produces the identical failed attempt". Root cause: the
        # `all_attempts` list passed to `parliament.SelfHeal.heal()`
        # was built fresh every iteration with ONLY the current
        # broken state, so the healer's "PRIOR FAILED ATTEMPTS"
        # history block (which explicitly instructs "Do NOT repeat
        # the same fix") never fired past `len > 1`. Now we
        # accumulate per-file history across all heal rounds so
        # every retry sees every prior failed output + error, and
        # the "Do NOT repeat" prompt actually engages.
        # Feb 2026 · Retry-cap hard enforcement — founder repro:
        # "MAX_SELF_HEALS = 2 but chat shows 4+ 'Verify failed after
        # 2 attempts' events in one run". Root cause: `heal_attempt`
        # was scoped to a single `_do_verify` call. Each outer
        # verify-retry (user-clicked resume, independent-verifier
        # rejection auto-resume, ship-block re-execute) re-entered
        # `_do_verify` with a fresh `heal_attempt = 1` counter → net
        # 2×N heals across one loop run.
        #
        # Fix: track `total_heal_attempts` in `self.context`. This
        # counter climbs across EVERY heal attempt in the loop's
        # lifetime. When it hits MAX_SELF_HEALS (2) globally, we
        # HARD-FAIL the loop instead of pausing for user — user's
        # explicit ask: "loop halts at exactly 2 heal attempts and
        # surfaces a terminal state (not a silent retry)".
        _global_healed = int(self.context.get("total_heal_attempts", 0))
        if _global_healed >= MAX_SELF_HEALS:
            await self._narrate(
                step="verify", tone="danger",
                text=(f"Global heal cap reached ({_global_healed}/"
                      f"{MAX_SELF_HEALS}) — halting loop"),
                correlation_id="verify:global_cap",
            )
            await self._fail(
                "verify",
                (f"Self-heal exhausted globally: {_global_healed} of "
                 f"{MAX_SELF_HEALS} attempts consumed across this loop "
                 f"run. Loop halted. Start a fresh run with a narrower "
                 f"brief or the failing files fixed manually."),
            )
            return

        per_file_attempt_history: dict[str, list[dict]] = {}
        # SIM (2026-12-01) — per-file heal entries for this run,
        # recorded with the subset re-verify's MEASURED numbers
        # after each heal round (popped as they are recorded).
        sim_heal_entries: dict[str, dict] = {}
        for heal_attempt in range(1, MAX_SELF_HEALS + 1):
            if self._cancelled:
                return
            failing_indices = [
                i for i, r in enumerate(report["results"]) if not r["ok"]
            ]
            if not failing_indices:
                break  # All healed.

            await self._emit(
                LoopState.SELF_HEALING, "self_heal",
                step=3, total_steps=5,
                message=(
                    f"Self-heal attempt {heal_attempt}/{MAX_SELF_HEALS} — "
                    f"rewriting {len(failing_indices)} file(s)…"
                ),
                data={"errors_preview": report["errors"][:10],
                      "failing_count":  len(failing_indices),
                      "total_heal_attempts": int(
                          self.context.get("total_heal_attempts", 0)
                      ) + 1,
                      "max_heal_attempts": MAX_SELF_HEALS},
            )
            # Feb 2026 · Retry-cap fix — every heal attempt increments
            # the loop-wide counter so a fresh `_do_verify` re-entry
            # can't get another 2 free attempts. Also short-circuits
            # AFTER emitting the attempt narration (so the frontend
            # chip sees a genuine "N/2" progression) if this attempt
            # would exceed the cap.
            self.context["total_heal_attempts"] = int(
                self.context.get("total_heal_attempts", 0)
            ) + 1
            if self.context["total_heal_attempts"] > MAX_SELF_HEALS:
                await self._fail(
                    "verify",
                    (f"Global self-heal cap exceeded "
                     f"({self.context['total_heal_attempts']}/"
                     f"{MAX_SELF_HEALS}). Loop halted."),
                )
                return
            # Iter 309 · Narration — WARNING pending. Resolved by the
            # per-round done narration emitted right after the heal
            # inner loop finishes (or by a final danger if the outer
            # loop exhausts all attempts).
            await self._narrate(
                step="verify", tone="warning",
                text=(f"Self-heal attempt {heal_attempt}/{MAX_SELF_HEALS} — "
                      f"rewriting {len(failing_indices)} file(s)"),
                correlation_id=f"verify:heal_{heal_attempt}",
            )

            # Self-heal each failing file with a HARD timeout per call
            # (bug #4 fix) so one stalled LLM stream can't hang the
            # whole phase.  Healed content replaces the bad version
            # in `file_objs` in-place.
            for idx in failing_indices:
                if self._cancelled:
                    return
                f = file_objs[idx]
                r = report["results"][idx]
                # Backup pre-heal version (G4).
                with contextlib.suppress(Exception):
                    await record_backup(self.db, self.loop_id,
                                        f["path"], f["content"])
                try:
                    from services.loop_verify import apply_ruff_autofix as _ruff_fix
                    _auto = _ruff_fix(f.get("content") or "",
                                      [r.get("stdout") or "", r.get("stderr") or ""] + report["errors"])
                    if _auto is not None:
                        file_objs[idx] = {"path": f["path"], "content": _auto}
                        self.context["self_heals_performed"].append({
                            "phase": "verify", "attempt": heal_attempt,
                            "file": f["path"], "applied": True, "via": "ruff-fix"})
                        continue
                    # Iter 212m-150 — Parliament healer replaces the
                    # single-LLM-call self_heal.  The healer.heal()
                    # method runs under the same SELF_HEAL_LLM_TIMEOUT_S
                    # budget, threads prior failed attempts into the
                    # prompt so it can't repeat the same fix, and
                    # bumps temperature slightly per round.
                    from core.parliament import Parliament as _P
                    _parl = _P(db=self.db)
                    # Iter 362 · Bug — reproducible self-heal failure
                    # on files where the LLM introduced a
                    # structural violation (e.g. import inside a
                    # function body → E402). The heal prompt didn't
                    # tell the healer WHERE constraints matter, so
                    # each attempt reshuffled things in a fresh way
                    # that still tripped the same rule.
                    #
                    # Fix: inject explicit structural-preservation +
                    # import-placement guidance into `heal_task`.
                    # These rules are LANGUAGE-AGNOSTIC (any healer
                    # picking up a Python or JS file needs them) —
                    # the healer already sees the LINT ERRORS block
                    # so it can decide which rules apply.
                    heal_task = (
                        f"Original user request:\n{self.user_message}\n\n"
                        f"File path: {f['path']}\n\n"
                        f"--- LINT ERRORS ---\n"
                        + "\n".join(
                            ([r.get("stdout") or r.get("stderr") or ""]
                             + report["errors"])[:25]
                        )
                        + "\n--- END ERRORS ---\n\n"
                        "STRUCTURAL RULES (obey ALL of these while healing):\n"
                        " 1. Preserve every existing function/class "
                        "signature and top-level constant unless the "
                        "user request explicitly asks to change them. "
                        "Do NOT rename, reorder, or drop existing symbols.\n"
                        " 2. All `import` / `from ... import` "
                        "statements MUST live at the TOP of the file "
                        "(after the module docstring, before any code). "
                        "Never place an import inside a function body — "
                        "that emits E402. If a needed import is missing, "
                        "add it at the top; if one is already inside a "
                        "function, MOVE it to the top.\n"
                        " 3. When adding validation, error handling, or "
                        "auth checks: insert the new lines at the FIRST "
                        "logical position inside the target function "
                        "(after any existing preamble like secret / auth "
                        "checks, BEFORE the main side-effect call). "
                        "Do NOT wrap the entire function body in a new "
                        "try/if that changes indentation of untouched "
                        "lines.\n"
                        " 4. Preserve import ordering: stdlib → third-"
                        "party → local, with a blank line between "
                        "groups. Do NOT alphabetize or reorder groups "
                        "the user didn't ask you to touch.\n"
                        " 5. Do NOT introduce unused variables (F841) "
                        "or unused imports (F401). If your fix leaves "
                        "one behind, remove it before returning.\n"
                        " 6. Return the COMPLETE final file body — "
                        "no fences, no elision markers, no summaries.\n"
                    )
                    last_err = (r.get("stdout") or r.get("stderr") or "") + "\n" + "\n".join(report["errors"][:8])
                    # Feb 2026 · Retry-genuinely-different — append the
                    # current failing state to this file's cumulative
                    # history BEFORE calling the healer, so round N
                    # sees rounds 1..N-1 as prior failures and the
                    # healer's "Do NOT repeat the same fix" instruction
                    # can actually diverge from earlier attempts.
                    file_hist = per_file_attempt_history.setdefault(f["path"], [])
                    file_hist.append({
                        "output": f["content"],
                        "score":  0.0,
                        "error":  last_err,
                    })
                    # SIM (2026-12-01) — predicted-first record:
                    # this file's heal is an attempt on the recurring
                    # lint problem keyed by its rule code (E402,
                    # F841, ...). The outcome is recorded after the
                    # subset re-verify, with its measured numbers.
                    _rule = _sim_rule_code(last_err)
                    from services import sim as _sim
                    sim_heal_entries[f["path"]] = _sim_begin(
                        _sim.problem_group("loop-verify-heal", _rule),
                        "self-heal %s in %s" % (_rule, f["path"]),
                        last_err[:500] if last_err else _rule,
                        "lint errors resolved; file passes re-verify",
                        "lint-heal@%s#%s" % (f["path"], _rule))
                    heal_result = await asyncio.wait_for(
                        _parl.healer.heal(
                            task=heal_task,
                            all_attempts=list(file_hist),
                            round_num=heal_attempt,
                            max_rounds=MAX_SELF_HEALS,
                        ),
                        timeout=SELF_HEAL_LLM_TIMEOUT_S,
                    )
                    if heal_result.get("status") == "retry":
                        healed = heal_result.get("output")
                    else:
                        # status ∈ {"escalate", "circuit_open"} →
                        # existing behaviour (None → mark file failed).
                        # `circuit_open` means the upstream LLM is sick;
                        # the legacy heal path could also fail similarly,
                        # so we let the outer phase budget handle it.
                        healed = None
                except asyncio.TimeoutError:
                    logger.warning(
                        "[loop %s] parliament healer timed out for %s "
                        "(%ds budget)",
                        self.loop_id, f["path"], SELF_HEAL_LLM_TIMEOUT_S,
                    )
                    healed = None
                except asyncio.CancelledError:
                    raise
                except Exception as e:                       # noqa: BLE001
                    logger.warning(
                        "[loop %s] parliament healer raised for %s: %r",
                        self.loop_id, f["path"], e,
                    )
                    healed = None

                if healed:
                    file_objs[idx] = {"path": f["path"], "content": healed}
                self.context["self_heals_performed"].append({
                    "phase":   "verify",
                    "attempt": heal_attempt,
                    "file":    f["path"],
                    "applied": bool(healed),
                    "ts":      _iso(),
                })

            # Re-verify ONLY the files we just healed (not the ones
            # that passed earlier) — they were already verified, no
            # point spending another ruff/eslint subprocess on them.
            self.context["submitted_files"] = file_objs
            healed_subset = [file_objs[i] for i in failing_indices]
            subset_report = await verify_files(healed_subset)
            # Merge the subset's verdict back into the full report so
            # context["verification_results"] keeps a complete picture.
            results = list(report["results"])
            for sub_i, full_i in enumerate(failing_indices):
                results[full_i] = subset_report["results"][sub_i]
            errors = [
                e for i, e in enumerate(report["errors"])
                if not any(e.startswith(f["path"] + ":")
                           for f in (file_objs[i] for i in failing_indices))
            ]
            errors.extend(subset_report["errors"])
            report = {
                "ok":      all(r["ok"] for r in results),
                "results": results,
                "errors":  errors,
            }
            # ── Iter 318 · Bug 2 (post-heal re-sweep) ─────────────
            # bug_testing_agent RCA: `verify_files` on a subset
            # doesn't know about the integrity guard. Without this
            # re-sweep, a `.md → linter: skip` row could flip back
            # to ok:true while the healer either did nothing or
            # escalated, silently reopening the exact incident the
            # guard was built to close. Pre-ship still catches it,
            # but the verify contract must NOT report ok:true for
            # a body that still carries an elision marker.
            self._apply_integrity_guard_to_report(report, file_objs)
            self.context["verification_results"] = report
            self.state = LoopState.VERIFYING
            await _persist_session(self.db, self._doc())
            # SIM (2026-12-01) — record each healed file's outcome
            # with the subset re-verify's MEASURED numbers (kept
            # when its re-verify passed, reverted otherwise).
            for sub_i, full_i in enumerate(failing_indices):
                _f = file_objs[full_i]
                _entry = sim_heal_entries.pop(_f["path"], None)
                if _entry is None:
                    continue
                _sub = subset_report["results"][sub_i]
                if _sub.get("ok"):
                    _sim_outcome(
                        _entry,
                        "verify passed after heal: 1/1 files ok, "
                        "0 errors", "kept")
                else:
                    _detail = ((_sub.get("stdout") or "")
                               + (_sub.get("stderr") or ""))[:200]
                    _sim_outcome(
                        _entry,
                        "verify still failing after heal: %s"
                        % (_detail or "lint errors remain"),
                        "reverted")
            if report["ok"]:
                self.context["self_heals_performed"].append({
                    "phase":   "verify",
                    "attempt": heal_attempt,
                    "ok":      True,
                    "ts":      _iso(),
                })
                # Iter 309 · Narration — SUCCESS resolves the pending
                # heal-attempt line green.
                await self._narrate(
                    step="verify", tone="success",
                    text=f"Self-heal {heal_attempt} fixed all files",
                    correlation_id=f"verify:heal_{heal_attempt}",
                )
                return

        # MAX_SELF_HEALS exhausted with files still failing — pause
        # for user input (G1 — no silent failures).
        # Feb 2026 · Verify-phase retry cap — store failing files + top
        # errors in context so pause_response(retry) can inject them
        # into the executor feedback for the next outer attempt, and
        # so each subsequent retry sees genuinely different context.
        # W3 · 2026-08 — reinstated PAUSED_FOR_USER as the source of
        # truth per tests/test_iter309_phase03_self_heal_paused.py
        # (founder rationale: FAILED throws away all plan+execute work;
        # PAUSED lets the founder step in with context intact). A prior
        # "Feb 2026 · Terminal hard-fail" change had silently routed
        # this to LoopState.FAILED without updating that guard test —
        # reverted. LOOP_SELF_HEAL_EXHAUSTED taxonomy code kept, now
        # attached to this (correct) pause path instead.
        _failing_files = [
            r["path"] for r in report["results"] if not r["ok"]
        ]
        self.context["verify_failed_files"] = _failing_files
        self.context["verify_last_errors"]  = report["errors"][:25]
        from core.errors import ErrorCode as _ErrorCode
        self.context["error_code"] = _ErrorCode.LOOP_SELF_HEAL_EXHAUSTED.value
        self.state = LoopState.PAUSED_FOR_USER
        await _persist_session(self.db, self._doc())
        await self._emit(
            LoopState.PAUSED_FOR_USER, "verify",
            step=3, total_steps=5,
            message=(
                f"Verify failed after {MAX_SELF_HEALS} self-heal "
                "attempts. Your input needed."
            ),
            data={"errors": report["errors"][:25],
                  "failed_files": _failing_files,
                  "error_code": self.context["error_code"],
                  "verify_retry_count": int(
                      self.context.get("verify_retry_count", 0)
                  ),
                  "max_verify_retries": 3},
            requires_user_action=True,
        )
        # Iter 309 · Narration — DANGER as the FINAL narration for the
        # verify step. The last-event tone is what drives the ECG strip
        # to flatline red for this step (founder Part 1.6 rule).
        await self._narrate(
            step="verify", tone="danger",
            text=f"Verify failed after {MAX_SELF_HEALS} attempts",
            correlation_id="verify:final",
        )

    # ── Phase 4 — Scan (Phase C: real security-scan engine, direct internals) ──
    async def _do_scan(self) -> None:
        self.state = LoopState.SCANNING
        self.phase = "scan"
        await self._emit(LoopState.SCANNING, "scan",
                         step=4, total_steps=5,
                         message="Running Vanguard security scan…")
        # Iter 309 · Narration — pending scan-start.
        # correlation_id = "scan:vanguard" pairs with scan-result below.
        # 2026-08-27 — CORRECTED (see ci_check_machinery_leak_copy.py
        # investigation): "Vanguard" is NOT an internal codename to
        # hide — it's the product's own public, marketed feature name
        # (landing page: "Vanguard Security", "Vanguard 2.0"; the chat
        # UI itself shows "Vanguard active" / "Waiting for Vanguard
        # scan…"). A prior pass in this same session mistakenly
        # stripped it from here, which made this ONE line inconsistent
        # with every other surface. Reverted.
        await self._narrate(
            step="scan", tone="pending",
            text="Running Vanguard security scan",
            correlation_id="scan:vanguard",
        )
        try:
            # Iter 212m-132 — Diff-only scan. The old path called
            # `_run_security_scan` which scanned the ENTIRE repo
            # (up to 200 files), so pre-existing vulns in untouched
            # files / lines blocked every Loop commit. Now we ONLY
            # scan the files this loop actually changed, AND only
            # flag findings on lines the patch added/modified.
            submitted_files = list(self.context.get("submitted_files") or [])
            if submitted_files:
                results = await _run_diff_security_scan(
                    self.db, self.user_id, self.project_id, submitted_files,
                )
            else:
                # No submitted files (Phase A / plan-only loops) →
                # fall through to the legacy full-repo scan because
                # there's no diff to compare against.
                results = await _run_security_scan(self.user_id,
                                                   self.project_id)
            self.context["scan_results"] = results
            crit = (results.get("summary", {})
                           .get("by_severity", {}).get("critical", 0))
            high = (results.get("summary", {})
                           .get("by_severity", {}).get("high", 0))
            if crit > 0:
                self.state = LoopState.PAUSED_FOR_USER
                await _persist_session(self.db, self._doc())
                await self._emit(
                    LoopState.PAUSED_FOR_USER, "scan",
                    step=4, total_steps=5,
                    message=f"{crit} critical finding(s) introduced by this "
                            f"patch — review required.",
                    data={"summary": results.get("summary", {}),
                          "findings": (results.get("findings") or [])[:25],
                          "diff_mode": results.get("diff_mode", False)},
                    requires_user_action=True,
                )
                # Iter 309 · Narration — DANGER resolves scan pending
                # red. This is the LAST narration for the scan step
                # before phase transition → ECG flatlines red.
                await self._narrate(
                    step="scan", tone="danger",
                    text=f"{crit} critical finding{'s' if crit != 1 else ''}",
                    correlation_id="scan:vanguard",
                )
            elif high > 0:
                # High is a soft warn — emit but continue.
                await self._emit(
                    LoopState.SCANNING, "scan",
                    step=4, total_steps=5,
                    message=f"{high} high finding(s) introduced — continuing with caution.",
                    data={"summary": results.get("summary", {}),
                          "diff_mode": results.get("diff_mode", False)},
                )
                # Iter 309 · Narration — WARNING resolves scan pending
                # amber (not red — high alone doesn't block ship).
                # NOTE: this resolves the pending line but scan step
                # still transitions successfully to ship, so the ECG
                # flatlines green — warning tone here just colors this
                # ONE line amber inside the feed history.
                await self._narrate(
                    step="scan", tone="warning",
                    text=f"{high} high finding{'s' if high != 1 else ''}, continuing",
                    correlation_id="scan:vanguard",
                )
            else:
                # Iter 309 · Narration — SUCCESS when scan is clean.
                # Previously silent — this closed the "did the scan
                # even run?" honesty gap that Part 1 audit flagged.
                await self._narrate(
                    step="scan", tone="success",
                    text="Scan clean, no findings",
                    correlation_id="scan:vanguard",
                )

            # P2-A (2026-08-28) — user-facing bell, "scan_done".
            from services.notifications import emit_notification
            await emit_notification(
                self.db, user_id=self.user_id, type="scan_done",
                text=(f"Scan found {high} high-priority finding{'s' if high != 1 else ''}."
                      if high else "Scan complete — no findings."),
                project_id=self.project_id,
            )

            # ── Iter 212m-190 (Directive Session 2 · Part B) — Full Scan ──
            # Extend the existing Vanguard-only scan with Bug Hunt +
            # HTTP-headers + Docker-CIS on the SAME diff files, gated
            # by change-size so single-file typo fixes stay fast.
            # If Ship was already blocked above (paused_for_user on a
            # Vanguard critical) we skip Full Scan — the user is
            # already reviewing, running more scanners would just
            # add noise.
            if self.state != LoopState.PAUSED_FOR_USER and submitted_files:
                await self._run_full_scan_pass(submitted_files)
        except Exception as e:                          # noqa: BLE001
            # ── Iter 319 · Bug 3 — FAIL-CLOSED on any scan exception ──
            # Live incident: _scan_text NameError crashed the scan
            # but the previous handler wrote scan_results={'error':
            # repr(e)} and RETURNED, letting the state machine
            # proceed to Ship as if the scan had passed. That is
            # the exact wrong default for a security scanner. Now:
            # any exception halts the loop at FAILED with a distinct
            # kind='scan_exception' marker.
            logger.exception(
                "[loop %s] SCAN CRASHED — fail-closed: %r",
                self.loop_id, e,
            )
            await _log_error(self.db, self.loop_id, "scan", repr(e))
            self.context["scan_results"] = {
                "error":       repr(e),
                "fail_closed": True,
            }
            self.context["errors_encountered"].append({
                "phase": "scan",
                "error": f"scan_exception: {type(e).__name__}: {e!r}",
                "ts":    _iso(),
            })
            # Narrate the failure so the ECG ends red on this step.
            try:
                await self._narrate(
                    step="scan", tone="danger",
                    text=f"Scan crashed: {type(e).__name__}",
                    correlation_id="scan:vanguard",
                )
            except Exception:
                pass
            self.state = LoopState.FAILED
            self.phase = "scan"
            await _persist_session(self.db, self._doc())
            try:
                from services.loop_safety import (
                    record_loop_failure, release_loop_lock,
                )
                proj_key = self.project_id or "_no_project"
                await record_loop_failure(
                    self.db, proj_key, self.user_id,
                    "scan", f"scan_exception: {type(e).__name__}",
                )
                await release_loop_lock(
                    self.db, proj_key, self.user_id, self.loop_id,
                )
            except Exception as _safe_err:               # noqa: BLE001
                logger.debug(
                    "[loop %s] scan fail-closed safety hooks: %r",
                    self.loop_id, _safe_err,
                )
            await self._emit(
                LoopState.FAILED, "scan",
                step=4, total_steps=5,
                message=(
                    f"Scan crashed ({type(e).__name__}) — ship "
                    f"blocked. This is fail-closed by design: a "
                    f"broken security scan MUST NOT let the loop "
                    f"reach the ship gate."
                ),
                data={
                    "kind":       "scan_exception",
                    "error_type": type(e).__name__,
                    "error_repr": repr(e)[:400],
                },
                requires_user_action=True,
            )
            return

    async def _run_full_scan_pass(self, submitted_files: list[dict]) -> None:
        """Run the Full-Scan orchestrator on the just-generated files,
        block Ship on self-generated critical/high, and self-heal up to
        MAX_SCAN_HEALS times before surfacing to the user.

        Split out from `_do_scan` so the retry logic is testable in
        isolation and the parent method stays scannable at a glance.
        """
        from services.full_scan_orchestrator import (
            run_full_scan, should_run_full_scan, files_to_text_cache,
            group_findings_for_self_heal,
        )
        from services import loop_full_scan as _lfs

        should_run, reason = should_run_full_scan(submitted_files)
        if not should_run:
            await self._emit(
                LoopState.SCANNING, "scan", step=4, total_steps=5,
                message=f"Full Scan skipped — {reason}",
                data={"full_scan": {"ran": False, "reason": reason}},
            )
            return

        await self._emit(
            LoopState.SCANNING, "scan", step=4, total_steps=5,
            message=f"Full Scan running — {reason}",
        )
        scoped_paths = {f.get("path") or "" for f in submitted_files
                        if f.get("path")}
        result = run_full_scan(files_to_text_cache(submitted_files))
        _lfs.record_scan_health(result)

        # Persist critical/high findings to the backlog collection so
        # Session 3's notification strip has real data to draw from.
        with contextlib.suppress(Exception):
            await _lfs.persist_findings_to_backlog(
                self.db,
                user_id=self.user_id, project_id=self.project_id,
                findings=result.get("findings") or [],
            )

        offending = group_findings_for_self_heal(
            result.get("findings") or [], scoped_paths=scoped_paths,
        )
        self.context["full_scan_results"] = {
            "summary":         result.get("summary"),
            "scanner_status":  result.get("scanner_status"),
            "degraded":        result.get("degraded"),
            "critical_count":  result.get("critical_count"),
            "high_count":      result.get("high_count"),
            "elapsed_seconds": result.get("elapsed_seconds"),
            "self_generated_findings": sum(len(v) for v in offending.values()),
        }

        if not offending:
            await self._emit(
                LoopState.SCANNING, "scan", step=4, total_steps=5,
                message=(
                    f"Full Scan clean — {result['summary']['total']} "
                    f"finding(s) total, 0 in self-generated code "
                    f"({result['elapsed_seconds']}s)."
                ),
                data={"full_scan": {
                    "ran": True,
                    "summary":  result.get("summary"),
                    "degraded": result.get("degraded"),
                    "scanner_status": result.get("scanner_status"),
                }},
            )
            return

        # Ship-block path: run up to MAX_SCAN_HEALS self-heal rounds.
        # The healer used here is the same Parliament-backed healer
        # already used for lint failures — reusing it means one code
        # path, one prompt shape, one behaviour under retry.
        remaining_files = dict(offending)  # {path: [findings]}
        attempt = 0
        while remaining_files and attempt < _lfs.MAX_SCAN_HEALS:
            attempt += 1
            await self._emit(
                LoopState.SCANNING, "scan", step=4, total_steps=5,
                message=_lfs.format_retry_message(attempt, remaining_files),
                data={"full_scan_retry": attempt,
                      "max_retries": _lfs.MAX_SCAN_HEALS,
                      "affected_files": list(remaining_files.keys())},
            )
            healed_any = await self._heal_full_scan_findings(
                remaining_files, submitted_files,
            )
            if not healed_any:
                # Healer returned nothing usable — no point in more retries.
                break
            # Re-scan JUST the changed files after healing so we don't
            # linearly grow scan cost on each retry.
            result = run_full_scan(files_to_text_cache(submitted_files))
            _lfs.record_scan_health(result)
            remaining_files = group_findings_for_self_heal(
                result.get("findings") or [], scoped_paths=scoped_paths,
            )
            self.context["full_scan_results"]["retry_attempts"] = attempt
            self.context["full_scan_results"]["remaining_after_retry"] = (
                sum(len(v) for v in remaining_files.values())
            )
            # SIM — finalize this round's heal entries with the
            # re-scan's MEASURED numbers: 0 findings left in a file
            # = kept, otherwise reverted with the remaining count.
            for _path, _entry in list(
                    getattr(self, "_sim_scan_heal_entries", {}).items()):
                _left = len(remaining_files.get(_path) or [])
                _sim_outcome(
                    _entry,
                    "re-scan after heal: %d finding%s remain in %s"
                    % (_left, "s" if _left != 1 else "", _path),
                    "kept" if _left == 0 else "reverted")
            self._sim_scan_heal_entries = {}

        if remaining_files:
            self.state = LoopState.PAUSED_FOR_USER
            await _persist_session(self.db, self._doc())
            await self._emit(
                LoopState.PAUSED_FOR_USER, "scan", step=4, total_steps=5,
                message=_lfs.format_ship_block_reason(remaining_files),
                data={"full_scan_blocked": True,
                      "attempts_used":     attempt,
                      "affected_files":    list(remaining_files.keys()),
                      "findings":          [f
                                            for hits in remaining_files.values()
                                            for f in hits][:25]},
                requires_user_action=True,
            )
            return

        # Cleared after 1+ retries → carry on to Ship.
        await self._emit(
            LoopState.SCANNING, "scan", step=4, total_steps=5,
            message=(f"Full Scan cleared after {attempt} self-heal "
                     f"attempt(s) — proceeding to Ship."),
            data={"full_scan": {
                "ran": True,
                "self_healed": True,
                "attempts": attempt,
                "summary":  result.get("summary"),
                "degraded": result.get("degraded"),
                "scanner_status": result.get("scanner_status"),
            }},
        )

    async def _heal_full_scan_findings(
        self,
        offending: dict[str, list[dict]],
        submitted_files: list[dict],
    ) -> bool:
        """Rewrite each offending file via the Parliament healer,
        mutating `submitted_files` in place so the next scan pass sees
        the healed content. Returns True iff at least one file was
        actually changed.

        Iter 212m-229 — Triage layer inserted BEFORE the healer.
        The founder's ask: "kya tumhare (main agent) jitna capable
        hai fix karna" — is our auto-fix as smart as a human?  It
        wasn't — every finding was assumed real and every file got
        a full LLM rewrite. Now:
          • FALSE_POSITIVE findings never reach the healer (they
            get logged to `scanner_feedback` for rule tuning).
          • ARCHITECTURALLY_SAFE findings get a per-line marker
            edit — no LLM roundtrip.
          • DUPLICATES across scanners are merged.
          • DEFERRED items go to backlog, not to a wasteful rewrite.
          • Only REAL_BUG findings hit Parliament.healer.heal.
        """
        from services.fix_triage import apply_triage_before_heal
        healed_any = False

        # Flatten offending {file: [hits...]} into a single findings
        # list for the triage engine.
        flat_findings: list[dict] = []
        file_contents: dict[str, str] = {}
        for path, hits in offending.items():
            file_contents[path] = next(
                (f.get("content", "") for f in submitted_files
                 if f.get("path") == path),
                "",
            )
            for h in hits:
                flat_findings.append({**h, "file": h.get("file") or path})

        # Callback to POST FPs into the scanner_feedback collection
        # so the rules can be improved offline.
        async def _log_fps(fps: list[dict]) -> None:
            if not fps or self.db is None:
                return
            try:
                await self.db.scanner_feedback.insert_many([
                    {
                        "loop_id":    self.loop_id,
                        "user_id":    self.user_id,
                        "finding":    fp,
                        "detected_at": time.time(),
                        "source":     "loop_engine._heal_full_scan",
                    } for fp in fps
                ])
            except Exception as e:                      # noqa: BLE001
                logger.warning("[fix-triage] scanner_feedback write failed: %r", e)

        def _log_fps_sync(fps: list[dict]) -> None:
            # Run the async log in the loop's executor.
            asyncio.create_task(_log_fps(fps))

        # Run triage — real_bugs is a strict subset of the input.
        real_bugs, report = apply_triage_before_heal(
            flat_findings, file_contents, feedback_callback=_log_fps_sync,
        )
        _tr_summary = report.summary()
        logger.info(
            "[loop-heal] triage → real=%d fp=%d arch_safe=%d dup=%d deferred=%d",
            _tr_summary["real_bugs"], _tr_summary["false_positives"],
            _tr_summary["architecturally_safe"], _tr_summary["duplicates"],
            _tr_summary["deferred"],
        )

        # Apply ARCH_SAFE markers directly — no LLM cost.
        for tf in report.architecturally_safe:
            f = tf.finding
            target = next((x for x in submitted_files
                           if x.get("path") == f.get("file")), None)
            if not target or not tf.suggested_marker:
                continue
            content = target.get("content") or ""
            lines_ = content.split("\n")
            idx = f.get("line", 1) - 1
            if 0 <= idx < len(lines_) and tf.suggested_marker not in lines_[idx]:
                lines_[idx] = f"{lines_[idx]}  {tf.suggested_marker}"
                target["content"] = "\n".join(lines_)
                healed_any = True
                logger.info("[loop-heal] arch-safe marker applied: %s:%d",
                            f.get("file"), f.get("line"))

        # Rebuild the per-file offending map from ONLY real bugs.
        real_by_file: dict[str, list[dict]] = {}
        for f in real_bugs:
            real_by_file.setdefault(f["file"], []).append(f)

        # Now heal only what's actually a real bug.
        for path, hits in real_by_file.items():
            target = next((f for f in submitted_files
                           if f.get("path") == path), None)
            if target is None:
                continue
            error_lines = [
                f"L{h.get('line')} [{h.get('severity', '').upper()}] "
                f"{h.get('rule_id')}: {h.get('message') or ''}"
                for h in hits[:10]
            ]
            heal_task = (
                f"Original user request:\n{self.user_message}\n\n"
                f"File path: {path}\n\n"
                f"The Full Scan flagged the following critical/high "
                f"security findings in the code you just wrote. Rewrite "
                f"the file so ALL of these are resolved WITHOUT "
                f"changing the intended functionality. Do not "
                f"introduce new vulnerabilities.\n\n"
                f"--- FULL SCAN FINDINGS ---\n"
                + "\n".join(error_lines) +
                "\n--- END FINDINGS ---"
            )
            # SIM (2026-12-01) — predicted-first record for this
            # file's heal; the caller finalizes it after the re-scan
            # with the MEASURED remaining count. Stashed on self so
            # the caller can read it back.
            from services import sim as _sim
            _rules = sorted({(h.get("rule_id") or "unknown") for h in hits})
            if not hasattr(self, "_sim_scan_heal_entries"):
                self._sim_scan_heal_entries = {}
            self._sim_scan_heal_entries[path] = _sim_begin(
                _sim.problem_group("loop-scan-heal", ",".join(_rules)),
                "self-heal %s in %s" % (", ".join(_rules), path),
                "\n".join(error_lines)[:500],
                "all %d findings resolved; re-scan clean" % len(hits),
                "scan-heal@%s#%s" % (path, _sim_sig("\n".join(error_lines))))
            try:
                from core.parliament import Parliament as _P
                _parl = _P(db=self.db)
                # Findings fix 2026-11-25 — Parliament has NO `heal`
                # method, so the old call raised AttributeError (swallowed
                # by the except below) and full-scan heal silently never
                # ran. Use the healer the verify phase uses
                # (`_parl.healer.heal`, SelfHeal.heal), with the same
                # {output, score, error} attempt shape and the
                # {"status": "retry", "output": ...} contract — NOT the
                # invented file_path/current_content/last_error kwargs
                # or the "content" key the old code read back.
                heal_result = await _parl.healer.heal(
                    task=heal_task,
                    all_attempts=[{
                        "output": target.get("content") or "",
                        "score":  0.0,
                        "error":  "\n".join(error_lines),
                    }],
                    round_num=0,
                    max_rounds=MAX_SELF_HEALS,
                )
                new_content = ""
                if (heal_result or {}).get("status") == "retry":
                    new_content = heal_result.get("output") or ""
                changed = bool(new_content and
                               new_content != target.get("content"))
                if changed:
                    with contextlib.suppress(Exception):
                        await record_backup(
                            self.db, self.loop_id, path,
                            target.get("content") or "",
                        )
                    target["content"] = new_content
                    healed_any = True
                # SIM — provisional right after the heal (the caller
                # finalizes with the re-scan's measured numbers);
                # no usable change = reverted now.
                _entry = self._sim_scan_heal_entries.get(path)
                if changed:
                    _sim_outcome(
                        _entry,
                        "healer rewrote %s (%d findings); awaiting "
                        "re-scan verification" % (path, len(hits)),
                        "provisional")
                else:
                    _sim_outcome(
                        _entry,
                        "healer produced no usable change for %s; "
                        "%d findings remain" % (path, len(hits)),
                        "reverted")
            except Exception as e:                      # noqa: BLE001
                logger.warning(
                    "[full-scan-heal] Parliament healer failed on %s: %r",
                    path, e,
                )
        return healed_any

    # ── Phase 5 — Ship (commits via existing GitHub writer) ──────────
    async def _do_ship(self) -> None:
        """Iter 212m-106 — Phase C wiring. Was a `phase_b_stub: True` no-op
        that emitted "Ship complete" without ever pushing to GitHub
        (user found this in prod via `git log` showing no commits).
        Now calls services.github_api_writer.commit_files() with the
        files the Execute/Verify phases produced and only marks the
        loop COMPLETED after the GitHub API returns a real commit_sha.

        Iter 212m-111 — Manual Ship gate (founder spec: "always before
        ship codes in repo our system must show button and ship to
        github hard save only mannual no auto ship"). The phase now
        PREPARES the commit (validates files, resolves credentials,
        builds the commit message) and then PAUSES the loop with a
        `paused_for_user` event carrying `data.kind="awaiting_ship"`.
        The frontend renders a big "Ship to GitHub" button; the actual
        `commit_files()` push happens only after the user POSTs to
        `/loop/{loop_id}/confirm-ship`, which calls `confirm_ship()`.
        """
        self.state = LoopState.SHIPPING
        self.phase = "ship"
        await self._emit(LoopState.SHIPPING, "ship",
                         step=5, total_steps=5,
                         message="Resolving GitHub credentials…")

        files_to_commit = self.context.get("submitted_files") or []
        if not files_to_commit:
            # Nothing to ship — Execute produced no diff. Mark the loop
            # PAUSED so the user knows there's nothing to commit instead
            # of a fake "Ship complete".
            self.state = LoopState.PAUSED_FOR_USER
            await _persist_session(self.db, self._doc())
            await self._emit(LoopState.PAUSED_FOR_USER, "ship",
                             step=5, total_steps=5,
                             message="Nothing to ship — Execute produced no file changes.",
                             data={"requires_user_action": True,
                                   "reason": "no_files"})
            return

        # Iter 212m-169 — Use BINContext directly.  No DB re-fetch,
        # no re-decrypt.  bin_ctx was validated at loop start.
        # 2026-08-23 — pre-init so the guard below can't NameError if
        # the bin_ctx branch's own refresh leaves `token` empty (e.g.
        # installation_id missing on the project row) — flagged by
        # testing_agent review.
        _auth_err = _auth_detail = None
        if self.bin_ctx is not None:
            owner  = self.bin_ctx.repo_owner
            repo   = self.bin_ctx.repo_name
            branch = self.bin_ctx.branch
            token  = self.bin_ctx.pat
            # 2026-08-23 — BUG FIX: `bin_ctx.pat` is minted ONCE at
            # loop start and cached for the loop's ENTIRE lifetime
            # (PLAN → EXECUTE → VERIFY → SCAN → SHIP, which can run
            # long with self-heal retries / user confirmation delays).
            # GitHub App installation tokens expire in ≤1h — reusing a
            # stale one here made the actual commit_files() write 401
            # mid-ship, which then surfaced to the user as a scary
            # "GitHub disconnected/revoked" failure even though the
            # installation was never actually revoked. Re-mint right
            # before the real write: cheap (get_installation_token's
            # own cache returns instantly if still valid) and always
            # correct.
            try:
                _proj_for_token = await self.db.cto_projects.find_one(
                    {"project_id": self.project_id, "user_id": self.user_id},
                    {"_id": 0, "auth_method": 1, "installation_id": 1},
                )
                if _proj_for_token:
                    from services.pat_vault import get_repo_token_or_error
                    _fresh_tok, _fresh_err, _ = await get_repo_token_or_error(
                        _proj_for_token)
                    if _fresh_tok:
                        token = _fresh_tok
                    # H3 hardening (2026-08-30) — pin {owner, repo, branch,
                    # installation_id} the FIRST time ship is staged for
                    # this loop, so confirm_ship() can assert nothing
                    # drifted underneath a paused-for-user ship before the
                    # real GitHub write. Set-once: never overwritten once
                    # a loop has a pin.
                    if "_pinned_installation_id" not in self.context:
                        self.context["_pinned_installation_id"] = (
                            _proj_for_token.get("installation_id"))
            except Exception as _tok_refresh_err:                    # noqa: BLE001
                logger.warning(
                    "[loop %s] ship token refresh failed, falling back to "
                    "cached bin_ctx token: %r", self.loop_id, _tok_refresh_err)
        else:
            # Legacy fallback (should never trigger post Iter 212m-169).
            logger.warning(
                "[loop %s] SHIP — bin_ctx is None, falling back to DB fetch",
                self.loop_id,
            )
            proj = await self.db.cto_projects.find_one(
                {"project_id": self.project_id, "user_id": self.user_id},
                {"_id": 0, "github_owner": 1, "github_repo": 1,
                 "github_branch": 1, "github_token": 1,
                 "auth_method": 1, "installation_id": 1, "user_id": 1},
            )
            if not proj:
                await self._fail_ship("Project not found for ship — re-link your repo in Settings.")
                return
            owner   = proj.get("github_owner") or ""
            repo    = proj.get("github_repo")  or ""
            branch  = proj.get("github_branch") or "main"
            if "_pinned_installation_id" not in self.context:
                self.context["_pinned_installation_id"] = proj.get("installation_id")
            # 2026-06 PAT-removal — App-only, no OAuth fallback.
            from services.pat_vault import get_repo_token_or_error
            token, _auth_err, _auth_detail = await get_repo_token_or_error(proj)
        if not (owner and repo and token):
            await self._fail_ship(
                f"GitHub App auth failed ({_auth_err or 'missing_repo'}): "
                f"{_auth_detail or 'Connect this repo via the GitHub App before shipping.'}"
            )
            return

        # Convert [{path, content}] → {path: content} for commit_files().
        # 2026-08-26 · Ship/Commit Robustness — coerce() through the
        # boundary instead of a bare `(f or {}).get(...)`: a truthy
        # non-dict element here previously raised the same class of
        # raw `'str' object has no attribute 'get'` crash the Phase 1
        # fix already killed at its first known call site. Coercion
        # failures are skipped (same as the pre-existing None-item
        # behavior below) rather than aborting the whole ship over one
        # malformed item.
        files_dict: dict[str, str] = {}
        for f in files_to_commit:
            try:
                f = coerce(f, dict, context="loop_ship.files_to_commit_item")
            except ContractError:
                continue
            p = f.get("path")
            c = f.get("content")
            if p and c is not None:
                files_dict[str(p)] = str(c)
        if not files_dict:
            await self._fail_ship("Submitted files were empty — nothing valid to commit.")
            return

        commit_message = _commit_message(self.user_message)

        # ═══════════════════════════════════════════════════════════
        # Iter 318 · Bug 1b — PRE-SHIP INTEGRITY GUARD
        # Sweep every file body for (1) elision markers and (2)
        # >70 % size shrink (unless the founder's original prompt
        # explicitly asked for a delete/wipe). A hit halts the ship
        # at `FAILED` with kind='integrity_guard_rejected' so the
        # founder sees WHY the ship was blocked — not the generic
        # "verify failed". Live incident loop_678eea28436c4e would
        # have committed placeholder text with no user-visible
        # rejection reason without this gate.
        # ═══════════════════════════════════════════════════════════
        try:
            from services.loop_integrity_guard import check_file_integrity
            _orig_bytes = self.context.get("original_bytes_by_path") or {}
            _violations: list[dict] = []
            for _p, _c in files_dict.items():
                _v = check_file_integrity(
                    path=_p,
                    submitted_content=_c or "",
                    repo_bytes=int(_orig_bytes.get(_p) or 0),
                    original_request=self.user_message or "",
                    action="edit",
                )
                if _v:
                    _violations.append(_v)
            if _violations:
                _first = _violations[0]
                logger.error(
                    "[loop %s] SHIP BLOCKED — integrity guard: %d "
                    "violation(s). First: %s",
                    self.loop_id, len(_violations), _first,
                )
                self.context["integrity_guard"] = {
                    "violations": _violations,
                    "blocked_at": _iso(),
                }
                self.context.pop("ship_pending", None)
                try:
                    from services import loop_audit_log as _lal
                    await _lal.log(
                        self.db, loop_id=self.loop_id, phase="ship",
                        kind=_lal.KIND_SHIP_GATE,
                        verdict=_lal.VERDICT_FAIL,
                        detail={
                            "blocker":    "integrity_guard_rejected",
                            "rule_fired": _first.get("rule_fired"),
                            "path":       _first.get("offending_path"),
                            "count":      len(_violations),
                        },
                    )
                except Exception:
                    pass
                self.state = LoopState.FAILED
                self.phase = "ship"
                self.context["errors_encountered"].append({
                    "phase": "ship",
                    "error": (
                        f"integrity_guard_rejected: "
                        f"{_first.get('rule_fired')} in "
                        f"{_first.get('offending_path')}"
                    ),
                    "ts":    _iso(),
                })
                await _log_error(
                    self.db, self.loop_id, "ship",
                    f"integrity_guard_rejected: {_first}",
                    context=self.context,
                )
                await _persist_session(self.db, self._doc())
                try:
                    from services.loop_safety import release_loop_lock
                    await release_loop_lock(
                        self.db, self.project_id or "_no_project",
                        self.user_id, self.loop_id,
                    )
                except Exception:
                    pass
                await self._emit(
                    LoopState.FAILED, "ship",
                    step=5, total_steps=5,
                    message=(
                        f"Ship blocked: {_first.get('rule_fired')} in "
                        f"{_first.get('offending_path')} — refusing to "
                        f"commit potentially destructive content."
                    ),
                    data={
                        "kind":       "integrity_guard_rejected",
                        "violations": _violations,
                        "first":      _first,
                    },
                    requires_user_action=True,
                )
                return
        except Exception as _ig_err:                          # noqa: BLE001
            # A guard-implementation crash MUST NOT silently allow
            # a ship — fail closed with a distinct error.
            logger.exception(
                "[loop %s] SHIP integrity guard crashed: %r",
                self.loop_id, _ig_err,
            )
            await self._fail_ship(
                f"integrity_guard_error: {type(_ig_err).__name__}"
            )
            return

        # ═══════════════════════════════════════════════════════════
        # Iter 272 — HELD-OUT VERIFICATION GATE
        # Runs AFTER Vanguard has already passed but BEFORE the manual
        # ship confirmation / L3 auto-ship. Two independent gates:
        #   (a) Feature 1.2 — diff classifier: any test/fixture file
        #       touched → force human review, EVEN for L3.
        #   (b) Feature 1.3 — independent verifier: fresh-context LLM
        #       judges the diff against the FROZEN task spec.
        # A "no" from either gate blocks the ship. Both write to
        # loop_run_log so nothing can be silently swallowed.
        # ═══════════════════════════════════════════════════════════
        gate_files = [{"path": p, "content": c}
                       for p, c in files_dict.items()]
        try:
            from services import loop_diff_classifier as _ldc
            classified = _ldc.classify(gate_files)
        except Exception as e:                                # noqa: BLE001
            logger.warning("[loop %s] diff classify failed: %r",
                           self.loop_id, e)
            classified = {"source": [], "tests": [],
                           "test_touched": False, "test_lines": []}
        try:
            from services import loop_audit_log as _lal
            await _lal.log(
                self.db, loop_id=self.loop_id, phase="ship",
                kind=_lal.KIND_TEST_TOUCH,
                verdict=(_lal.VERDICT_FAIL if classified["test_touched"]
                          else _lal.VERDICT_PASS),
                detail={
                    "tests_touched": classified["tests"],
                    "test_lines":    classified["test_lines"],
                    "source_files":  classified["source"][:20],
                },
            )
        except Exception:
            pass

        # Independent verifier (Feature 1.3). Fail-CLOSED on
        # verdict="no"; skips (no_llm / no_spec) do NOT block but
        # are logged as WARN.
        try:
            from services import loop_independent_verifier as _liv
            verifier_result = await _liv.verify(
                self.db, loop_id=self.loop_id, files=gate_files,
                originals=self._orig_content_cache,
            )
        except Exception as e:                                # noqa: BLE001
            logger.warning("[loop %s] independent verifier crash: %r",
                           self.loop_id, e)
            verifier_result = {"verdict": "skipped_no_llm",
                                "reason": f"crash:{type(e).__name__}",
                                "verifier_model": ""}

        try:
            from services import loop_audit_log as _lal
            verdict = verifier_result.get("verdict", "no")
            await _lal.log(
                self.db, loop_id=self.loop_id, phase="ship",
                kind=_lal.KIND_INDEPENDENT,
                verdict=(_lal.VERDICT_PASS if verdict == "yes"
                          else (_lal.VERDICT_FAIL if verdict == "no"
                                else _lal.VERDICT_WARN)),
                detail={
                    "verifier_model": verifier_result.get("verifier_model"),
                    "reason":         verifier_result.get("reason"),
                    "latency_s":      verifier_result.get("latency_s"),
                },
            )
        except Exception:
            pass

        # Decide the gate outcome.
        partial_view = verifier_result.get("verdict") == "skipped_partial_view"
        requires_human_review = classified["test_touched"] or partial_view
        verifier_rejected     = verifier_result.get("verdict") == "no"

        if verifier_rejected:
            # Hard-fail path: verifier said no. Do NOT ship.
            self.state = LoopState.PAUSED_FOR_USER
            self.context["independent_verifier"] = {
                "verdict": "no",
                "reason":  verifier_result.get("reason", ""),
                "model":   verifier_result.get("verifier_model", ""),
            }
            try:
                from services import loop_audit_log as _lal
                await _lal.log(
                    self.db, loop_id=self.loop_id, phase="ship",
                    kind=_lal.KIND_SHIP_GATE, verdict=_lal.VERDICT_FAIL,
                    detail={"blocker": "independent_verifier_rejected",
                             "reason":   verifier_result.get("reason", "")},
                )
            except Exception:
                pass
            await _persist_session(self.db, self._doc())
            await self._emit(
                LoopState.PAUSED_FOR_USER, "ship",
                step=5, total_steps=5,
                message=("Independent verifier rejected the diff: "
                         f"{verifier_result.get('reason','')}. "
                         "Ship blocked — review the diff or re-run."),
                data={
                    "kind":              "verifier_rejected",
                    "requires_review":   True,
                    "verifier_verdict":  "no",
                    "verifier_reason":   verifier_result.get("reason", ""),
                    "verifier_model":    verifier_result.get(
                                             "verifier_model", ""),
                },
                requires_user_action=True,
            )
            return

        if requires_human_review and self._approval_once_decision(
                "human_review", list(files_dict.keys()))["action"] == "auto_approve":
            # Test files were inside the scope the user already
            # approved once: do not ask again.
            requires_human_review = False
        if requires_human_review:
            # Force manual review even for L3 — the fixing agent
            # touched a test file, which is exactly what this gate
            # exists to prevent from silent-shipping.
            self.state = LoopState.PAUSED_FOR_USER
            self.context["requires_human_review"] = True
            if classified["test_touched"]:
                hold_reason = "test_files_modified"
                hold_message = ("Test/fixture files were modified — "
                                "human review required regardless of trust level. "
                                "Approve manually to ship.")
            else:
                hold_reason = "verifier_partial_view"
                hold_message = ("This change is too large to be checked in full. "
                                "Review it and approve manually to ship.")
            self.context["ship_pending"] = {
                "owner": owner, "repo": repo, "branch": branch,
                "token": token, "files": files_dict,
                "commit_message": commit_message,
            }
            try:
                from services import loop_audit_log as _lal
                await _lal.log(
                    self.db, loop_id=self.loop_id, phase="ship",
                    kind=_lal.KIND_HUMAN_REVIEW_HOLD,
                    verdict=_lal.VERDICT_FAIL,
                    detail={"reason":         hold_reason,
                             "tests_touched":  classified["tests"],
                             "trust_level":    self.context.get(
                                                   "trust_level")},
                )
            except Exception:
                pass
            await _persist_session(self.db, self._doc())
            await self._emit(
                LoopState.PAUSED_FOR_USER, "ship",
                step=5, total_steps=5,
                message=hold_message,
                data={
                    "kind":            "human_review_required",
                    "reason":          hold_reason,
                    "tests_touched":   classified["tests"],
                    "test_lines":      classified["test_lines"],
                    "owner":           owner,
                    "repo":            repo,
                    "branch":          branch,
                    "file_count":      len(files_dict),
                    "commit_message":  commit_message,
                    "requires_human_review": True,
                },
                requires_user_action=True,
            )
            return
        # ═══════════════════════════════════════════════════════════
        # END Iter 272 gate. Verifier said yes and no test files
        # were touched — normal ship path continues below.
        # ═══════════════════════════════════════════════════════════

        # Iter 212m-111 — PAUSE for manual ship confirmation. The actual
        # `commit_files()` call now lives in `confirm_ship()` which is
        # triggered by POST /loop/{loop_id}/confirm-ship.
        # Iter 212m-117 — L3 trust-level users SKIP the manual gate
        # (auto-ship). L1 never reaches here. L2 is the safe default.
        # ── Iter 328 · Deploy 2 — build the per-file line-diff + surface
        # the Iter 318 integrity-guard verdict so ShipPendingCard can
        # show WHAT is about to ship + WHETHER it passed the safety
        # gate. Fail-open: any diff-compute error just drops the pill
        # (blind-ship remains the pre-Iter-328 default UX, we don't
        # regress it).
        _files_diff: list[dict] = []
        try:
            from services.loop_ship_diff import compute_files_diff
            _files_diff = compute_files_diff(
                orig_contents=self._orig_content_cache,
                new_contents=files_dict,
                orig_bytes_by_path=self.context.get(
                    "original_bytes_by_path") or {},
            )
        except Exception as e:                              # noqa: BLE001
            logger.debug(
                "[loop %s] files_diff compute skipped: %r",
                self.loop_id, e,
            )
            _files_diff = []
        # Integrity verdict — we only reach here if Rule 1/2/3 passed
        # (the guard above sets state=FAILED on any violation and
        # returns), so verdict is "clean". If the guard was somehow
        # bypassed (feature flag OFF, etc.), fall back to "unknown".
        _guard_ran = bool(self.context.get("original_bytes_by_path"))
        _integrity_verdict = "clean" if _guard_ran else "unknown"

        # 2026 audit Risk #1 (safety regression) — the legacy
        # ShipConfirmModal showed a Vanguard preflight badge
        # (`vanguard.critical`) before the ship button; the Loop-mode
        # ShipPendingCard didn't carry any Vanguard signal at all, only
        # the (different) Iter-318 integrity guard. Phase 4 (`_do_scan`,
        # above) ALREADY runs the Vanguard diff-scan and blocks on
        # critical findings before we ever reach this ship pause — so
        # the verdict is sitting in `self.context["scan_results"]` for
        # free. Surface it here so no ship is approved without the user
        # seeing it. Fail-open to "unknown" (never invent "clean").
        _scan_summary = (self.context.get("scan_results") or {}).get(
            "summary") or {}
        _by_sev = _scan_summary.get("by_severity") or {}
        if _scan_summary:
            _vanguard_verdict = {
                "ran":      True,
                "critical": int(_by_sev.get("critical", 0) or 0),
                "high":     int(_by_sev.get("high", 0) or 0),
                "total":    int(sum(
                    v for v in _by_sev.values() if isinstance(v, int)
                )),
            }
        else:
            _vanguard_verdict = {"ran": False, "critical": 0, "high": 0,
                                  "total": 0}

        self.context["ship_pending"] = {
            "owner":             owner,
            "repo":              repo,
            "branch":            branch,
            "token":             token,
            "files":             files_dict,
            "commit_message":    commit_message,
            "files_diff":        _files_diff,
            "integrity_verdict": _integrity_verdict,
            "vanguard_verdict":  _vanguard_verdict,
        }
        _once = self._approval_once_decision(
            "ship", list(files_dict.keys()))
        if self.context.get("trust_level") == "L3" or \
                _once["action"] == "auto_approve":
            logger.info("[loop %s] auto-ship — %s", self.loop_id,
                        "L3" if self.context.get("trust_level") == "L3"
                        else "approved once for this task scope")
            self.state = LoopState.PAUSED_FOR_USER
            await _persist_session(self.db, self._doc())
            await self.confirm_ship(True)
            return
        self.state = LoopState.PAUSED_FOR_USER
        await _persist_session(self.db, self._doc())
        logger.info("[loop %s] SHIP PAUSED for manual confirmation — "
                    "%s/%s@%s with %d file(s) · integrity=%s · "
                    "vanguard=%s · diff_rows=%d",
                    self.loop_id, owner, repo, branch, len(files_dict),
                    _integrity_verdict, _vanguard_verdict, len(_files_diff))
        await self._emit(
            LoopState.PAUSED_FOR_USER, "ship",
            step=5, total_steps=5,
            message=f"Ready to ship {len(files_dict)} file(s) to "
                    f"{owner}/{repo}@{branch}. Click 'Ship to GitHub' to commit.",
            data={
                "kind":              "awaiting_ship",
                "reason":            "awaiting_ship_confirmation",
                "owner":             owner,
                "repo":              repo,
                "branch":            branch,
                "files":             list(files_dict.keys()),
                "file_count":        len(files_dict),
                "commit_message":    commit_message,
                "files_diff":        _files_diff,
                "integrity_verdict": _integrity_verdict,
                "vanguard_verdict":  _vanguard_verdict,
            },
            requires_user_action=True,
        )

    async def skip_at_ship(self) -> None:
        """Iter 332 — User clicked "Skip this step" while the loop was
        paused at a SHIP gate (human_review_required / verifier_rejected
        / awaiting_ship). Skipping a ship means: do NOT commit, close
        the loop gracefully. Previously this resumed the pipeline from
        EXECUTE which re-hit the same gate → infinite loop."""
        if self.state in _TERMINAL:
            return
        self._cancelled = True
        task = self._pipeline_task
        if task is not None and not task.done():
            task.cancel()
        self.state = LoopState.ABORTED
        self.context["terminal_reason"] = "SKIPPED_AT_SHIP"
        self.context.pop("ship_pending", None)
        await _persist_session(self.db, self._doc())
        try:
            from services.loop_safety import release_loop_lock
            await release_loop_lock(
                self.db, self.project_id or "_no_project",
                self.user_id, self.loop_id,
            )
        except Exception as e:                              # noqa: BLE001
            logger.debug("release_loop_lock on skip_at_ship failed: %r", e)
        await self._emit(
            LoopState.ABORTED, "ship",
            step=5, total_steps=5,
            message=("Ship skipped by user — loop closed without "
                     "committing (SKIPPED_AT_SHIP)."),
            data={"kind": "skipped_at_ship",
                  "terminal_reason": "SKIPPED_AT_SHIP"},
        )

    async def confirm_ship(self, approved: bool) -> None:
        """Iter 212m-111 — User clicked the manual "Ship to GitHub"
        button (approved=True) or "Cancel" (approved=False) on the
        awaiting_ship_confirmation pause card."""
        if self.state != LoopState.PAUSED_FOR_USER or self.phase != "ship":
            raise ValueError(
                f"cannot confirm ship in state {self.state.value}/{self.phase}"
            )
        pending = self.context.get("ship_pending") or {}
        if not pending:
            await self._fail_ship("Ship state lost — re-run the loop.")
            return
        if not approved:
            # User cancelled the ship — abort the loop cleanly.
            self.state = LoopState.ABORTED
            self.context.pop("ship_pending", None)
            await _persist_session(self.db, self._doc())
            # Iter 212m-115 — release lock on cancel.
            try:
                from services.loop_safety import release_loop_lock
                await release_loop_lock(
                    self.db, self.project_id or "_no_project",
                    self.user_id, self.loop_id,
                )
            except Exception:
                pass
            await self._emit(
                LoopState.ABORTED, "ship",
                step=5, total_steps=5,
                message="Ship cancelled by user — no commit pushed.",
            )
            return

        # Iter 212m-177 — P0-1 idempotency: atomically claim the ship in
        # Mongo before pushing. Split-brain can leave TWO workers each
        # holding a PAUSED_FOR_USER engine for the same loop; only the
        # winner of this find_one_and_update may push — every other
        # caller becomes a no-op that surfaces the existing commit.
        claim = await self.db.loop_sessions.find_one_and_update(
            {
                "loop_id": self.loop_id,
                "context.ship_claimed_at": {"$exists": False},
                "context.commit.sha":      {"$exists": False},
            },
            {"$set": {"context.ship_claimed_at": _now(), "state": "shipping"}},
        )
        if claim is None:
            doc = await self.db.loop_sessions.find_one(
                {"loop_id": self.loop_id}, {"_id": 0, "context.commit": 1, "state": 1})
            existing = ((doc or {}).get("context") or {}).get("commit") or {}
            logger.warning(
                "[loop %s] SHIP already claimed/committed — idempotent no-op "
                "(existing sha=%s)", self.loop_id, existing.get("sha"))
            if existing:
                self.context["commit"] = existing
                self.context.pop("ship_pending", None)
                await self._emit(
                    LoopState.COMPLETED, "ship", step=5, total_steps=5,
                    message=f"Already shipped — commit {str(existing.get('sha') or '')[:7]}",
                )
            return

        # Resume — push the commit for real.
        await self._emit(LoopState.SHIPPING, "ship", step=5, total_steps=5,
                         message="Preparing to ship…")
        # X1/W3 hardening (2026-08-30, overnight-loop-2 P0) — locked
        # decision: a mock-mode loop REFUSES to write to a real repo,
        # regardless of how far planning got. Never silently ships
        # mock/placeholder content to a real GitHub branch. Checked
        # here (before any token mint / branch create / commit) so a
        # mock-mode loop makes ZERO real GitHub calls.
        from services.ora_chat_v2.llm_client import is_mock as _mock_llm_on
        if _mock_llm_on():
            logger.warning(
                "[loop %s] SHIP REFUSED — MOCK_LLM is on; no real GitHub "
                "write will be made", self.loop_id)
            await self._fail_ship(
                "Mock mode is on (MOCK_LLM=true) \u2014 no real model is "
                "connected, so this loop refuses to write to your real "
                "repo. Ask an admin to turn mock mode off in Settings, "
                "then retry.")
            return
        owner   = pending["owner"]
        repo    = pending["repo"]
        branch  = pending["branch"]
        token   = pending["token"]
        files_dict      = pending["files"]
        commit_message  = pending["commit_message"]
        _ship_files_diff = pending.get("files_diff") or []
        # 2026-08-23 — same staleness fix as the initial ship path
        # above: `pending["token"]` was minted whenever ship was first
        # staged. If the user paused before confirming, re-mint fresh
        # right before the real commit rather than trusting a token
        # that may now be expired.
        try:
            _proj_for_token = await self.db.cto_projects.find_one(
                {"project_id": self.project_id, "user_id": self.user_id},
                {"_id": 0, "auth_method": 1, "installation_id": 1},
            )
            if _proj_for_token:
                from services.pat_vault import get_repo_token_or_error
                _fresh_tok, _fresh_err, _ = await get_repo_token_or_error(
                    _proj_for_token)
                if _fresh_tok:
                    token = _fresh_tok
        except Exception as _tok_refresh_err:                        # noqa: BLE001
            logger.warning(
                "[loop %s] ship-resume token refresh failed, falling back "
                "to pending token: %r", self.loop_id, _tok_refresh_err)

        # H3 hardening (2026-08-30, overnight-loop-2 P0) — pin-and-
        # assert-before-write. `owner`/`repo`/`branch` above came from
        # `pending` (staged when ship was first proposed, itself pinned
        # from the loop's own immutable `bin_ctx` at loop start).
        # Re-fetch the project's LIVE binding right now — the same
        # instant we're about to make a real GitHub write — and assert
        # it still matches what was pinned. A ship can be paused for
        # user confirmation for an arbitrary amount of time; if the
        # project's repo/branch/installation binding changed underneath
        # it in that window (reconnect, repo swap, installation churn),
        # this loop must ABORT with an explicit, visible error — never
        # silently re-target, never continue on stale context. This is
        # the confirmed root-cause defence for the reported cross-
        # project incident (see REPORT-x1-crossproject.md §W1/H3).
        try:
            _proj_for_pin = await self.db.cto_projects.find_one(
                {"project_id": self.project_id, "user_id": self.user_id},
                {"_id": 0, "github_owner": 1, "github_repo": 1,
                 "github_branch": 1, "installation_id": 1},
            )
        except Exception as _pin_err:                                 # noqa: BLE001
            logger.warning("[loop %s] repo-pin re-fetch failed: %r",
                            self.loop_id, _pin_err)
            _proj_for_pin = None
        if not _proj_for_pin:
            await self._fail_ship(
                "Your project's GitHub connection could not be verified "
                "right before shipping — re-link your repo in Settings "
                "and try again. No commit was made.")
            return
        _pinned_installation = self.context.get("_pinned_installation_id")
        _live_branch = _proj_for_pin.get("github_branch") or "main"
        _pin_mismatch = (
            _proj_for_pin.get("github_owner") != owner
            or _proj_for_pin.get("github_repo") != repo
            or _live_branch != branch
            or (_pinned_installation is not None
                and _proj_for_pin.get("installation_id") != _pinned_installation)
        )
        if _pin_mismatch:
            logger.warning(
                "[loop %s] SHIP REFUSED — repo pin mismatch. pinned=%s/%s@%s "
                "(installation=%s) live=%s/%s@%s (installation=%s)",
                self.loop_id, owner, repo, branch, _pinned_installation,
                _proj_for_pin.get("github_owner"), _proj_for_pin.get("github_repo"),
                _live_branch, _proj_for_pin.get("installation_id"))
            try:
                from services.trust_surface_events import log_trust_event
                await log_trust_event(
                    self.db, "loop_pin_mismatch", user_id=self.user_id,
                    loop_id=self.loop_id, project_id=self.project_id or "")
            except Exception:
                pass
            await self._fail_ship(
                "Your project's GitHub connection changed while this ship "
                "was waiting for your approval — refusing to write to a "
                "repo/branch that no longer matches what you approved. "
                "No commit was made. Re-run the loop to ship against the "
                "current connection.")
            return

        # ── Overnight T7 (Wave 2 · ship-via-PR) ─────────────────────
        # Preview-only feature flag (services.feature_flags, Mongo-
        # backed per-environment — Preview Mongo has it ON, prod Mongo
        # has no row = OFF by default, no env var, no code-level prod
        # flip possible). When ON: commit lands on a NEW
        # `auremcto/ship-{slug}` branch instead of the project's base
        # branch, then a draft PR opens head→base labeled `aura:ship`.
        # When OFF (default / prod): unchanged direct-to-branch path.
        from services.feature_flags import is_enabled as _ff_is_enabled
        ship_via_pr = await _ff_is_enabled("ship_via_pr", user_id=self.user_id)
        pr_ship_branch = None
        if ship_via_pr:
            from services.loop_safety import ship_branch_name, create_or_reuse_branch
            # 2026-09-18 fix (Bug 1 round 2 — 371 duplicate PRs).
            # This used to key on `self.loop_id`, which is a fresh
            # UUID every single loop run — so every "fix the critical
            # issues" re-run (even for the exact same project, same
            # findings) minted a brand-new branch + brand-new PR,
            # with `ship_branch_name`'s OWN internal timestamp
            # compounding the problem. Keying on `project_id` instead
            # means repeated ship-via-PR runs for the SAME project
            # land as new commits on the SAME open "staging" PR until
            # it's merged/closed — one ongoing PR per project, not
            # one per run.
            pr_ship_branch = ship_branch_name(self.project_id or self.loop_id)
            _br_ok, _br_err = await create_or_reuse_branch(
                owner=owner, repo=repo, base_branch=branch,
                new_branch=pr_ship_branch, token=token,
            )
            if not _br_ok:
                await _log_error(self.db, self.loop_id, "ship",
                                  f"ship-via-PR branch create failed: {_br_err}")
                await self._fail_ship(f"Couldn't create the ship branch: {_br_err}")
                return
            logger.info("[loop %s] ship-via-PR: branch %s created off %s",
                        self.loop_id, pr_ship_branch, branch)

        logger.info("[loop %s] SHIP CONFIRMED — pushing %s/%s@%s with %d file(s)",
                    self.loop_id, owner, repo, branch, len(files_dict))
        await self._emit(LoopState.SHIPPING, "ship",
                         step=5, total_steps=5,
                         message=f"Committing {len(files_dict)} file(s) to {owner}/{repo}@{branch}…")
        # Iter 309 · Narration — pending commit-start.
        # correlation_id = "ship:commit_1" pairs with commit-complete
        # (or ship-fail) narration below.
        await self._narrate(
            step="ship", tone="pending",
            text=f"Committing {len(files_dict)} file(s) to {owner}/{repo}",
            correlation_id="ship:commit_1",
        )
        try:
            from services.github_api_writer import commit_files
            from services.git_identity import (
                resolve_git_identity, build_commit_message,
            )
            # Pillar 1 (2026-06) — pre-ship application snapshot.
            # Captures byte-exact pre-ship contents of every file this
            # commit touches (+ loop/project DB state) to R2, enabling
            # snapshot-based rollback.
            # Part XIII · 3(b) (2026-11-26) — FAIL-CLOSED. The old
            # comment here read "Fail-open: snapshot infra must never
            # block a ship" — that is REVERSED by the ORA audit fix:
            # a ship with no valid rollback snapshot now aborts
            # BEFORE commit_files, so a landed commit can never lack
            # the snapshot its rollback depends on. The failure is
            # still loudly recorded (log + founder alert) AND now
            # aborts the push with a clear error.
            try:
                from services.rollback_snapshot import create_snapshot
                _snap = await create_snapshot(
                    self.db, owner=owner, repo=repo, branch=branch,
                    token=token, file_paths=list(files_dict.keys()),
                    user_id=self.user_id,
                    project_id=getattr(self, "project_id", "") or "",
                    loop_id=self.loop_id, trigger="pre_ship",
                )
                _snap_id = (_snap or {}).get("snapshot_id")
                if not _snap_id:
                    raise ValueError(
                        "create_snapshot returned no snapshot_id")
                self.context["pre_ship_snapshot_ok"] = True
                await self.db.loop_sessions.update_one(
                    {"loop_id": self.loop_id},
                    {"$set": {"pre_ship_snapshot_id": _snap_id}},
                )
                logger.info("[loop %s] pre-ship snapshot %s captured",
                            self.loop_id, _snap_id)
            except Exception as _snap_err:  # noqa: BLE001
                logger.warning("[loop %s] pre-ship snapshot FAILED: %r",
                               self.loop_id, _snap_err)
                self.context["pre_ship_snapshot_ok"] = False
                self.context["pre_ship_snapshot_error"] = repr(_snap_err)[:500]
                try:
                    from services.founder_alerts import send_founder_alert
                    await send_founder_alert(
                        self.db,
                        source_key=f"snapshot_fail:{self.loop_id}",
                        title="Pre-ship snapshot FAILED",
                        detail=f"Loop {self.loop_id}: {_snap_err!r}"[:500],
                        level="warning", guard="P1",
                    )
                except Exception:
                    pass
                # Part XIII · 3(b) — fail-closed: do NOT proceed to
                # commit_files. Abort the push path with a clear
                # error; no commit is created, nothing is pushed.
                await self._fail_ship(
                    "Pre-ship rollback snapshot failed — ship aborted "
                    "before any commit so the change stays unpushed "
                    f"(no rollback snapshot exists): {str(_snap_err)[:200]}"
                )
                return
            # Iter 212m-218 — real developer identity + Conventional
            # Commits + Co-authored-by trailer. The commit_message
            # arriving here may be either the raw user task or an
            # already-formatted `feat: …` string; `build_commit_message`
            # normalises both and adds the `[via ORA by Aurem]` marker + the
            # co-author trailer.
            author_name, author_email = await resolve_git_identity(
                self.db, self.user_id,
            )
            final_commit_msg = build_commit_message(
                user_message=commit_message,
                summary=commit_message,
            )
            res = await commit_files(
                owner=owner, repo=repo, branch=(pr_ship_branch or branch), token=token,
                files=files_dict, commit_message=final_commit_msg,
                author_name=author_name, author_email=author_email,
                progress=None,
            )
            # Keep the persisted message consistent with what actually
            # landed on GitHub — so the UI doesn't show one string and
            # the git log another.
            commit_message = final_commit_msg
            logger.info("[loop %s] SHIP RESULT — %r", self.loop_id, res)
            # B1 hardening (2026-08-30) — a landed commit is hard proof
            # the connection is fine; drop any stale "disconnected"
            # cache row so the banner/sidebar dot reflect that on the
            # very next poll instead of replaying a pre-ship reading.
            try:
                from services.repo_status_cache import invalidate as _invalidate_repo_status
                _invalidate_repo_status(self.project_id or "")
            except Exception as _inv_err:                              # noqa: BLE001
                logger.debug("[loop %s] repo_status invalidate skipped: %r",
                             self.loop_id, _inv_err)
        except Exception as e:  # network / 401 / 422 / etc.
            logger.exception("[loop %s] SHIP commit_files failed", self.loop_id)
            await _log_error(self.db, self.loop_id, "ship", repr(e))
            await self._fail_ship(f"GitHub push failed: {e}", exc=e)
            return

        full_sha = res.get("full_sha") or res.get("sha") or ""
        short_sha = res.get("sha") or full_sha[:7]
        html_url  = res.get("html_url") or (
            f"https://github.com/{owner}/{repo}/commit/{full_sha}" if full_sha else None
        )

        # ── Overnight T7 — open the ship PR (ship_via_pr flag only).
        # Best-effort: a PR-open/label failure must never lose an
        # already-landed commit — falls back to reporting the raw
        # commit the same way the non-PR path always has.
        # Part XIII · 3(c) — the fallback stays, but the failure is
        # no longer silent: `pr_err` is recorded on the run (context
        # commit + terminal COMPLETED frame + narration) so the user
        # can see the PR never opened instead of reading a plain
        # "Shipped {sha}" identical to the direct-commit path.
        pr_url = None
        pr_number = None
        pr_err = None
        if ship_via_pr and pr_ship_branch:
            try:
                from services.loop_safety import open_or_reuse_pr, add_pr_label
                result = await open_or_reuse_pr(
                    owner=owner, repo=repo,
                    head_branch=pr_ship_branch, base_branch=branch,
                    title=f"ship: {commit_message.splitlines()[0][:200]}",
                    body=(f"Opened by ORA (Loop {self.loop_id}).\n\n"
                          f"Commit: {full_sha}\n\nAUREM CTO ship-via-PR "
                          f"(Overnight T7, Preview only)."),
                    token=token,
                    update_comment=(
                        f"**New commit from Loop {self.loop_id}:** "
                        f"`{short_sha}` — {commit_message.splitlines()[0][:200]}\n\n"
                        f"_Reusing this PR instead of opening a "
                        f"duplicate — same project, still open._"
                    ),
                )
                pr_url = result.get("pr_url")
                pr_err = result.get("error")
                if pr_err:
                    logger.warning("[loop %s] ship-via-PR open_or_reuse_pr failed: %s",
                                   self.loop_id, pr_err)
                    try:
                        await _log_error(self.db, self.loop_id, "ship",
                                         f"ship-via-PR failed: {pr_err}")
                    except Exception:
                        pass
                elif pr_url:
                    pr_number = result.get("pr_number")
                    if not result.get("reused") and pr_number:
                        await add_pr_label(owner=owner, repo=repo,
                                            pr_number=pr_number, label="aura:ship",
                                            token=token)
                    try:
                        await self.db.ship_pr_events.insert_one({
                            "event": "ship_pr_opened" if not result.get("reused") else "ship_pr_reused",
                            "user_id": self.user_id,
                            "loop_id": self.loop_id, "pr_url": pr_url,
                            "pr_number": pr_number, "ts": _now(),
                        })
                    except Exception:
                        pass
            except Exception as _pr_e:                        # noqa: BLE001
                pr_err = repr(_pr_e)
                logger.warning("[loop %s] ship-via-PR open/label failed: %r",
                               self.loop_id, _pr_e)
                try:
                    await _log_error(self.db, self.loop_id, "ship",
                                     f"ship-via-PR failed: {pr_err}")
                except Exception:
                    pass

        # ── Iter 272 Feature 2.1 — record the shipped commit so
        # future runs can detect repeat_touch on the same file paths.
        # Overnight T1 (METER) — deterministic diff metrics, zero LLM,
        # zero extra GitHub call: computed from `_ship_files_diff`,
        # which was already built pre-ship by loop_ship_diff.compute_files_diff()
        # for ShipPendingCard's own preview UI.
        try:
            from services.ship_meter import compute_meter_fields
            _ship_meter = compute_meter_fields(_ship_files_diff)
        except Exception:                                     # noqa: BLE001
            _ship_meter = None
        try:
            from services import loop_outcomes as _lo
            await _lo.record_shipped_commit(
                self.db,
                loop_id=self.loop_id,
                task_id=getattr(self, "task_id", None),
                user_id=self.user_id,
                project_id=self.project_id,
                commit_sha=full_sha or short_sha,
                file_paths=list(files_dict.keys()),
                owner=owner, repo=repo, branch=branch,
                meter=_ship_meter,
                pr_url=pr_url, pr_number=pr_number, ship_branch=pr_ship_branch,
            )
        except Exception as e:                                # noqa: BLE001
            logger.warning("[loop %s] outcome record failed: %r",
                           self.loop_id, e)
            try:
                from services import loop_audit_log as _lal
                await _lal.log(
                    self.db, loop_id=self.loop_id, phase="ship",
                    kind="outcome_record",
                    verdict=_lal.VERDICT_WARN,
                    detail={"error": repr(e)},
                )
            except Exception:
                pass

        self.context["commit"] = {
            "message":   commit_message,
            "sha":       short_sha,
            "full_sha":  full_sha,
            "html_url":  html_url,
            "files":     list(files_dict.keys()),
            "pr_url":    pr_url,
            # Rollback-gap fix (2026-08-28) — rollback previously had no
            # way to know this ship went via an unmerged PR on a
            # throwaway branch (it always tried to revert `full_sha` on
            # the base `branch`, where that commit was never applied).
            # Persist what's needed to close+retract instead when the
            # PR never merged. `None` for both on the always-on direct-
            # commit path — zero shape change there.
            "pr_number":  pr_number,
            "pr_branch":  pr_ship_branch if pr_url else None,
            # Part XIII · 3(c) — the ship-via-PR failure (if any) is
            # recorded on the run so history/narration can tell "PR
            # failed" apart from "PR was never requested". None on
            # the direct-commit path and on PR success — zero shape
            # change there.
            "pr_error":   pr_err,
            # R1a gap#4 (2026-08-30) — the branch head immediately after
            # THIS ship landed (== full_sha, since this push just became
            # that branch's tip). Rollback re-fetches the LIVE head at
            # rollback time and compares against this recorded value to
            # detect drift (someone else pushed to the branch mid-cycle)
            # before blindly reverting/deleting.
            "expected_branch_head_sha": full_sha,
        }
        # 2026-08-24 · Pillar 4 — independent, non-blocking read-back
        # verification (services/ship_verification_audit.py). Never
        # gates completion — commit_files()'s own 2xx + real sha is
        # already the primary proof; this is a safety-net audit that
        # alerts the founder if a rare write/read mismatch ever
        # occurs, without adding latency or risk to the ship path.
        try:
            import asyncio as _aio_ship_verify
            from services.ship_verification_audit import verify_shipped_commit
            _aio_ship_verify.create_task(
                verify_shipped_commit(
                    self.db, loop_id=self.loop_id, owner=owner, repo=repo,
                    branch=branch, commit_sha=full_sha or short_sha,
                    expected_file_paths=list(files_dict.keys()), token=token,
                ),
                name=f"ship-verify:{self.loop_id}",
            )
        except Exception as e:                                # noqa: BLE001
            logger.debug("[loop %s] ship-verify task not started: %r",
                        self.loop_id, e)
        # Clear the pending payload (contains the GitHub token).
        self.context.pop("ship_pending", None)
        self.state = LoopState.COMPLETED
        # Iter 367 · P0-1 fix — this used to call `_emit("state", {...})`
        # which was a leftover from an older API and blew up with
        # `AttributeError: 'str' object has no attribute 'value'` inside
        # `_new_event()` because `_emit`'s first arg must be a
        # `LoopState` enum, not a string. The intent — flush a
        # COMPLETED frame to SSE listeners BEFORE the (potentially
        # long) post-ship browser self-test starts — is preserved by
        # calling `_emit` with proper args. The final terminal frame
        # with full ship metadata is still emitted at the bottom of
        # this method (line ~3229) after narration.
        await self._emit(self.state, "ship")
        await _persist_session(self.db, self._doc())

        # ── Iter 367 · Item E · Browser Self-Testing ────────────────
        # Post-ship Playwright smoke against the live preview URL.
        # Frontend paths → route classifier → chromium visits pages
        # for red-flag rendered text (NaN, undefined, Invalid Date,
        # stack traces, empty <main>). Cached at RESMOKE_COOLDOWN_S so
        # rapid-fire loops on the same page don't pile up launches.
        # FAIL-OPEN — a smoke miss must never rewrite the ship result.
        try:
            _fe_paths = [p for p in files_dict.keys()
                         if p.startswith("frontend/") or "/src/" in p]
            _base = os.environ.get("BROWSER_SELFTEST_BASE_URL", "")
            if _fe_paths and _base:
                from services import browser_self_test as _bst
                _bst_report = await _bst.smoke_paths_for_loop(
                    self.db, loop_id=self.loop_id,
                    user_id=self.user_id, project_id=self.project_id,
                    file_paths=_fe_paths, base_url=_base,
                )
                if _bst_report.get("failed_count"):
                    await self._narrate(
                        step="ship", tone="warn",
                        text=(f"browser self-test flagged "
                              f"{_bst_report['failed_count']} URL(s) — "
                              f"see /admin/qa/browser-selftest"),
                        correlation_id=f"ship:selftest:{full_sha[:7]}",
                    )
        except Exception as _bst_err:                          # noqa: BLE001
            logger.warning(
                "[loop %s] browser_self_test skipped: %r",
                self.loop_id, _bst_err)
        # ── Iter 328 · #3-b · Brain V2 writeback ─────────────────────
        # Fire-and-forget writes to project_brains after every real
        # commit. Callsites 1 + 3 from ora_learning_callsite_proposal:
        #   • update_brain_after_commit — event_log push + recurring
        #     bugs increment
        #   • update_brain_after_task   — full Brain V2 refresh
        # Both wrapped in per-callsite WARNING log so a silent failure
        # (import err / wrong signature / missing db field) is visible
        # in backend.err.log, not swallowed. NEVER blocks the ship
        # path or user-facing state.
        try:
            from services.project_brain import (
                update_brain_after_commit, update_brain_after_task,
            )
            asyncio.create_task(update_brain_after_commit(
                db=self.db,
                project_id=self.project_id or "",
                task_description=(self.context.get("original_prompt") or "")[:200],
                files_changed=list(files_dict.keys()),
                was_correction_applied=bool(self.context.get("integrity_guard")),
                issues_found=[],
                sha=full_sha,
            ))
            asyncio.create_task(update_brain_after_task(
                db=self.db,
                project_id=self.project_id or "",
                user_id=self.user_id,
                changed_files=list(files_dict.keys()),
                task_id=self.loop_id,
                github_token=token, github_owner=owner,
                github_repo=repo, branch=branch,
            ))
        except Exception as e:                              # noqa: BLE001
            logger.warning(
                "brain-write callsite failed: %r "
                "(loop=%s project=%s)",
                e, self.loop_id, self.project_id,
            )
        # Iter 212m-115 — release the concurrent-loop lock on success.
        try:
            from services.loop_safety import release_loop_lock
            await release_loop_lock(
                self.db, self.project_id or "_no_project",
                self.user_id, self.loop_id,
            )
        except Exception as e:                              # noqa: BLE001
            logger.debug("release_loop_lock on COMPLETED failed: %r", e)
        # ── Iter 323 · Bug A backend — narrate BEFORE terminal emit ──
        # Live incident (commit 7bb304d): the ship-success narration
        # was emitted AFTER the state=COMPLETED terminal frame. SSE
        # streams typically close on the terminal frame, so the
        # trailing narration was lost — stepTones.ship stayed
        # "pending" and the LoopStepBar SHIP node stayed orange
        # forever. Reorder: narrate green FIRST, then emit terminal.
        # P2-C (2026-08-28) — canonical-status accuracy fix. When
        # ship_via_pr landed the commit on a throwaway branch + opened
        # a PR (not yet merged), the narration/terminal frame used to
        # unconditionally say "Shipped {sha}" and link to the commit on
        # that unmerged branch — which reads as "live" when it is not.
        # This was a real, confirmed gap (the app has no auto-merge
        # anywhere; the PR stays open until a human merges it on
        # GitHub). Only fires when pr_url is actually set — zero change
        # to the always-on direct-commit path everyone currently uses.
        if pr_url:
            ship_text = f"PR opened for {short_sha} — merge it on GitHub to make it live"
        elif pr_err:
            # Part XIII · 3(c) — ship-via-PR was requested but the PR
            # never opened; say so in the narration instead of the
            # plain "Shipped {sha}" the direct-commit path uses.
            ship_text = (f"Shipped {short_sha} — PR could not be opened: "
                         f"{str(pr_err)[:120]}")
        else:
            ship_text = f"Shipped {short_sha}"
        await self._narrate(
            step="ship", tone="success",
            text=ship_text,
            correlation_id="ship:commit_1",
            extra={"commit_sha": short_sha, "html_url": html_url,
                   "pr_url": pr_url, "pr_number": pr_number,
                   "pr_error": pr_err},
        )
        await self._emit(LoopState.COMPLETED, "ship",
                         step=5, total_steps=5,
                         message=(f"PR opened for {short_sha} → {owner}/{repo}@{branch}"
                                  if pr_url else
                                  f"Shipped {short_sha} → {owner}/{repo}@{branch}"),
                         data={
                             "commit_message": commit_message,
                             "commit_sha":     short_sha,
                             "full_sha":       full_sha,
                             "html_url":       html_url,
                             "pr_url":         pr_url,
                             "pr_number":      pr_number,
                             # Part XIII · 3(c) — PR failure surfaced
                             # on the terminal frame (None when the PR
                             # opened or was never requested).
                             "pr_error":       pr_err,
                             "repo":           f"{owner}/{repo}",
                             "branch":         branch,
                             "files_changed":  list(files_dict.keys()),
                             "scan_results":   self.context.get("scan_results"),
                         })

    async def _fail_ship(self, reason: str, exc: Exception = None) -> None:
        """Helper: persist + emit a clean ship-phase failure event.

        2026-08-27 — "Show the Outcome, Never the Engine" P0b. When
        `exc` is the real exception that caused the failure (as
        opposed to a static, already-human-written `reason` string),
        route it through `core/errors.py`'s classify+translate layer
        instead of showing the raw exception text to the user. This
        also fixes the wrong-blame class at its root: a missing-
        argument TypeError now classifies as INTERNAL_CALL_ERROR
        (AUREM's bug), never SCHEMA_MISMATCH (implies bad user data).
        Callers that already pass a clean static `reason` (the other
        5 call sites) are unaffected — `exc` defaults to None.
        """
        ref_id = None
        error_code = None
        if exc is not None:
            from core.errors import build_error_envelope, ErrorCode
            envelope = build_error_envelope(exc)
            reason = envelope["what_happened"]
            ref_id = envelope["ref_id"]
            error_code = envelope["error_code"]
            logger.error("[loop %s] ship failed (ref=%s, code=%s): %r",
                         self.loop_id, ref_id, error_code, exc)
            # 2026-08-27 — P2 audit-spine: log a not-user's-fault event
            # into the existing loop_run_log sink (loop_audit_log.py)
            # whenever the classifier says this was AUREM's own bug,
            # not bad user input. Best-effort, never blocks the fail path.
            if error_code == ErrorCode.INTERNAL_CALL_ERROR.value:
                try:
                    from services import loop_audit_log as _lal
                    await _lal.log(
                        self.db, loop_id=self.loop_id, phase="ship",
                        kind=_lal.KIND_INTERNAL_FAULT,
                        verdict=_lal.VERDICT_FAIL,
                        detail={"ref_id": ref_id, "error_code": error_code},
                    )
                except Exception as _lal_err:                # noqa: BLE001
                    logger.debug("internal-fault audit log skipped: %r", _lal_err)
        self.state = LoopState.FAILED
        self.context["commit"] = {"error": reason, "ref_id": ref_id}
        await _persist_session(self.db, self._doc())
        await self._emit(LoopState.FAILED, "ship",
                         step=5, total_steps=5,
                         message=reason,
                         data={"requires_user_action": True,
                               "error": reason,
                               "ref_id": ref_id,
                               "error_code": error_code})
        # Iter 309 · Narration — DANGER resolves the ship pending line
        # red. Last narration for ship step → ECG flatlines red.
        await self._narrate(
            step="ship", tone="danger",
            text=f"Ship failed: {reason[:60]}",
            correlation_id="ship:commit_1",
        )

    # ── Cancellation ─────────────────────────────────────────────────
    async def cancel(self) -> None:
        """User clicked Cancel.  Iter 212m-131 — bug #8 fix:
        previously this only set `self._cancelled = True` and emitted
        an ABORTED event, but the in-flight pipeline task continued
        running (including any blocking LLM HTTP calls) because the
        old `_should_stop()` check only fired between PHASES.  Now
        we actually cancel the asyncio task, which propagates
        `CancelledError` into the await chain and stops the LLM call
        within ~1s."""
        if self.state in _TERMINAL:
            return
        self._cancelled = True
        # Cancel the background pipeline task so the LLM call /
        # subprocess inside the current phase aborts immediately
        # instead of waiting for the next inter-phase check.
        task = self._pipeline_task
        if task is not None and not task.done():
            task.cancel()
            # Don't await it here — that would block the HTTP handler
            # that called us.  The done-callback we set in confirm()
            # will clean up self._pipeline_task.
        self.state = LoopState.ABORTED
        await _persist_session(self.db, self._doc())
        # Iter 212m-131 — release the concurrent-loop lock so the
        # user can immediately try again without waiting for the
        # 5-min cooldown.
        try:
            from services.loop_safety import release_loop_lock
            await release_loop_lock(
                self.db, self.project_id or "_no_project",
                self.user_id, self.loop_id,
            )
        except Exception as e:                              # noqa: BLE001
            logger.debug("release_loop_lock on cancel failed: %r", e)
        await self._emit(LoopState.ABORTED, self.phase or "?",
                         message="Loop cancelled by user.")

    # ── Submit files for verification (Phase C) ──────────────────────
    async def submit_files(self, files: list[dict]) -> None:
        """Register a list of `{path, content}` objects that the loop's
        VERIFY phase should lint + self-heal.  Idempotent — repeated
        calls replace the prior list (use this when the caller has new
        revisions).

        Iter 212m-131 — bug #9 fix: refuse mid-Execute writes.
        Previously a caller could overwrite `submitted_files` while
        the Execute phase was actively populating it from the LLM,
        causing the verify phase to see a mixed state.  Now we
        reject writes once the engine has moved past AWAITING_
        CONFIRMATION — at that point the engine itself owns the
        submitted_files list.
        """
        if self.state not in (LoopState.IDLE,
                              LoopState.AWAITING_CONFIRMATION):
            raise ValueError(
                f"submit_files refused — engine is {self.state.value}; "
                "the loop is already running and owns the file list."
            )
        clean = []
        for f in (files or []):
            if isinstance(f, dict) and f.get("path") and f.get("content") is not None:
                clean.append({"path": str(f["path"])[:240],
                              "content": str(f["content"])[:200_000]})
        self.context["submitted_files"] = clean
        await _persist_session(self.db, self._doc())

    # ── Helpers ──────────────────────────────────────────────────────
    async def _persist_chat_turns(self, state, ev: dict) -> None:
        """Iter 339d — write the loop's user prompt + a compact result
        summary as a turn pair into db.chat_sessions (mirrors chat.py's
        _persist_turn shape, $slice -200). Fire-once, fire-and-forget:
        a Mongo failure must never break the SSE loop."""
        if self._chat_turns_saved or not self.session_id:
            return
        self._chat_turns_saved = True
        now = time.time()
        # 2026-09-11 — real founder bug repro: a loop paused for human
        # approval (plan/ship gate) can sit for HOURS/DAYS before the
        # user resumes it. This function only fires at TERMINAL state,
        # so `now` here is the RESUME/completion moment, not when the
        # user actually typed the prompt. Stamping the USER turn with
        # `now` made an hours/days-old message look brand new: pushed
        # to the END of chat_sessions.turns (out of true chronological
        # order relative to anything sent in between) AND date-bucketed
        # under "today" instead of the day it was really sent — exactly
        # the founder's "old commit message appears at the bottom,
        # mislabeled" repro. Fix: the USER turn uses the loop's real
        # start time (`self._started_at`, set at LoopEngine construction
        # in routers/loop.py — i.e. the instant the user's request was
        # received). The ASSISTANT reply legitimately only exists now,
        # so its `ts` stays `now`.
        user_turn_ts = self._started_at
        commit = (self.context or {}).get("commit") or {}
        sha7 = (commit.get("sha") or commit.get("full_sha") or "")[:7]
        pr_url = commit.get("pr_url")
        msg = (ev.get("message") or "").strip()
        evidence_ref: Optional[dict] = None
        if state == LoopState.COMPLETED and sha7:
            # 2026-09-20 — pointer + preview (services/evidence_
            # pointer.py, shared with Bug 6's scan message). Two real
            # gaps fixed together here:
            #  1) this used to say "shipped" unconditionally whenever
            #     sha7 was set — even when the commit only landed on
            #     a throwaway PR branch (pr_url set, not merged),
            #     which is NOT live. Narration already made this
            #     distinction (~line 4063); this durable chat message
            #     didn't. It does now.
            #  2) the persisted message carried totals only, with no
            #     way back to the loop's own full record — same
            #     failure class as Bug 6's scan message. Now carries
            #     an evidence_ref resolvable via GET /api/aurem-dev/
            #     evidence/loop_run/{loop_id} → db.loop_sessions.
            from services.evidence_pointer import build_evidence_message
            files_changed = list(commit.get("files") or [])
            scan_results = (self.context or {}).get("scan_results") or {}
            sev = (scan_results.get("summary", {}) or {}).get("by_severity", {}) \
                if isinstance(scan_results, dict) else {}
            verify_failed = (self.context or {}).get("verify_failed_files") or []
            body_lines = []
            if pr_url:
                headline = f"🚀 **Loop run complete — PR opened for `{sha7}`.**"
                body_lines.append(
                    "_Not live yet — merge the PR on GitHub to ship it._"
                )
            else:
                headline = f"🚀 **Loop run complete — shipped `{sha7}`.**"
            body_lines.append(f"- {len(files_changed)} file(s) changed")
            if sev:
                body_lines.append(
                    f"- Security scan: {sev.get('critical', 0)} critical, "
                    f"{sev.get('high', 0)} high"
                )
            if verify_failed:
                body_lines.append(
                    f"- Verify: {len(verify_failed)} file(s) still failing"
                )
            built = build_evidence_message(
                kind="loop_run", record_id=self.loop_id,
                headline=headline, body_lines=body_lines,
                preview_items=[f"`{p}`" for p in files_changed],
                preview_total=len(files_changed),
                link_label="View PR" if pr_url else "View commit",
                link_url=(pr_url or commit.get("html_url")),
            )
            reply = built["text"]
            evidence_ref = built["evidence_ref"]
        elif state == LoopState.COMPLETED:
            reply = f"✅ **Loop run complete.** {msg}".strip()
        elif state == LoopState.ABORTED:
            reply = f"⏹️ **Loop cancelled** at {self.phase or '?'} phase."
        else:
            reply = (f"❌ **Loop failed** at {self.phase or '?'} phase — "
                     f"{msg[:300]}")
        assistant_turn: dict = {"role": "assistant", "content": reply,
                                 "ts": now, "provider": "loop",
                                 "loop_id": self.loop_id}
        if evidence_ref:
            assistant_turn["evidence_ref"] = evidence_ref
        try:
            await self.db.chat_sessions.update_one(
                {"session_id": self.session_id, "user_id": self.user_id},
                {
                    "$setOnInsert": {
                        "session_id": self.session_id,
                        "user_id":    self.user_id,
                        "created_at": now,
                        "project_id": self.project_id,
                    },
                    "$set": {"updated_at": now,
                             "last_message": reply[:120]},
                    "$push": {"turns": {"$each": [
                        {"role": "user", "content": self.user_message,
                         "ts": user_turn_ts, "loop_id": self.loop_id},
                        assistant_turn,
                    ], "$slice": -200}},
                },
                upsert=True,
            )
        except Exception as e:                            # noqa: BLE001
            logger.warning("[loop %s] chat turn persist failed (non-fatal): %r",
                           self.loop_id, e)

    async def _emit(self, state: LoopState, phase: str, **kw) -> None:
        self.state = state
        self.phase = phase
        ev = _new_event(self.loop_id, state, phase, **kw)
        # Iter 309 · Batch-2 Item 6 (bug_verify_315 fix) — record to
        # the SSE replay buffer at the PRODUCER, not the consumer.
        # If we only record when a stream is consuming, then events
        # emitted while the browser is disconnected are lost — the
        # exact failure mode the buffer exists to prevent.
        try:
            from services.sse_replay_buffer import record as _sse_record
            _sse_record(self.loop_id, ev)
        except Exception:
            pass
        await self.queue.put(ev)
        await _persist_session(self.db, self._doc(extra={"last_event": ev}))
        # Iter 339d — at terminal, persist the loop's turn pair into
        # chat_sessions ONCE so the run survives a page reload.
        if state in _TERMINAL:
            await self._persist_chat_turns(state, ev)
            # Iter 364 — Phase-3 loop_execution_log row for every
            # terminal state (completed / failed / aborted / expired).
            try:
                from services import loop_beta as _lb
                # Resolve tier best-effort so we can slice adoption
                # numbers by plan later.
                tier = "unknown"
                try:
                    u = await self.db.dev_users.find_one(
                        {"user_id": self.user_id},
                        {"_id": 0, "tier": 1},
                    )
                    tier = (u or {}).get("tier") or "unknown"
                except Exception:
                    pass
                # Resume reason (if set by _run_pipeline total-budget
                # branch or resume_stale) doubles as stuck_reason.
                stuck_reason = None
                try:
                    s = await self.db.loop_sessions.find_one(
                        {"loop_id": self.loop_id},
                        {"_id": 0, "resume_reason": 1},
                    )
                    stuck_reason = (s or {}).get("resume_reason")
                except Exception:
                    pass
                await _lb.log_execution(
                    self.db,
                    user_id=self.user_id,
                    loop_id=self.loop_id,
                    tier=tier,
                    status=state.value if hasattr(state, "value") else str(state),
                    duration_s=max(0.0, time.time() - self._started_at),
                    stuck_reason=stuck_reason,
                    used_maxx=self.used_maxx,
                    used_parallel_agents=self.used_parallel_agents,
                    worker_tape_viewed=False,   # set by /stream endpoint hook
                    agent_count=self.agent_count,
                )
            except Exception as _e:                     # noqa: BLE001
                logger.debug("[loop %s] loop_execution_log write failed: %r",
                             self.loop_id, _e)
            # Iter 365 · Phase 3 — funnel event: first_task_shipped
            # (fires only on COMPLETED terminal, once per user).
            try:
                if state == LoopState.COMPLETED:
                    from services.signup_guards import emit_funnel_event
                    _stamped = await self.db.dev_users.find_one_and_update(
                        {"user_id": self.user_id,
                         "first_ship_at": {"$exists": False}},
                        {"$set": {"first_ship_at": time.time()}},
                        projection={"_id": 0, "user_id": 1},
                    )
                    if _stamped:
                        await emit_funnel_event(
                            self.db, user_id=self.user_id,
                            event_type="first_task_shipped",
                            metadata={"loop_id":  self.loop_id,
                                      "used_maxx": self.used_maxx},
                        )
            except Exception as _fne:                   # noqa: BLE001
                logger.debug("[loop %s] first_task_shipped emit failed: %r",
                             self.loop_id, _fne)
        # ── Iter 315 · Fix 1 — persist phase-transition to loop_events ──
        # Diagnostic aggregator (`services/loop_speed_diagnostic.py::
        # _phase_durations_from_events`) reads `db.loop_events` grouped
        # by (loop_id, phase, ts) to compute per-phase wall-clock. Before
        # Iter 315 only audit kinds (scope_drift, task_spec_freeze,
        # plan_ungrounded_paths) wrote to that collection, so every
        # regular loop reported n:0 for every phase in the speed report.
        # Fix: fire a `state_transition` row per emit. `kind` marker
        # keeps this family distinct from the audit kinds. Fire-and-
        # forget — a Mongo failure must NEVER break the live SSE loop.
        try:
            await self.db.loop_events.insert_one({
                "loop_id":    self.loop_id,
                "user_id":    self.user_id,
                "project_id": self.project_id,
                "kind":       "state_transition",
                "state":      state.value if hasattr(state, "value") else str(state),
                "phase":      phase,
                "ts":         ev.get("timestamp") or _iso(),
                "seq":        ev.get("seq"),
                "created_at": _now(),
            })
        except Exception as _e:                        # noqa: BLE001
            # Log-only. Diagnostic honesty is worth less than a
            # working loop.
            logger.debug(
                "[loop %s] loop_events state_transition write failed "
                "(non-fatal): %r", self.loop_id, _e,
            )

    # ── Iter 309 · Live Narration (Part 1) ─────────────────────────────
    #
    # `_narrate()` emits a PARALLEL narration event on top of any
    # existing state-transition emits. Frontend filters events by
    # `data.type == "narration"` to render the live-feed line list +
    # the ECG strip per step.
    #
    # DESIGN INVARIANTS (do not break):
    #   1. Zero new async loops / timers. Every narration is emitted
    #      synchronously from an existing code path — the Item 5
    #      heartbeat-count contract test (exactly one
    #      `async def _heartbeat_loop`) must stay green.
    #   2. Backward compat: the narration event is a regular SSE frame
    #      via `_emit()`. Consumers that don't know about narration
    #      (older frontends, tests) just render it as another event.
    #   3. `ts_epoch` is added inside `data` (numeric server time) so
    #      the frontend timer maths don't have to parse the top-level
    #      ISO `timestamp` string every 100ms tick. On SSE reconnect
    #      the frontend recomputes elapsed from `ts_epoch`, never from
    #      client `Date.now()` at receipt.
    #   4. Text rule (founder spec): ≤ 10 words, factual, present-tense
    #      active voice. No filler ("please wait", "hang tight"). The
    #      helper does NOT enforce this — callers must obey.
    #   5. Failure signal: the LAST narration event for a step before
    #      a phase transition must carry `tone="danger"` so the ECG
    #      strip flatlines red. No separate "step failed" event.
    async def _narrate(
        self,
        step: str,                   # plan | execute | verify | scan | ship
        tone: str,                   # pending | success | warning | danger
        text: str,                   # ≤ 10 words, present tense
        correlation_id: str = "",    # pairs pending↔done events
        extra: Optional[dict] = None,
    ) -> None:
        import time as _time
        # 2026-08-27 — "Show the Outcome, Never the Engine" P0c. The
        # design invariant above (#4) says callers must obey the
        # plain-language rule but the helper never enforced it — this
        # is the enforcement, applied once here so every current and
        # future caller is covered (no per-caller filtering needed).
        text = _strip_engine_leak_tokens(text)
        data: dict = {
            "type":           "narration",
            "tone":           tone,
            "narration_step": step,
            "narration_text": text,
            "correlation_id": correlation_id or "",
            "ts_epoch":       _time.time(),
        }
        if extra:
            data.update(extra)
        # Emit under the CURRENT phase/state so the SSE frame's outer
        # phase field stays coherent with what the engine is actually
        # doing. Narration never changes state; it only observes.
        await self._emit(self.state, self.phase, step=0, total_steps=5,
                         message=text, data=data)
        # Iter 332 — stall/loop detector (defense-in-depth). If the same
        # 3-narration sequence repeats twice in a row, the engine is
        # cycling (e.g. execute→gate→execute). Auto-abort instead of
        # burning compute silently for minutes.
        key = f"{step}|{tone}|{text}"
        ring = self._narration_ring
        ring.append(key)
        if len(ring) > 12:
            del ring[:-12]
        if (len(ring) >= 6 and ring[-3:] == ring[-6:-3]
                and self.state not in _TERMINAL):
            logger.error(
                "[loop %s] STALL DETECTED — narration sequence repeated "
                "twice: %r — auto-aborting.", self.loop_id, ring[-3:],
            )
            self.context["stall_auto_abort"] = {
                "repeated_sequence": ring[-3:], "ts": _iso(),
            }
            await self._fail(
                self.phase or "?",
                "Stall detected: the same step sequence repeated twice — "
                "loop auto-aborted to prevent an infinite cycle.",
            )
            raise asyncio.CancelledError("loop stall auto-abort")

    def _doc(self, extra: Optional[dict] = None) -> dict:
        out = {
            "loop_id":    self.loop_id,
            "user_id":    self.user_id,
            "project_id": self.project_id,
            # Part XIII · 2(a) — persist the review mode with the
            # session so rehydration + history can see it.
            "mode":       self.mode,
            "state":      self.state.value,
            "phase":      self.phase,
            "context":    self.context,
        }
        # P1g — mirror the claimed job record into every persist so
        # the session doc always carries the live lease. Omitted
        # while unclaimed (fresh/rehydrated engines) so existing
        # docs keep their shape until a job is actually claimed.
        if self._job:
            out["job"] = dict(self._job)
        if extra:
            out.update(extra)
        return out

    async def _record_timeout_stat(self) -> None:
        # Iter 350 — intent-gate observability (best-effort).
        try:
            from services.loop_intent_stats import record_intent_stat
            await record_intent_stat(self.db, "timeout_failed")
        except Exception:                               # noqa: BLE001
            pass

    async def _pause_for_cost_cap(self, phase: str, message: str) -> None:
        """2026-08 hardening (F2) — a cost-cap breach is a budget PAUSE,
        not a failure (C4: "blocked ≠ failed" applied to budget). Mirrors
        the verify self-heal-exhausted PAUSED_FOR_USER pattern (see
        _do_verify) instead of routing through _fail(). Additive-only
        helper; does not touch any other state-transition path."""
        self.context["error_code"] = "COST_CAP_REACHED"
        self.state = LoopState.PAUSED_FOR_USER
        self.phase = phase
        await _persist_session(self.db, self._doc())
        try:
            from services.loop_safety import release_loop_lock
            await release_loop_lock(
                self.db, self.project_id or "_no_project",
                self.user_id, self.loop_id,
            )
        except Exception:
            pass
        await self._emit(
            LoopState.PAUSED_FOR_USER, phase,
            message=message,
            data={"error_code": "COST_CAP_REACHED", "kind": "cost_cap_paused"},
            requires_user_action=True,
        )

    async def _fail(self, phase: str, reason: str,
                     data: Optional[dict] = None) -> None:
        self.state = LoopState.FAILED
        self.phase = phase
        self.context["errors_encountered"].append(
            {"phase": phase, "error": reason, "ts": _iso()},
        )
        await _log_error(self.db, self.loop_id, phase, reason,
                         context=self.context)
        await _persist_session(self.db, self._doc())
        # Iter 212m-115 safety #4 — feed the circuit breaker + release
        # the concurrent-loop lock so the user can retry (after the
        # cooldown if they've hit FAIL_THRESHOLD).
        try:
            from services.loop_safety import (
                record_loop_failure, release_loop_lock,
            )
            proj_key = self.project_id or "_no_project"
            await record_loop_failure(
                self.db, proj_key, self.user_id, phase, reason,
            )
            await release_loop_lock(
                self.db, proj_key, self.user_id, self.loop_id,
            )
        except Exception as e:                              # noqa: BLE001
            logger.debug("safety hooks on _fail failed: %r", e)
        # Iter 362 · Bug — surface actual verify lint/type errors to
        # the user (founder-directed). Previously the terminal FAILED
        # event only carried the `reason` string; the chat UI rendered
        # a generic "Verify failed after 2 attempts" narration with
        # zero actionable detail. Now callers can pass structured
        # `data` (failed_files + errors) that the frontend renders in
        # a dedicated LoopFailureCard so the user can either fix
        # manually or give ORA a more specific follow-up.
        _emit_data: dict = {"kind": "terminal_fail",
                            "phase": phase,
                            "reason": reason}
        # For verify-phase terminal fails we already persisted rich
        # context (verify_failed_files + verify_last_errors). Inject
        # them into the FAILED emit as first-class fields so the
        # frontend LoopFailureCard doesn't need a second HTTP round-trip.
        if phase == "verify":
            _emit_data["failed_files"] = list(
                self.context.get("verify_failed_files") or [])[:12]
            _emit_data["errors"] = list(
                self.context.get("verify_last_errors") or [])[:25]
            _emit_data["max_self_heals"] = MAX_SELF_HEALS
        if isinstance(data, dict):
            _emit_data.update(data)
        await self._emit(LoopState.FAILED, phase,
                         message=reason,
                         data=_emit_data,
                         requires_user_action=True)


_TERMINAL = {LoopState.COMPLETED, LoopState.FAILED, LoopState.ABORTED}


# ─── Adapter layer ────────────────────────────────────────────────────

# NOTE (P1H, 2026-11-25): `_generate_plan` (+ `_CostCapPaused` /
# `PLAN_LLM_TIMEOUT_S`) moved verbatim to services/loop_engine_plan.py;
# re-exported above so call sites keep working unchanged.


# Registry of live engines keyed by loop_id, so the same instance can
# be reached from /confirm + /stream within the same worker.  Cross-
# worker continuation falls back to the Mongo state.
_LIVE: dict[str, "LoopEngine"] = {}


def register(engine: "LoopEngine") -> None:
    _LIVE[engine.loop_id] = engine


def deregister(loop_id: str) -> None:
    _LIVE.pop(loop_id, None)


def lookup(loop_id: str) -> Optional["LoopEngine"]:
    return _LIVE.get(loop_id)


# ─── Iter 212m-144 — cross-worker engine rehydration ─────────────────
#
# `_LIVE` is per-process in-memory. With multiple uvicorn workers in
# PROD, `start()` can land on worker A (engine created in A's _LIVE)
# while `confirm()` lands on worker B (lookup returns None → 404
# "Loop not found or already finished"). The Mongo `loop_sessions`
# collection always has the latest persisted state — we just need
# to reconstruct an engine instance from that doc when the local
# worker has no record.
#
# Rehydration is safe ONLY for engines that are PAUSED (waiting on a
# user action like AWAITING_CONFIRMATION / PAUSED_FOR_USER). If a
# loop is mid-execution on worker A and worker B tries to rehydrate,
# we'd end up with two engines racing against each other — explicit
# guard below.
async def lookup_or_rehydrate(
    db, loop_id: str,
) -> Optional["LoopEngine"]:
    """Local lookup first; fall back to rebuilding the engine from
    the Mongo session doc when the loop is in a PAUSED state.

    Returns None if no session exists OR the persisted state is
    mid-execution (caller gets a clean 404 instead of a stale split-
    brain rehydration).

    P1g exception: a mid-execution doc whose owner is provably dead
    (see `_job_is_orphaned` — missed job heartbeat, or legacy doc
    stale past STALE_AFTER_S) is reconciled first (CAS) and then
    rehydrated as PAUSED, so the caller gets a resumable engine
    instead of a 404. A live owner's doc still refuses as before.
    """
    eng = _LIVE.get(loop_id)
    if eng is not None:
        # Iter 212m-176 — split-brain guard. A local engine that is
        # sitting IDLE (awaiting user input) may be a stale copy: the
        # pipeline may have advanced on another worker (confirm landed
        # there via rehydration). If Mongo disagrees with the idle
        # local copy, evict it and fall through to a fresh rehydrate —
        # otherwise confirm/confirm-ship silently no-op against the
        # stale state (observed in PROD: ship 200 but nothing pushed).
        _IDLE = {LoopState.AWAITING_CONFIRMATION, LoopState.PAUSED_FOR_USER}
        if db is not None and eng.state in _IDLE:
            _doc = await load_session(db, loop_id)
            _dstate = (_doc or {}).get("state")
            _dphase = (_doc or {}).get("phase") or "plan"
            if _doc and (_dstate != eng.state.value or _dphase != eng.phase):
                logger.warning(
                    "[loop %s] STALE local engine (local=%s/%s mongo=%s/%s) "
                    "— evicting and rehydrating", loop_id,
                    eng.state.value, eng.phase, _dstate, _dphase,
                )
                _LIVE.pop(loop_id, None)
                eng = None
        if eng is not None:
            return eng
    if db is None:
        return None
    doc = await load_session(db, loop_id)
    if not doc:
        return None
    persisted_state = doc.get("state")
    # Only rehydrate PAUSED loops — these are safe because no
    # pipeline task is running anywhere right now (the engine on
    # worker A finished its current phase, persisted, and exited
    # _run_pipeline waiting for a queue event we will never put).
    _PAUSED_STATES = {
        LoopState.AWAITING_CONFIRMATION.value,
        LoopState.PAUSED_FOR_USER.value,
        # 2026-08-27 · Restart-loop fix — EXPIRED has no live pipeline
        # anywhere (the sweep already terminated it) and retains its
        # plan/context, so rehydrating it is exactly as safe as PAUSED.
        LoopState.EXPIRED.value,
    }
    if persisted_state not in _PAUSED_STATES:
        # P1g — a mid-execution doc whose owner is provably dead
        # (missed job heartbeat, or legacy doc stale past
        # STALE_AFTER_S) is NOT "running elsewhere" — it is an
        # orphan of a dead worker. Reconcile it (CAS: a live owner
        # heartbeating late, or a racing worker, loses and we
        # still return None) and fall through to the paused
        # rehydration below, so the caller gets a resumable engine
        # instead of a 404. A live owner's doc fails the orphan
        # test and keeps the old refusal — no split-brain.
        if _job_is_orphaned(doc):
            reconciled = await _reconcile_orphaned_job(db, doc)
            if reconciled is None:
                return None
            doc = reconciled
            persisted_state = doc.get("state")
            if persisted_state not in _PAUSED_STATES:
                # Reconcile landed on FAILED (mid-plan death) —
                # nothing to rehydrate; the doc itself is the
                # answer (status shows it, no 404; the router's
                # terminal guard turns a retry into 409).
                return None
        else:
            logger.warning(
                "[loop %s] refused rehydration in state %s "
                "(not paused); caller will get 404",
                loop_id, persisted_state,
            )
            return None
    # Iter 212m-169 — Rebuild BINContext during rehydrate so the
    # resumed loop keeps its request-scoped user+project+PAT
    # invariant.  If the PAT no longer decrypts (revoked, HKDF key
    # rotated), the loop still rehydrates but bin_ctx stays None —
    # the fallback DB path in EXECUTE/SHIP will surface a clean
    # "GitHub credentials missing" instead of crashing.
    rehydrated_bin_ctx = None
    try:
        from services.ora_context import build_ora_context
        rehydrated_bin_ctx = await build_ora_context(
            user_id=doc.get("user_id") or "",
            project_id=doc.get("project_id"),
            db=db,
            is_founder=False,   # rehydrated sessions default non-founder
        )
    except Exception as _bce:                            # noqa: BLE001
        logger.warning(
            "[loop %s] REHYDRATE — bin_ctx rebuild failed: %r "
            "(engine will DB-fallback per phase)",
            loop_id, _bce,
        )

    eng = LoopEngine(
        db=db, loop_id=loop_id,
        user_id=doc.get("user_id") or "",
        project_id=doc.get("project_id"),
        user_message=(doc.get("context") or {}).get(
            "original_request", "",
        ),
        bin_ctx=rehydrated_bin_ctx,
        # Part XIII · 2(a) — restore the review mode the loop was
        # started with (None = full Council, as at start).
        mode=doc.get("mode"),
    )
    # Restore state machine + accreted context.
    try:
        eng.state = LoopState(persisted_state)
    except ValueError:
        eng.state = LoopState.AWAITING_CONFIRMATION
    eng.phase = doc.get("phase") or "plan"
    if doc.get("context"):
        eng.context = doc["context"]
    # P1k — restore the mode pill the start router resolved. The
    # EXECUTE engine is this rehydrated instance (confirm lands on a
    # different request/worker than start), so without this the pill
    # set at start would be lost and every loop would silently run
    # the full Council. Absent/unknown → None = full Council (also
    # the safe default for loops started before this change).
    from services.mode_routing import normalize_mode_pill as _norm_pill
    # `or eng.mode`: the constructor above already restored mode
    # from the doc's top-level "mode" key (part13); the context
    # dict's "mode" may be absent on loops started before p1k, and
    # _norm_pill(None) is None — without the fallback this line
    # would wipe the already-restored mode.
    eng.mode = _norm_pill((doc.get("context") or {}).get("mode")) or eng.mode
    register(eng)
    logger.info(
        "[loop %s] REHYDRATED from Mongo (state=%s phase=%s) "
        "in worker pid=%s",
        loop_id, eng.state.value, eng.phase, _PID,
    )
    return eng


# Defensive shutdown hook for tests.
def reset_registry() -> None:                            # noqa: D401
    _LIVE.clear()


# Re-export the canonical SSE event factory so the router can synthesise
# events when an engine isn't in this worker's memory (e.g. /status).
new_event = _new_event
