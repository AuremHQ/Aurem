"""
routers/loop.py — Iter 212m-60 (Loop Mode Phase B)

Six endpoints over the LoopEngine state machine.  All paths sit
under the /api/aurem-dev prefix from main.py:

    POST /loop/start                  → kick off a new loop (returns
                                        loop_id, runs plan-phase to
                                        completion, then pauses on
                                        AWAITING_CONFIRMATION).
    POST /loop/{loop_id}/confirm      → user approves (or rejects) the
                                        plan; engine begins
                                        EXECUTE → VERIFY → SCAN → SHIP.
    POST /loop/{loop_id}/pause-response → resume an engine paused for
                                          user input (retry/skip/abort).
    GET  /loop/{loop_id}/status       → current Mongo snapshot.
    GET  /loop/{loop_id}/stream       → SSE feed of every event since
                                        connection time, plus all
                                        future ones until terminal.
    POST /loop/{loop_id}/cancel       → user cancels.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from cto_services.auth import current_dev
from cto_services.db import get_db
from services import loop_engine as eng

logger = logging.getLogger(__name__)
from services.feature_flags import is_enabled
from services.rate_limiter import check_rate_limit_async

router = APIRouter(prefix="/loop", tags=["Loop Mode"])

# 2026-11-09 — devil's-advocate audit: per-user ceiling on
# POST /loop/start. Generous enough that no legitimate user starting/
# cancelling a few loops in a minute ever sees it; low enough to bound
# a rapid start/cancel abuse cycle instead of leaving it unbounded.
_LOOP_START_RATE_PER_MIN = 10

# Release It! Governor pattern — hard wall-clock ceiling on the SSE
# generator (Iter 282). Module-scoped so the /_diagnostics endpoint
# can inspect the ACTUAL runtime value, not a hardcoded echo.
STREAM_MAX_S = 20 * 60

# All 6 loop-machinery collections that Iter 282 gave TTL indexes.
# Module-scoped for the same "real runtime inspection" reason.
_TTL_MANAGED_COLLECTIONS = (
    "loop_events",
    "loop_locks",
    "loop_failures",
    "loop_sessions",
    "loop_verification_log",
    "loop_run_log",
)


# ─── Request models ───────────────────────────────────────────────────

class StartBody(BaseModel):
    project_id:   Optional[str] = None
    user_message: str            = Field(..., min_length=1, max_length=8000)
    # Iter 339d — chat session to persist the loop's turn pair into at
    # terminal, so loop runs survive a page reload (founder report:
    # "50 runs, chat empty after reload on prod").
    session_id:   Optional[str] = Field(None, max_length=64)
    # Part XIII · 2(a) — review mode (swift / pro / maxx), threaded
    # from the ChatPanel picker exactly like /chat/stream already
    # does. None (omitted) = full Council, as today — the engine
    # stores it on LoopEngine.mode and persists it on the session.
    # Anything outside the swift/pro/maxx set is rejected 422 in
    # start_loop below.
    mode:         Optional[str] = Field(None, max_length=16)


class ConfirmBody(BaseModel):
    approved: bool
    feedback: Optional[str] = Field(None, max_length=2000)


class PauseResponseBody(BaseModel):
    action:   str                = Field(..., pattern="^(retry|skip|abort)$")
    feedback: Optional[str]      = Field(None, max_length=2000)


class SubmitFilesBody(BaseModel):
    files: list[dict] = Field(..., max_length=200)


# ─── Endpoints ────────────────────────────────────────────────────────

@router.post("/start")
async def start_loop(body: StartBody,
                     request: Request,
                     authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "DB unavailable")
    # Part XIII · 2(a) — normalise + validate the review mode BEFORE
    # any side effect (lock, wallet hold, rate limit). Same swift /
    # pro / maxx vocabulary as /chat/stream; None = full Council.
    _mode = (body.mode or "").strip().lower() or None
    if _mode is not None and _mode not in ("swift", "pro", "maxx"):
        raise HTTPException(422, {
            "error":   "invalid_loop_mode",
            "message": f"Unknown loop mode {_mode!r} — expected swift, pro or maxx.",
        })
    from services.team_permissions import check_permission
    await check_permission(user, "loop", "write", db=db)
    # Iter 364 — Kill switch (env or DB flag) — hard-off for everyone
    # including founders / betas. Instant rollback without a deploy.
    from services import loop_beta as _lb
    if await _lb.is_kill_switch_on_async(db):
        await _lb.log_gate_decision(
            db, entry_point="loop_start", user_id=user.get("user_id", ""),
            tier=user.get("tier"), decision="denied", reject_reason="kill_switch",
        )
        raise HTTPException(403, {
            "error":       "loop_mode_kill_switch",
            "message":     ("Loop Mode is temporarily disabled while we "
                            "investigate a stability issue. Try again "
                            "shortly."),
            "coming_soon": True,
        })
    # Iter 364 — Tiered gate. Founder/admin bypass; Pro/Team need
    # loop_beta_enabled=True on their dev_users doc; Free/Starter
    # locked (paid-tier differentiator + protects against the still-
    # open free-tier abuse hole in /chat/send).
    allowed, reject_reason = _lb.is_user_allowed(user)
    is_founder = bool(
        user.get("is_admin") or user.get("is_unlimited")
        or (user.get("tier") == "founder")
    )
    # Iter 212m-182 · Guard 21 — gate-parity telemetry (best-effort,
    # never blocks the request). See log_gate_decision docstring: this
    # is the data trail that would have surfaced the 212m-181 drift
    # (loop_start unlocked for Pro/Team, chat_stream silently not) on
    # the admin dashboard instead of waiting for a founder report.
    await _lb.log_gate_decision(
        db, entry_point="loop_start", user_id=user.get("user_id", ""),
        tier=user.get("tier"),
        decision="allowed" if allowed else "denied",
        reject_reason=None if allowed else reject_reason,
    )
    if not allowed:
        # Nice UX per rejection class.
        if reject_reason == "beta_not_enabled":
            raise HTTPException(403, {
                "error":       "loop_beta_not_enabled",
                "message":     ("Loop Mode is in phased beta rollout. "
                                "Reply to your welcome email to request "
                                "access — approvals happen within 1 "
                                "business day."),
                "coming_soon": True,
                "tier":        user.get("tier"),
            })
        raise HTTPException(403, {
            "error":       "loop_mode_locked",
            "message":     ("Loop Mode is a Pro/Team feature — upgrade "
                            "your plan to unlock GitHub commit flow."),
            "coming_soon": True,
            "tier":        user.get("tier"),
            "upgrade_url": "/pricing",
        })
    # 2026-11-09 — devil's-advocate audit: start_loop is almost
    # certainly the single most LLM-expensive endpoint in the product
    # (each call can drive a full Plan->Execute->Verify->Scan->Ship
    # pipeline), yet had zero request-frequency limiting. The existing
    # circuit breaker only trips after repeated FAILURES; the
    # concurrency cap only bounds SIMULTANEOUS loops. Neither stops a
    # start->cancel->start->cancel cycle, each incurring at least one
    # real LLM call during Plan, repeated as fast as HTTP round-trips
    # allow. Same check_rate_limit_async every other rate-limited
    # route in this codebase uses (e.g. routers/fix_pipeline.py's
    # revert endpoints) — its own Redis-outage fallback is the
    # per-process in-memory limiter, not "unlimited", so this needs no
    # separate backstop. Founders are NOT exempted here (unlike the
    # tier gate above) — a leaked/compromised founder session is
    # exactly the account an attacker would want unlimited LLM spend
    # on.
    if not await check_rate_limit_async(
        f"loop-start:{user['user_id']}", _LOOP_START_RATE_PER_MIN,
    ):
        raise HTTPException(429, {
            "error":   "loop_start_rate_limited",
            "message": "Too many Loop starts — slow down and try again shortly.",
        })
    # ── Iter 349 · Read-only intent gate ──────────────────────────────
    # PROD P0: a simple read-only question ("what is the current CI
    # status on main") triggered the full Loop pipeline and hung at
    # "Generating plan…" 90+ s. Cheap regex heuristic intercepts such
    # queries BEFORE any lock/session/LLM work and tells the frontend
    # to answer via the fast chat stream instead. Action verbs always
    # win ("why is login failing AND fix it" still runs the loop).
    # Env-gated (LOOP_INTENT_GATE, default on) for one-flip rollback.
    _intent_gate = os.environ.get(
        "LOOP_INTENT_GATE", "true").lower() in ("1", "true", "yes", "on")
    if _intent_gate:
        from services.loop_intent import detect_read_only_intent
        _is_read_only, _intent_reason = detect_read_only_intent(
            body.user_message)
        if _is_read_only:
            logging.getLogger("aurem.loop").info(
                "[loop intent-gate] read-only query redirected to chat "
                "(reason=%s, user=%s): %.120s",
                _intent_reason, user["user_id"], body.user_message,
            )
            from services.loop_intent_stats import record_intent_stat
            await record_intent_stat(db, "chat_redirect")
            return {
                "loop_id":          None,
                "redirect_to_chat": True,
                "intent":           "read_only",
                "reason":           _intent_reason,
            }

    # 2026-08-27 · P1 — Intent grounding (Journey/Intent-Grounding build
    # round). A bare "yes"/"ship it" replying to ORA's OWN concrete
    # proposal (a scan report) is FULLY SCOPED by that proposal — it must
    # NOT be judged word-count-ambiguous by the gate below. Resolve it
    # against the session's `pending_scan` (written by chat.py's Mode E
    # block) BEFORE the ambiguity gate ever sees the raw "yes".
    source_findings: Optional[list] = None
    effective_message = body.user_message
    from services.intent_grounding import resolve_confirmatory_scope, NO_PENDING_PROPOSAL_MESSAGE
    try:
        _grounding = await resolve_confirmatory_scope(
            db, user["user_id"], body.session_id, body.user_message,
        )
    except Exception as _ge:
        logger.warning("[loop intent-grounding] resolve failed, falling back "
                       "to raw message: %r", _ge)
        _grounding = {"grounded": False}
    if _grounding.get("grounded"):
        if _grounding.get("no_pending"):
            # A real confirmatory reply, but nothing pending to confirm —
            # ask ONCE for the missing scope. This is NOT the same as
            # "too broad" (that implies a broad, un-scoped ASK; this is
            # simply a confirmation with no proposal behind it).
            return {
                "loop_id":             None,
                "needs_clarification": True,
                "reason":              "no_pending_proposal",
                "message":             NO_PENDING_PROPOSAL_MESSAGE,
            }
        effective_message = _grounding["task_text"]
        source_findings = _grounding["source_findings"]

    # 2026-08-26 — Ambiguity gate (Blueprint Phase 1.3, formalized).
    # Loop Mode was unlocked for all Pro/Team users (2026-08-21) but
    # never got the same "too vague to act on safely" protection the
    # legacy manual-ship path (`cto_projects.py::submit_task`) has had
    # since 2026-08-25 — a real, live customer-facing gap, not a
    # theoretical one. Same shared helper, checked BEFORE any lock/
    # session/LLM work so a vague message costs nothing. Mirrors the
    # `redirect_to_chat` short-circuit shape above so the frontend can
    # handle both the same way (no loop_id created, no engine spun up).
    # Skipped entirely when P1 grounding above already resolved a
    # concrete scope — that message inherits the proposal's scope and
    # must never be re-judged as ambiguous.
    from services.ambiguity_gate import is_ambiguous_task, CLARIFICATION_MESSAGE
    if source_findings is None and is_ambiguous_task(effective_message):
        logging.getLogger("aurem.loop").info(
            "[loop ambiguity-gate] vague task redirected to clarification "
            "(user=%s): %.120s", user["user_id"], body.user_message,
        )
        return {
            "loop_id":             None,
            "needs_clarification": True,
            "message":             CLARIFICATION_MESSAGE,
        }

    # Iter 212m-115 safety #4 — Circuit breaker: refuse new starts if
    # this {project_id, user_id} has hit 3+ failures in the last 15 min.
    # Founders bypass (so we never block our own debugging).
    from services.loop_safety import (
        is_loop_circuit_open, acquire_loop_lock,
    )
    proj_key = body.project_id or "_no_project"
    if not is_founder:
        circuit_open, fail_count, retry_after = await is_loop_circuit_open(
            db, proj_key, user["user_id"],
        )
        if circuit_open:
            raise HTTPException(429, {
                "error":             "loop_circuit_open",
                "fail_count":        fail_count,
                "retry_after_seconds": retry_after,
                "message": (
                    f"Loop disabled for this project — {fail_count} failed "
                    f"runs in the last 15 minutes. Try again in "
                    f"{(retry_after or 0) // 60} min "
                    f"{(retry_after or 0) % 60} s."
                ),
            })

    loop_id = eng.new_loop_id()
    # Iter 364 — Per-user in-flight concurrency cap (default 1).
    # Founders bypass so we can debug multi-loop scenarios; everyone
    # else can only have LOOP_MAX_CONCURRENT_PER_USER active loops at
    # once. This is a coarse belt on top of the per-project loop_lock:
    # a user with 3 projects could otherwise start 3 loops in parallel
    # and blow up their Maxx cost budget in one minute.
    if not is_founder:
        n_active = await _lb.count_active_loops(db, user["user_id"])
        if n_active >= _lb.LOOP_MAX_CONCURRENT_PER_USER:
            raise HTTPException(409, {
                "error":       "too_many_in_flight",
                "in_flight":   n_active,
                "max_allowed": _lb.LOOP_MAX_CONCURRENT_PER_USER,
                "message":     (f"You already have {n_active} loop(s) "
                                "in progress. Wait for the current run "
                                "to finish (or cancel it) before starting "
                                "another."),
            })
    # G14 · Per-account task burst limit (5/hr for free/starter). Pro/
    # Team bypass. Founders bypass. Prevents rapid-fire farming that
    # slips past the token-budget gate on chat/send.
    from services.signup_guards import assert_task_burst_ok
    await assert_task_burst_ok(
        db,
        user_id=user["user_id"],
        ip=(request.client.host if request and request.client else "?"),
        tier=(user.get("tier") or "free"),
        is_founder=is_founder,
    )
    # Closing-the-bypass-doors audit — Loop Mode reaches the exact same
    # paid worker (plan → execute → verify → scan → ship) as the manual
    # Fix flow, but had no fix_entitlement check at all. Checked here,
    # synchronously, before the loop lock/engine are created, so an
    # unentitled caller gets a clean 402 instead of a loop that starts
    # and then silently fails deep inside the engine.
    from services.fix_entitlement import assert_fix_entitled
    await assert_fix_entitled(db, user["user_id"])
    # Master Prompt v2 Part 1.1 — wallet hold for the whole loop run,
    # BEFORE the lock/engine are created. Settled/released once the
    # engine reaches a terminal state — see
    # services/loop_engine_helpers.py::_persist_session, the one choke
    # point every state transition already goes through. A run already
    # in progress finishes even if the balance hits zero afterward —
    # this is a single hold at start, not a per-phase charge.
    from services.wallet import assert_wallet
    await assert_wallet(db, user_id=user["user_id"], action="loop_run",
                        run_id=loop_id, idempotency_key=f"wallet_hold:{loop_id}")
    # Iter 212m-115 safety #2 — Concurrent-loop lock. Refuses a 2nd
    # parallel loop on the same project for the same user.
    locked, existing = await acquire_loop_lock(
        db, proj_key, user["user_id"], loop_id,
    )
    if not locked:
        # The wallet hold above already fired for this loop_id — a
        # rejected start (lock contention) must release it, not leak
        # a stuck hold for a loop that never actually started.
        from services.wallet import finalize_hold
        await finalize_hold(db, user_id=user["user_id"], action="loop_run",
                            run_id=loop_id, ok=False, reason="loop_already_running")
        raise HTTPException(409, {
            "error":            "loop_already_running",
            "existing_loop_id": (existing or {}).get("loop_id"),
            "message":          "Another loop is already running for this "
                                "project. Wait for it to finish or cancel it.",
        })

    # Iter 350 — intent-gate observability: count every REAL engine
    # start (gate passed + lock acquired). Best-effort.
    from services.loop_intent_stats import record_intent_stat
    await record_intent_stat(db, "loop_triggered")

    # Iter 212m-169/170 — Build ORAContext ONCE at loop start.
    from services.ora_context import build_ora_context
    _bin_ctx_loop = await build_ora_context(
        user_id=user["user_id"],
        project_id=body.project_id,
        db=db,
        is_founder=is_founder,
    )

    engine = eng.LoopEngine(
        db=db, loop_id=loop_id,
        user_id=user["user_id"],
        project_id=body.project_id,
        user_message=effective_message,
        bin_ctx=_bin_ctx_loop,
        session_id=body.session_id,
        source_findings=source_findings,
        # Part XIII · 2(a) — thread the validated mode into the
        # engine (LoopEngine.mode; None = full Council as today).
        mode=_mode,
    )
    eng.register(engine)
    # P1k — mode-pill wiring (findings single-model hook). A loop run
    # is an agentic edit, so the pill goes through the existing
    # mode-resolution logic (resolve_loop_mode → resolve_model_mode);
    # swift/pro first attempts then take the single-model path in
    # _gen_via_parliament, maxx/unknown keep the full Council.
    # Persisted in the G5 context dict (persisted whole by _doc() on
    # every transition) so the pill survives the confirm-time
    # rehydration — lookup_or_rehydrate restores engine.mode from it.
    # NOTE (folded tree): part13's 422 above already rejects unknown
    # pills, so resolve_loop_mode only ever sees known pills (or
    # None) here — its unknown→None arm is defence in depth.
    from services.mode_routing import resolve_loop_mode
    _account_has_pro = (
        is_founder or (str(user.get("tier") or "").lower() in ("pro", "team"))
    )
    engine.mode = resolve_loop_mode(body.mode, account_has_pro=_account_has_pro)
    engine.context["mode"] = engine.mode
    # Iter 365 · Phase 3 — funnel event: first_loop_started.
    try:
        from services.signup_guards import emit_funnel_event
        _stamped = await db.dev_users.find_one_and_update(
            {"user_id": user["user_id"], "first_loop_at": {"$exists": False}},
            {"$set": {"first_loop_at": time.time()}},
            projection={"_id": 0, "user_id": 1},
        )
        if _stamped:
            await emit_funnel_event(
                db, user_id=user["user_id"],
                event_type="first_loop_started",
                metadata={"loop_id": loop_id, "project_id": body.project_id},
            )
    except Exception as _fne:
        logger.debug("first_loop_started emit failed: %r", _fne)

    # ── Iter 312 · Class 1 — Fire-and-forget plan phase ──────────────
    # Previously: `async for _ev in engine.start(): pass` synchronously
    # consumed the entire generator, blocking the HTTP response until
    # plan phase completed. For complex tasks whose Council/Parliament
    # consultation exceeded 60s, the frontend's blanket axios timeout
    # (frontend/src/lib/api.js:15) fired and rendered "Loop failed to
    # start" — but the backend session doc was already created and the
    # engine kept running. Chip + chat contradicted (chip was truth,
    # chat was lying). Repro'd on 2026-07-27 as loop_4473f240.
    #
    # Class 1 fix: schedule engine.start() as a background task and
    # return the initial response immediately. Session doc + lock are
    # already written by acquire_loop_lock() above (BEFORE this point),
    # so the "loop_already_running" 409 guarantee is preserved — a
    # concurrent second /loop/start would see the lock without racing
    # against the async task.
    #
    # Gated behind LOOP_START_ASYNC env flag (default True) for
    # one-flip rollback safety in case any downstream consumer still
    # expects the plan blob in the sync response body.
    _start_async = os.environ.get("LOOP_START_ASYNC", "true").lower() in ("1", "true", "yes", "on")
    if _start_async:
        asyncio.create_task(_drive_engine_to_completion(loop_id, engine))
        return {
            "loop_id":      loop_id,
            "state":        eng.LoopState.PLANNING.value,
            "phase":        "plan",
            "plan":         None,  # arrives via SSE stream
            "async_start":  True,
            # Part XIII · 2(a) — echo the stored mode so the caller
            # can confirm what the loop runs under (None = Council).
            "mode":         _mode,
        }

    # Legacy sync path — retained behind flag flip for one-deploy rollback.
    # Extracted to a helper so the default execution path in `start_loop`
    # contains no blocking-consumer pattern (see repro test #1).
    return await _start_loop_sync_legacy(loop_id, engine)


async def _drive_engine_to_completion(loop_id: str, engine):
    """
    Background driver for the Iter 312 async fire-and-forget path.

    Consumes the engine.start() async generator to completion outside
    the HTTP request-response cycle. Exceptions are logged but never
    re-raised — the client already received its 200 response. The
    engine writes its own terminal state to loop_sessions on error
    so the chip / /loop/active poll sees the truth.
    """
    try:
        async for _ev in engine.start():
            pass
    except Exception as _e:
        logging.getLogger("aurem.loop").exception(
            "[loop %s] background driver crashed: %r", loop_id, _e,
        )


async def _start_loop_sync_legacy(loop_id: str, engine):
    """
    Legacy synchronous plan-phase consumer.

    Only reachable when `LOOP_START_ASYNC=false`. Kept as an escape
    hatch for one-deploy rollback if the async fire-and-forget path
    (Iter 312 · Class 1) causes any regression for downstream
    consumers that still expect the plan blob inline. Do NOT call
    this from any new code path.
    """
    async for _ev in engine.start():
        pass
    return {
        "loop_id":      loop_id,
        "state":        engine.state.value,
        "phase":        engine.phase,
        "plan":         engine.context.get("plan"),
        "requires_user_action": engine.state.value == "awaiting_confirmation",
    }


@router.get("/intent-stats")
async def loop_intent_stats(hours: int = 24,
                            authorization: Optional[str] = Header(None)) -> dict:
    """Iter 350 — founder-only intent-gate observability.

    Hourly buckets (last `hours`, max 168): chat_redirect vs
    loop_triggered vs timeout_failed + overall redirect_rate. Traffic
    patterns are sensitive → same founder 403 as /loop/start.
    """
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "DB unavailable")
    is_founder = bool(
        user.get("is_admin") or user.get("is_unlimited")
        or (user.get("tier") == "founder")
    )
    if not is_founder:
        raise HTTPException(403, {"error": "founder_only"})
    from services.loop_intent_stats import get_intent_stats
    return await get_intent_stats(db, hours=max(1, min(hours, 168)))


@router.get("/active")
async def get_active_loop(
    project_id: Optional[str] = None,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Iter 212m-115 safety #3 — Resume on browser refresh. Returns
    the user's most recent non-terminal loop (paused at ship, plan
    awaiting confirm, etc.) so the frontend can re-hydrate the UI
    without losing the manual Ship gate.

    Scoped to {user_id, project_id} so no cross-user leak."""
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        return {"ok": True, "active": None}
    from services.team_permissions import check_permission
    ctx = await check_permission(user, "loop", "read", db=db)
    q = {
        "user_id":  ctx["effective_account_id"],
        "state":    {"$in": [
            # Iter 312 · Class 1 — `planning` MUST be included so that
            # the ChatPanel timeout-recovery poll (recovery of the
            # founder-reported loop_4473f240 desync) can see an
            # in-progress plan phase while the async background driver
            # is still consulting Council/Parliament. Excluding it
            # here re-opens the exact bug that Class 3 was supposed to
            # close: chip shows PLANNING, chat says failed, /loop/active
            # returns null so the frontend can't reconcile.
            "planning",
            "awaiting_confirmation", "executing", "verifying",
            "scanning", "shipping", "paused_for_user", "self_healing",
        ]},
    }
    if project_id:
        q["project_id"] = project_id
    doc = await db.loop_sessions.find_one(q, sort=[("updated_at", -1)])
    if not doc:
        return {"ok": True, "active": None}
    # Strip Mongo _id, GitHub PAT in ship_pending (security).
    doc.pop("_id", None)
    ctx = doc.get("context") or {}
    ship_pending = (ctx.get("ship_pending") or {}).copy()
    if ship_pending:
        ship_pending.pop("token", None)              # never leak token
    return {
        "ok":     True,
        "active": {
            "loop_id":    doc.get("loop_id"),
            "state":      doc.get("state"),
            "phase":      doc.get("phase"),
            "project_id": doc.get("project_id"),
            "plan":       ctx.get("plan"),
            "ship_pending": ship_pending if ship_pending else None,
            "files_changed": ctx.get("files_changed") or [],
            "updated_at": doc.get("updated_at"),
        },
    }


@router.post("/{loop_id}/confirm")
async def confirm_loop(loop_id: str, body: ConfirmBody,
                       authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    # Iter 212m-144 — cross-worker rehydration. With multiple uvicorn
    # workers in PROD, the start() request may have created the engine
    # on worker A while confirm() lands on worker B — `lookup()` would
    # return None even though Mongo has the persisted session. Try
    # rehydration before 404'ing.
    engine = await eng.lookup_or_rehydrate(get_db(), loop_id)
    if engine is None:
        raise HTTPException(404, "Loop not found or already finished")
    if engine.user_id != user["user_id"]:
        # SEC-004 fix (2026-08-19): uniform 404 for both "doesn't exist"
        # and "exists but isn't yours" — a 403 here would let a caller
        # enumerate valid loop IDs belonging to other users.
        raise HTTPException(404, "Loop not found")
    await engine.confirm(body.approved, body.feedback or "")
    return {
        "loop_id": loop_id,
        "state":   engine.state.value,
        "phase":   engine.phase,
    }


@router.post("/{loop_id}/confirm-ship")
async def confirm_ship_endpoint(loop_id: str, body: ConfirmBody,
                                authorization: Optional[str] = Header(None)) -> dict:
    """Iter 212m-111 — Manual Ship gate. The engine pauses at
    PAUSED_FOR_USER/phase=ship with data.kind='awaiting_ship' once
    Execute/Verify/Scan are clean. The frontend then renders the
    "Ship to GitHub" button; clicking it POSTs here with
    approved=true and the engine runs the actual GitHub commit.
    `approved=false` cancels the ship (loop → ABORTED, nothing
    pushed). Founder spec: NO auto-ship — always manual."""
    user = await current_dev(authorization)
    # Iter 212m-144 — cross-worker rehydration (same reason as confirm).
    engine = await eng.lookup_or_rehydrate(get_db(), loop_id)
    if engine is None:
        raise HTTPException(404, "Loop not found or already finished")
    if engine.user_id != user["user_id"]:
        # SEC-004 fix (2026-08-19): uniform 404 for both "doesn't exist"
        # and "exists but isn't yours" — a 403 here would let a caller
        # enumerate valid loop IDs belonging to other users.
        raise HTTPException(404, "Loop not found")
    # Iter 212m-177 — P0-1 idempotency: if this loop already committed,
    # return the existing commit instead of 409/no-op (double-click or
    # split-brain second worker).
    _doc = await get_db().loop_sessions.find_one(
        {"loop_id": loop_id}, {"_id": 0, "context.commit": 1, "state": 1})
    _existing = ((_doc or {}).get("context") or {}).get("commit") or {}
    if _existing.get("sha"):
        return {
            "loop_id": loop_id, "approved": True, "state": "completed",
            "already_shipped": True, "commit": _existing,
        }
    # Iter 212m-176 — validate state HERE. confirm_ship() raises
    # ValueError inside the background task where it is silently
    # swallowed (PROD symptom: 200 approved=true but no commit).
    if engine.state != eng.LoopState.PAUSED_FOR_USER or engine.phase != "ship":
        raise HTTPException(
            409,
            f"Loop is not awaiting ship confirmation "
            f"(state={engine.state.value}, phase={engine.phase}).",
        )
    try:
        # Run as a background task so the HTTP response doesn't block
        # on the GitHub commit (which can take 3-10s). The SSE stream
        # already delivers the COMPLETED / FAILED event to the UI.
        import asyncio as _asyncio
        _asyncio.create_task(engine.confirm_ship(body.approved))
    except ValueError as e:
        raise HTTPException(409, str(e))
    return {
        "loop_id":  loop_id,
        "approved": body.approved,
        "state":    engine.state.value,
        "phase":    engine.phase,
    }


@router.post("/{loop_id}/approve-ship")
async def approve_ship_endpoint(loop_id: str,
                                authorization: Optional[str] = Header(None)) -> dict:
    """Iter 332 — Dedicated approve endpoint for the SHIP human-review
    gate (test files touched). Thin alias over confirm-ship with
    approved=True so the UI's "Approve & Ship" button has a stable,
    self-describing route. Moves PAUSED_FOR_USER/ship → SHIPPING."""
    return await confirm_ship_endpoint(
        loop_id, ConfirmBody(approved=True), authorization)


@router.post("/{loop_id}/pause-response")
async def pause_response(loop_id: str, body: PauseResponseBody,
                         authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    # Iter 212m-144 — cross-worker rehydration.
    engine = await eng.lookup_or_rehydrate(get_db(), loop_id)
    if engine is None:
        # Feb 2026 · Terminal-state retry guard (persisted path).
        # `lookup_or_rehydrate` refuses to rehydrate terminal loops
        # (FAILED / COMPLETED / ABORTED) — they get None here. A stale
        # UI POSTing retry/skip to such a loop would then have received
        # a misleading 404 "Loop not found". The founder-directed
        # contract is that terminal loops must surface as 409
        # `loop_terminal` so the frontend can render a "Start a fresh
        # loop" message instead of "not found". Check the persisted
        # session doc directly before falling through to 404.
        if body.action in ("retry", "skip"):
            _doc = None
            try:
                _doc = await eng.load_session(get_db(), loop_id)
            except Exception:                                # noqa: BLE001
                _doc = None
            _dstate = (_doc or {}).get("state")
            _duser = (_doc or {}).get("user_id")
            _TERMINAL_VALUES = {
                eng.LoopState.FAILED.value,
                eng.LoopState.COMPLETED.value,
                eng.LoopState.ABORTED.value,
            }
            if _doc and _dstate in _TERMINAL_VALUES:
                # Ownership check first — never leak a terminal state
                # to a non-owner.
                if _duser and _duser != user["user_id"]:
                    raise HTTPException(404, "Loop not found")
                raise HTTPException(
                    409,
                    {"error": "loop_terminal",
                     "message": (
                         f"Loop is in terminal state {_dstate}. "
                         f"Start a fresh loop instead of retrying."
                     ),
                     "state": _dstate,
                     "phase": (_doc or {}).get("phase") or ""},
                )
        raise HTTPException(404, "Loop not found")
    if engine.user_id != user["user_id"]:
        # SEC-004 fix (2026-08-19): uniform 404 for both "doesn't exist"
        # and "exists but isn't yours" — a 403 here would let a caller
        # enumerate valid loop IDs belonging to other users.
        raise HTTPException(404, "Loop not found")
    # Feb 2026 · Terminal-state retry guard — founder-directed. Once
    # a loop is in a terminal state (FAILED / COMPLETED / ABORTED),
    # pause_response(retry|skip) must NOT resurrect it. Specifically
    # the verify phase now hard-fails at MAX_SELF_HEALS instead of
    # pausing; without this guard, a stale UI still holding the
    # PAUSED_FOR_USER snapshot could POST retry and silently bypass
    # confirm()'s AWAITING_CONFIRMATION guard (the code below sets
    # state=AWAITING_CONFIRMATION unconditionally before calling
    # confirm()).
    if (body.action in ("retry", "skip")
            and engine.state in {eng.LoopState.FAILED,
                                 eng.LoopState.COMPLETED,
                                 eng.LoopState.ABORTED}):
        raise HTTPException(
            409,
            {"error": "loop_terminal",
             "message": (
                 f"Loop is in terminal state {engine.state.value}. "
                 f"Start a fresh loop instead of retrying."
             ),
             "state": engine.state.value,
             "phase": engine.phase},
        )
    if body.action == "abort":
        await engine.cancel()
    elif (body.action == "skip"
          and engine.state == eng.LoopState.PAUSED_FOR_USER
          and engine.phase == "ship"):
        # Iter 332 — skipping at a SHIP gate must NOT resume the
        # pipeline (that re-runs EXECUTE and re-hits the same gate →
        # infinite loop). Terminate gracefully instead.
        await engine.skip_at_ship()
    elif body.action in ("retry", "skip"):
        # Phase C implements true retry/skip semantics; Phase B simply
        # resumes the pipeline from the next phase.
        # Iter 212m-176 — confirm() guards on AWAITING_CONFIRMATION and
        # raised ValueError when we pre-set EXECUTING (every retry/skip
        # 499'd in PROD). Set the state confirm() expects instead.
        #
        # Feb 2026 · Retry-hard-cap + genuinely-different feedback —
        # founder report: "'try a different approach' should generate
        # a genuinely different diff, not repeat the identical failed
        # attempt". When the loop is paused because the independent
        # verifier rejected the diff (context.independent_verifier
        # verdict == 'no'), we:
        #   (1) Count retries in `verifier_retry_count`. After 3 total
        #       verifier-rejection retries we fail cleanly instead of
        #       looping forever (founder-directed hard cap).
        #   (2) Inject the verifier's rejection reason into the
        #       `feedback` string so the next EXECUTE pass sees WHY
        #       the previous diff was rejected. Combined with the
        #       per-file attempt history in _do_verify's self-heal
        #       (loop_engine.py), this ensures the retry doesn't
        #       re-emit the same failing diff.
        if body.action == "retry":
            ver_ctx = engine.context.get("independent_verifier") or {}
            if ver_ctx.get("verdict") == "no":
                current = int(engine.context.get("verifier_retry_count", 0)) + 1
                engine.context["verifier_retry_count"] = current
                MAX_VERIFIER_RETRIES = 3
                if current > MAX_VERIFIER_RETRIES:
                    raise HTTPException(
                        429,
                        {"error": "verifier_retry_cap_exceeded",
                         "message": (
                             f"Independent verifier has rejected this "
                             f"loop's diff {current - 1} times. Refusing "
                             f"a {current}th retry — the approach isn't "
                             f"converging. Cancel and start a fresh loop "
                             f"with a narrower brief."
                         ),
                         "verifier_retry_count": current - 1,
                         "max_verifier_retries": MAX_VERIFIER_RETRIES,
                         "verifier_reason": ver_ctx.get("reason", "")},
                    )
                # Pass the verifier reason into the executor so it
                # can produce a genuinely different approach.
                _reason = (ver_ctx.get("reason") or "")[:600]
                engine.state = eng.LoopState.AWAITING_CONFIRMATION
                await engine.confirm(
                    True,
                    feedback=(f"resume:retry "
                              f"[verifier_retry {current}/{MAX_VERIFIER_RETRIES}] "
                              f"prev_reject_reason={_reason}"),
                )
                return {
                    "loop_id": loop_id,
                    "state":   engine.state.value,
                    "phase":   engine.phase,
                    "verifier_retry_count": current,
                    "max_verifier_retries": MAX_VERIFIER_RETRIES,
                }
            # Feb 2026 · Verify-phase retry hard-cap — founder report:
            # loop stuck in an infinite verify-fail cycle. Trace:
            #   1. execute → verify (2 self-heal rounds fail)
            #   2. paused_for_user (verify) → founder hits "retry"
            #   3. loop resumes from EXECUTE → re-runs SAME plan
            #   4. same lint/type errors → verify fails again
            #   5. paused again → GOTO 2. Forever.
            # We now cap outer verify retries at 3 total, mirroring the
            # verifier_retry_count pattern above. On each retry we also
            # inject the failing files + top errors into the feedback
            # string so the executor gets a materially different context
            # (which combined with loop_engine.py's per-file
            # per_file_attempt_history makes each round diverge).
            if engine.phase == "verify":
                current = int(engine.context.get("verify_retry_count", 0)) + 1
                engine.context["verify_retry_count"] = current
                MAX_VERIFY_RETRIES = 3
                if current > MAX_VERIFY_RETRIES:
                    raise HTTPException(
                        429,
                        {"error": "verify_retry_cap_exceeded",
                         "message": (
                             f"Verify has failed on {current - 1} outer "
                             f"retries (each with {2} self-heal rounds). "
                             f"Refusing a {current}th attempt — the plan "
                             f"isn't converging. Cancel this loop, revise "
                             f"the brief with concrete file/API guidance, "
                             f"and start fresh."
                         ),
                         "verify_retry_count": current - 1,
                         "max_verify_retries": MAX_VERIFY_RETRIES},
                    )
                # Pull the failing files + top errors from context set
                # by _do_verify when the pause was emitted, so the
                # feedback carries concrete signal, not a bare
                # "resume:retry".
                _failed = (engine.context.get("verify_failed_files") or [])[:6]
                _errs = (engine.context.get("verify_last_errors") or [])[:5]
                _err_str = " | ".join(str(e)[:120] for e in _errs)
                engine.state = eng.LoopState.AWAITING_CONFIRMATION
                await engine.confirm(
                    True,
                    feedback=(
                        f"resume:retry "
                        f"[verify_retry {current}/{MAX_VERIFY_RETRIES}] "
                        f"failed_files={_failed} "
                        f"prev_errors={_err_str}"
                    ),
                )
                return {
                    "loop_id": loop_id,
                    "state":   engine.state.value,
                    "phase":   engine.phase,
                    "verify_retry_count": current,
                    "max_verify_retries": MAX_VERIFY_RETRIES,
                }
        engine.state = eng.LoopState.AWAITING_CONFIRMATION
        await engine.confirm(True, feedback=f"resume:{body.action}")
    return {
        "loop_id": loop_id,
        "state":   engine.state.value,
        "phase":   engine.phase,
    }


@router.post("/{loop_id}/submit-files")
async def submit_files(loop_id: str, body: SubmitFilesBody,
                       authorization: Optional[str] = Header(None)) -> dict:
    """Register files (path+content) that the engine's VERIFY phase
    should lint + self-heal.  Called by the chat orchestrator or the
    front-end after Step 2 finishes writing."""
    user = await current_dev(authorization)
    # Iter 212m-144 — cross-worker rehydration.
    engine = await eng.lookup_or_rehydrate(get_db(), loop_id)
    if engine is None:
        raise HTTPException(404, "Loop not found")
    if engine.user_id != user["user_id"]:
        # SEC-004 fix (2026-08-19): uniform 404 for both "doesn't exist"
        # and "exists but isn't yours" — a 403 here would let a caller
        # enumerate valid loop IDs belonging to other users.
        raise HTTPException(404, "Loop not found")
    await engine.submit_files(body.files)
    return {
        "loop_id":   loop_id,
        "file_count": len(engine.context.get("submitted_files") or []),
    }


@router.get("/{loop_id}/status")
async def loop_status(loop_id: str,
                      authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "DB unavailable")
    doc = await eng.load_session(db, loop_id)
    if not doc:
        raise HTTPException(404, "Loop not found")
    if doc.get("user_id") != user["user_id"]:
        raise HTTPException(404, "Loop not found")
    # Build Prompt v4 · Phase C (D4) — the ONE sanctioned additive
    # response field. Computed HERE in routers/loop.py (not a protected
    # file — a smaller-footprint choice than touching loop_engine.py,
    # logged per G5) using the exact same formula
    # sweep_expired_awaiting_confirmations() already uses for its own
    # cutoff (updated_at + AWAITING_CONFIRM_MAX_S). Only meaningful
    # while the loop is actually waiting on the user; omitted otherwise.
    if doc.get("state") in (eng.LoopState.AWAITING_CONFIRMATION.value,
                             eng.LoopState.PAUSED_FOR_USER.value):
        updated_at = doc.get("updated_at")
        if isinstance(updated_at, datetime):
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            expires_dt = updated_at + timedelta(seconds=eng.AWAITING_CONFIRM_MAX_S)
            doc["expires_at"] = expires_dt.isoformat()
    # Phase C rollout flag — same pattern as Phase A/B (default OFF,
    # allowlist test_admin_001). Gates the new countdown + Expired-card
    # UI so nothing changes for anyone else until the founder reviews.
    doc["workcard_enabled"] = await is_enabled("workcard_loop_receipts", user_id=user["user_id"])
    # Wave 2 — PR status chip (2026-09-08). `dispatch_pull_request_webhook`
    # writes the LIVE PR state ("open"/"merged"/"closed") to
    # `loop_outcomes.pr_status`, keyed by `ship_branch` — a different
    # collection than `loop_sessions`, so it was never surfaced to the
    # frontend poll before. Additive-only field, same pattern as the
    # `expires_at` field above (Build Prompt v4 · Phase C D4) — omitted
    # when this loop never went through the ship_via_pr path.
    pr_branch = ((doc.get("context") or {}).get("commit") or {}).get("pr_branch")
    if pr_branch:
        outcome = await db.loop_outcomes.find_one(
            {"ship_branch": pr_branch}, {"_id": 0, "pr_status": 1},
        )
        doc["pr_status"] = (outcome or {}).get("pr_status") or "open"
    # 2026-09-26 P0 — `context.ship_pending.token` is a LIVE GitHub App
    # installation access token (real write access to the connected
    # repo), minted server-side purely so `confirm_ship()` can perform
    # the actual commit later in this same process. It has no reason to
    # ever leave the server — the frontend only needs to know a ship is
    # pending, not the credential that will perform it. Strip it here,
    # at the API boundary, on every poll; `doc` is an in-memory dict
    # from `load_session()` so this never touches what's persisted in
    # Mongo or what `confirm_ship()` reads from `self.context` server-side.
    _sp = (doc.get("context") or {}).get("ship_pending")
    if isinstance(_sp, dict) and "token" in _sp:
        _sp.pop("token", None)
    return doc


@router.get("/{loop_id}/stream")
async def loop_stream(loop_id: str,
                      request: Request,
                      authorization: Optional[str] = Header(None),
                      last_event_id: Optional[str] = Header(
                          None, alias="Last-Event-ID",
                      )):
    user = await current_dev(authorization)
    engine = eng.lookup(loop_id)
    if engine is not None and engine.user_id != user["user_id"]:
        raise HTTPException(404, "Loop not found")
    if engine is None:
        # Iter 212m-177 — P1-7: the loop may be running on ANOTHER
        # worker (multi-worker PROD). Don't 404 — fall back to replaying
        # `last_event` from Mongo, which _emit() persists on every event.
        _doc = await get_db().loop_sessions.find_one(
            {"loop_id": loop_id}, {"_id": 0, "user_id": 1, "state": 1})
        if not _doc:
            raise HTTPException(404, "Loop not found")
        if _doc.get("user_id") != user["user_id"]:
            raise HTTPException(404, "Loop not found")

    _TERMINAL = {"completed", "failed", "aborted"}
    # See module-level STREAM_MAX_S (Iter 282, Release It! Governor).
    _STREAM_MAX_S = STREAM_MAX_S

    # Iter 309 · Batch-2 Item 6 — parse Last-Event-ID for replay.
    # `last_event_id` is the FastAPI-parsed header (browsers set it
    # automatically on reconnect); a query-string fallback is also
    # honored for hand-crafted curl reconnect testing.
    from services import sse_replay_buffer as _sse_buf
    lei_hdr = last_event_id or request.query_params.get("last_event_id") or ""
    replay_after_seq = _sse_buf.parse_last_event_id(lei_hdr, loop_id)

    async def gen():
        db = get_db()
        sent_sig = None
        _stream_started = time.monotonic()
        # Iter 309 · Batch-2 Item 6 — set the browser reconnect
        # backoff on OUR terms (default varies by browser; Chrome
        # is 3s but Safari can be as short as 0ms which hammers
        # the server on cell-network blips).
        yield f"retry: {_sse_buf.BROWSER_RECONNECT_MS}\n\n"

        # Iter 309 · Batch-2 Item 6 — replay buffered events with
        # seq > Last-Event-ID before attaching to the live queue.
        # Zero events replayed when the client is a fresh subscriber
        # (Last-Event-ID absent → replay_after_seq = -1 → replay
        # everything the buffer has, which for a new loop is empty
        # or just the initial PLANNING event — cheap).
        for _seq, _ev in _sse_buf.replay_after(loop_id, replay_after_seq):
            _sig = (_ev.get("ts"), _ev.get("state"),
                    _ev.get("phase"), _ev.get("message"))
            sent_sig = _sig
            _ev_id = f"{loop_id}:{_seq}"
            yield f"id: {_ev_id}\ndata: {json.dumps(_ev)}\n\n"
        try:
            while True:
                if time.monotonic() - _stream_started > _STREAM_MAX_S:
                    _cap_min = _STREAM_MAX_S // 60
                    # Use a distinct state — NOT "aborted" — so the
                    # frontend's onTerminal handler (which triggers on
                    # completed/failed/aborted) does NOT fire and lie
                    # to the user that the loop finished. The loop's
                    # actual engine task keeps running in the background;
                    # this cap only disconnects THIS SSE client. User
                    # can reconnect via GET /loop/{id}/stream and the
                    # ring buffer will replay everything they missed.
                    terminal_ev = {
                        "state":   "stream_capped",
                        "phase":   "?",
                        "message": (
                            f"SSE stream capped at {_cap_min} min — the "
                            "loop is still running on the backend. "
                            "Reconnect to /loop/{id}/stream to keep "
                            "watching."
                        ),
                        "ts": time.time(),
                    }
                    # Cap-notice does NOT get a stable id — it's a
                    # transport signal, not a loop event; if the
                    # client reconnects it will replay from the
                    # last REAL event's Last-Event-ID.
                    yield f"data: {json.dumps(terminal_ev)}\n\n"
                    break
                ev = None
                if engine is not None:
                    try:
                        ev = await asyncio.wait_for(engine.queue.get(), 5.0)
                    except asyncio.TimeoutError:
                        ev = None
                else:
                    await asyncio.sleep(2.0)
                if ev is not None:
                    sent_sig = (ev.get("ts"), ev.get("state"),
                                ev.get("phase"), ev.get("message"))
                    # Iter 309 · Batch-2 Item 6 (bug_verify_315 fix) —
                    # the buffer is recorded by LoopEngine._emit at the
                    # PRODUCER side, not here.  Find the seq that
                    # _emit already assigned to this event so we can
                    # emit the matching `id:` line.
                    _ev_id = None
                    for _s, _bev in reversed(list(
                            _sse_buf._BUFFERS.get(loop_id, _sse_buf._LoopBuf()).events)):
                        if _bev is ev:
                            _ev_id = f"{loop_id}:{_s}"
                            break
                    if _ev_id:
                        yield f"id: {_ev_id}\ndata: {json.dumps(ev)}\n\n"
                    else:
                        yield f"data: {json.dumps(ev)}\n\n"
                    if engine.state in {eng.LoopState.COMPLETED,
                                        eng.LoopState.FAILED,
                                        eng.LoopState.ABORTED}:
                        break
                    continue
                # No local event — sync from Mongo. Catches BOTH the
                # engine-on-another-worker case AND a stale local engine
                # whose pipeline continued elsewhere after a rehydrated
                # confirm (the mobile "ship button never appeared" bug).
                doc = await db.loop_sessions.find_one(
                    {"loop_id": loop_id},
                    {"_id": 0, "last_event": 1, "state": 1,
                     "rollback_status": 1})
                if not doc:
                    break
                mev = doc.get("last_event") or {}
                sig = (mev.get("ts"), mev.get("state"),
                       mev.get("phase"), mev.get("message"))
                if mev and sig != sent_sig:
                    sent_sig = sig
                    # Producer-side record for cross-worker case: if
                    # engine is on ANOTHER worker, this worker never
                    # emits so _emit's record didn't fire here.  Add
                    # to local buffer for consistency.
                    _seq, _ev_id = _sse_buf.record(loop_id, mev)
                    yield f"id: {_ev_id}\ndata: {json.dumps(mev)}\n\n"
                else:
                    yield ": keepalive\n\n"
                if (doc.get("state") or "").lower() in _TERMINAL:
                    # Iter 330 — hold stream open ONLY while a rollback
                    # is in flight. Rollback emits reach this poll via
                    # `services.loop_rollback._emit_rollback_event`
                    # writing `last_event` on the same session doc.
                    # Once rollback reaches done/failed OR never
                    # started, break normally — original behaviour.
                    # STREAM_MAX_S hard cap remains as belt-and-braces
                    # so a caller who opens the stream and never fires
                    # the /rollback POST cannot leak past ~20 min.
                    _rb = str(doc.get("rollback_status") or "").lower()
                    if _rb in ("queued", "running"):
                        continue
                    break
        finally:
            # Iter 309 · Batch-2 Item 6 (bug_verify_315 fix) — do NOT
            # deregister the engine on client disconnect. The engine
            # may still be running; tying its lifecycle to a single
            # SSE client's TCP session breaks reconnect (the next
            # `open` would find engine=None → Mongo fallback → miss
            # intermediate gap events). Engines self-deregister on
            # terminal transitions inside `_do_ship` / `_fail`.
            pass

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{loop_id}/cancel")
async def cancel_loop(loop_id: str,
                      authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    # Iter 212m-144 — try local lookup first for liveness, then
    # rehydrate from Mongo so cancel works cross-worker.
    engine = eng.lookup(loop_id)
    if engine is None:
        engine = await eng.lookup_or_rehydrate(get_db(), loop_id)
    if engine is None:
        # Iter 212m-145 — Fallback path for loops that are neither
        # live in _LIVE nor rehydratable (state already FAILED/ABORTED
        # or unknown). Without this, the `loop_locks` collection still
        # holds a stale lock entry from the original run and the user
        # gets "loop_already_running" forever on the next /start.
        #
        # ROOT FIX: persist `state=aborted` to `loop_sessions` AND
        # release the lock + record a no-op failure in the safety
        # circuit so retries work immediately.
        db = get_db()
        if db is not None:
            doc = await eng.load_session(db, loop_id)
            if doc and doc.get("user_id") == user["user_id"]:
                # 2026-11-12 — SECURITY AUDIT FINDING (P1, execution
                # integrity): this write used to be unconditional — if
                # the loop had ACTUALLY already reached a terminal
                # state (completed/failed/expired) in the brief window
                # between the user's /cancel click and this fallback
                # landing (e.g. the pipeline finished naturally right
                # as the user hit cancel), a late abort here would
                # silently overwrite a real COMPLETED result with
                # "aborted" — the user would see "Loop cancelled" for
                # a run that had actually succeeded. The write is now
                # a conditional update gated on the CURRENT state
                # still being non-terminal; a loop that already
                # finished is left exactly as it finished, and this
                # endpoint reports that real terminal state back
                # instead of claiming "aborted" for a run it didn't
                # actually touch.
                from datetime import datetime, timezone
                terminal_dt = datetime.now(timezone.utc)
                terminal_ts = terminal_dt.isoformat()
                _TERMINAL_STATES = ("completed", "failed", "aborted", "expired")
                abort_result = await db.loop_sessions.update_one(
                    {"loop_id": loop_id, "state": {"$nin": list(_TERMINAL_STATES)}},
                    {"$set": {"state": "aborted",
                              "phase": doc.get("phase") or "?",
                              # 2026-08-27 — TTL fix: real BSON Date
                              # (was `.isoformat()` string — the
                              # `loop_sessions.updated_at` TTL index
                              # never expired rows written on this
                              # fallback path).
                              "updated_at": terminal_dt,
                              "last_event": {
                                  "state":   "aborted",
                                  "phase":   doc.get("phase") or "?",
                                  "message": "Loop cancelled by user "
                                             "(no live engine — "
                                             "cleaned up via fallback).",
                                  "ts":      terminal_ts,
                              }}},
                )
                if abort_result.matched_count == 0:
                    # Already terminal (completed/failed/aborted/
                    # expired) before we got here — nothing to abort.
                    # Still safe/idempotent to make sure no stale lock
                    # is left behind, but report the REAL state, not a
                    # false "aborted".
                    try:
                        from services.loop_safety import release_loop_lock
                        proj_key = doc.get("project_id") or "_no_project"
                        await release_loop_lock(
                            db, proj_key, doc.get("user_id") or user["user_id"],
                            loop_id,
                        )
                    except Exception as e:                          # noqa: BLE001
                        logger.debug(
                            "loop %s — fallback release_loop_lock (already-terminal) failed: %r",
                            loop_id, e,
                        )
                    return {"loop_id": loop_id, "state": doc.get("state"),
                            "already_terminal": True, "lock_released": True}
                # Also drop an event row into `loop_events` so any
                # /stream consumer polling the log picks up the terminal
                # marker on its next tick.
                try:
                    await db.loop_events.insert_one({
                        "loop_id":  loop_id,
                        "state":    "aborted",
                        "phase":    doc.get("phase") or "?",
                        "message":  "Loop cancelled by user "
                                    "(no live engine — cleaned up via "
                                    "fallback).",
                        "step":     None,
                        "data":     {"origin": "cancel_fallback"},
                        "created_at": terminal_dt,
                    })
                except Exception as e:                        # noqa: BLE001
                    logger.debug(
                        "loop %s — fallback loop_events insert failed: %r",
                        loop_id, e,
                    )
                # Free the concurrent-loop lock so the project isn't
                # held captive by a ghost loop. Pulls owner out of the
                # persisted doc — _no_project for legacy / no-project
                # runs.
                try:
                    from services.loop_safety import release_loop_lock
                    proj_key = doc.get("project_id") or "_no_project"
                    await release_loop_lock(
                        db, proj_key, doc.get("user_id") or user["user_id"],
                        loop_id,
                    )
                except Exception as e:                          # noqa: BLE001
                    logger.debug(
                        "loop %s — fallback release_loop_lock failed: %r",
                        loop_id, e,
                    )
                return {"loop_id": loop_id, "state": "aborted",
                        "lock_released": True,
                        "terminal_event_written": True}
        raise HTTPException(404, "Loop not found")
    if engine.user_id != user["user_id"]:
        # SEC-004 fix (2026-08-19): uniform 404 for both "doesn't exist"
        # and "exists but isn't yours" — a 403 here would let a caller
        # enumerate valid loop IDs belonging to other users.
        raise HTTPException(404, "Loop not found")
    await engine.cancel()
    # Iter 279 — belt-and-suspenders lock + state force-release.
    # `engine.cancel()` above ALREADY does `_persist_session(ABORTED)`
    # + `release_loop_lock()`, but the pipeline task's own finally
    # block (Parliament call unwinding via CancelledError) can race
    # and re-persist an interim state or re-acquire the lock. Doing
    # a second write here — AFTER cancel() returns — guarantees a
    # clean terminal DB state before the HTTP response returns to the
    # user, so an immediately-following /loop/start acquire_loop_lock
    # succeeds.
    try:
        db2 = get_db()
        if db2 is not None:
            from datetime import datetime, timezone
            ts_dt = datetime.now(timezone.utc)
            ts = ts_dt.isoformat()
            await db2.loop_sessions.update_one(
                {"loop_id": loop_id},
                {"$set": {"state": "aborted",
                          # 2026-08-27 — TTL fix: real BSON Date (was
                          # `.isoformat()` string — the
                          # `loop_sessions.updated_at` TTL index (365d)
                          # never expired rows written on this
                          # belt-and-suspenders cancel path).
                          "updated_at": ts_dt,
                          "last_event": {
                              "state":   "aborted",
                              "phase":   engine.phase or "?",
                              "message": "Loop cancelled by user.",
                              "ts":      ts,
                          }}},
            )
            await db2.loop_locks.delete_many({
                "project_id": engine.project_id or "_no_project",
                "user_id":    user["user_id"],
                "loop_id":    loop_id,
            })
    except Exception as e:                                # noqa: BLE001
        logger.debug("iter279 force-clean after cancel failed: %r", e)
    return {"loop_id": loop_id, "state": engine.state.value,
            "lock_force_released": True}


# ── Iter 212m-146 — Force-release loop lock (safety hatch) ───────────
#
# A loop lock can theoretically be held even after `cancel()` /
# `/cancel` fallback / Iter 212m-145 auto-sweep all fail (e.g. Mongo
# write contention during the cancel write, multi-worker race, etc.).
# This endpoint is the founder-grade escape hatch: it deletes the
# lock for (project_id, caller's user_id) AND marks any session row
# with that loop_id as aborted. Founder-only to prevent accidental
# user abuse — but founders can use it on their own projects.
class ForceReleaseBody(BaseModel):
    project_id: str = Field(..., min_length=1, max_length=128)


@router.post("/force-release-lock")
async def force_release_lock(
    body: ForceReleaseBody,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Founder-gated. Forcibly delete the loop_lock entry for the
    caller's (project_id, user_id) and mark any associated session
    row as aborted. Returns the deleted lock's `loop_id` (if any) so
    the caller has audit trail."""
    user = await current_dev(authorization)
    if not (user.get("is_admin")
            or user.get("is_unlimited")
            or (user.get("tier") or "").lower() == "founder"):
        raise HTTPException(403, "founder access required")
    db = get_db()
    if db is None:
        raise HTTPException(503, "DB unavailable")
    existing = await db.loop_locks.find_one(
        {"project_id": body.project_id, "user_id": user["user_id"]},
        {"_id": 0},
    )
    if not existing:
        return {"ok": True, "released_loop_id": None,
                "message": "no lock held"}
    deleted_loop_id = existing.get("loop_id")
    await db.loop_locks.delete_one(
        {"project_id": body.project_id, "user_id": user["user_id"]},
    )
    if deleted_loop_id:
        try:
            await db.loop_sessions.update_one(
                {"loop_id": deleted_loop_id},
                {"$set": {"state": "aborted"}},
            )
        except Exception as e:                                # noqa: BLE001
            logger.debug(
                "force-release: session state update failed: %r", e,
            )
    logger.info(
        "[loop_safety] founder %s force-released lock for project %s "
        "(was loop_id=%s)",
        user.get("user_id"), body.project_id, deleted_loop_id,
    )
    return {"ok": True, "released_loop_id": deleted_loop_id}


# ── Iter 329 · Deploy 3-A — Loop Rollback ───────────────────────────
#
# Give loop-mode a REAL, non-force-push, history-preserving revert of
# the shipped commit. Pre-Iter-329 the ShipConfirmModal's Rollback
# button called `/cto/tasks/{task_id}/rollback` — but loop mode never
# creates cto_tasks rows, so `taskId` stayed null and the button
# silently did nothing for every loop-mode ship. This endpoint fixes
# that by operating directly off `loop_sessions.context.commit`.
#
# Contract:
#   • Only the loop's owner may roll back.
#   • Loop must be in COMPLETED state with a `context.commit.full_sha`.
#   • Client must echo `confirm="ROLLBACK"` — same double-safety as
#     the legacy `/cto/tasks/{id}/rollback` endpoint.
#   • Persistence: writes `rollback_status="queued"|"running"|"done"
#     |"failed"`, `rollback_sha`, `rollback_html_url`, `rollback_error`,
#     `rollback_started_at`, `rollback_completed_at`, `rollback_steps[]`
#     onto the `loop_sessions` doc so the LiveFeed can poll it.
#   • Uses `services.loop_rollback.run_rollback` (background task) →
#     reuses `github_api_writer.revert_commit` — same workhorse
#     `_run_rollback_via_api` uses for cto_tasks path. Zero divergence.

class LoopRollbackBody(BaseModel):
    """Client must echo 'ROLLBACK' to confirm intent server-side too."""
    confirm: str = Field(..., min_length=8, max_length=16)
    # T2/R10 fix (2026-08-30) — retry path for a previous rollback that
    # failed with an UNCONFIRMED candidate revert commit (verify_branch_head
    # timed out, GitHub might already have the commit). Retrying without
    # this flag is refused (avoids a duplicate revert); the user must
    # check the candidate SHA on GitHub first, then explicitly force.
    force: bool = False
    # R1a gap#4 (2026-08-30) — the ship branch's head has moved since
    # the fix landed. A first call with drift present is BLOCKED
    # (returns rollback_status="drift_detected", no revert/delete
    # attempted). The caller must resend with acknowledge_drift=true to
    # proceed anyway, after reviewing the drift detail shown to them.
    acknowledge_drift: bool = False


@router.post("/{loop_id}/rollback")
async def rollback_loop(
    loop_id: str,
    body: LoopRollbackBody,
    bg: BackgroundTasks,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Iter 329 · revert a loop's shipped GitHub commit via a NEW
    revert commit on the branch. Non-force-push, history preserved.

    Returns {ok, loop_id, rollback_status, commit_sha}. Progress is
    persisted on the `loop_sessions` doc for polling."""
    user = await current_dev(authorization)
    if (body.confirm or "").strip().upper() != "ROLLBACK":
        raise HTTPException(400, "Must confirm with 'ROLLBACK'")

    db = get_db()
    if db is None:
        raise HTTPException(503, "DB unavailable")

    sess = await db.loop_sessions.find_one(
        {"loop_id": loop_id, "user_id": user["user_id"]},
    )
    if not sess:
        raise HTTPException(404, "Loop not found")

    # A commit can be on the branch even when a later step failed, so any
    # finished run with a commit can be rolled back. Running ones cannot.
    state = sess.get("state")
    if state not in ("completed", "failed", "aborted"):
        raise HTTPException(
            400,
            f"Only finished runs can be rolled back (current: {state})",
        )
    commit = (sess.get("context") or {}).get("commit") or {}
    full_sha = commit.get("full_sha") or commit.get("sha")
    if not full_sha:
        raise HTTPException(400, "Loop has no shipped commit to revert")
    # R1a gap#4 (2026-08-30) — recorded once, right after this ship
    # landed. Absent on sessions shipped before this feature existed —
    # drift simply can't be checked for those (nothing to compare
    # against), so the check is skipped entirely, not blocked.
    expected_head_sha = commit.get("expected_branch_head_sha")
    # Idempotence — refuse if already rolled back or in flight.
    rb_status = sess.get("rollback_status")
    if sess.get("rollback_sha"):
        raise HTTPException(409, "Loop already rolled back")
    if rb_status in ("queued", "running"):
        raise HTTPException(409, "Rollback already in progress")
    if rb_status == "failed":
        # T2/R10 fix (2026-08-30) — a "failed" rollback may have left an
        # UNCONFIRMED candidate revert commit on GitHub (verify timed out,
        # not "confirmed nothing happened"). Retrying blindly risks a
        # duplicate revert. If there's no candidate at all (e.g. the PR
        # merge-state lookup itself errored, nothing was pushed), retry
        # is always safe. If there IS a candidate, require `force=true`
        # so the caller has to consciously acknowledge the duplicate risk
        # after checking GitHub themselves.
        candidate = sess.get("rollback_candidate_sha")
        if candidate and not body.force:
            raise HTTPException(
                409,
                f"Previous rollback could not be verified — a candidate revert "
                f"commit {candidate[:7]} may already be on GitHub. Check the "
                f"repo's commit history before retrying; resend with "
                f"force=true to retry anyway.",
            )

    project_id = sess.get("project_id")
    if not project_id:
        raise HTTPException(
            400, "Loop is not linked to a project — cannot resolve repo/PAT",
        )
    # Fetch project + PAT via the same path cto_tasks rollback uses so
    # we get identical scoping + encryption semantics.
    proj = await db.cto_projects.find_one(
        {"project_id": project_id, "user_id": user["user_id"]},
        {"_id": 0, "repo_index_summary": 0, "brain_text": 0,
         "repo_index_blocks": 0, "last_commit_diff": 0},
    )
    if not proj:
        raise HTTPException(404, "Parent project not found")

    # Reuse the cto_projects PAT decrypt helper so we don't create a
    # second key-derivation path (single source of truth for HKDF).
    # 2026-02-11 · Phase 3b (Bug 2 fix) — get_repo_token unifies PAT
    # + github_app auth paths so App-installed projects can rollback too.
    # 2026-06 PAT-removal — App-only, typed fail-closed errors.
    from services.pat_vault import get_repo_token_or_error
    user_token, _auth_err, _auth_detail = await get_repo_token_or_error(proj)
    if not user_token:
        raise HTTPException(
            403, f"GitHub App auth failed ({_auth_err}): {_auth_detail}",
        )

    # Rollback-gap fix (2026-08-28, hardened 2026-08-30 · T2/R10) — a
    # ship_via_pr commit landed on a throwaway branch, not `branch`. If
    # that PR never merged, there is nothing to revert on `branch` —
    # run_rollback's git-revert path would either no-op or error against
    # a commit not in its history. Check live PR state and close+delete
    # the branch instead when unmerged; an already-merged PR falls
    # through to the existing, unchanged revert-commit path below (same
    # as the always-on direct-commit ships) — but using the REAL landed
    # `merge_commit_sha`, not the stale pre-merge `full_sha`, so
    # squash/rebase merges revert the actual diff that landed.
    pr_url = commit.get("pr_url")
    pr_number = commit.get("pr_number")
    pr_branch = commit.get("pr_branch")
    if pr_url and pr_number:
        owner = proj.get("github_owner") or proj.get("owner")
        repo = proj.get("github_repo") or proj.get("repo")
        from services.loop_safety import get_pr_status, close_and_retract
        pr_status = await get_pr_status(owner=owner, repo=repo, pr_number=pr_number, token=user_token)

        # T2/R10 fix — "couldn't confirm" is NOT the same as "confirmed
        # unmerged". A network/API blip must never silently push toward
        # close+retract (which could wrongly close+delete-branch an
        # ALREADY-MERGED PR's ref) nor toward a stale revert. Report an
        # honest, retryable failure instead.
        if not pr_status.get("ok"):
            reason = "Could not verify the PR's live merge state (GitHub API error) — try again shortly."
            await db.loop_sessions.update_one(
                {"loop_id": loop_id},
                {"$set": {"rollback_status": "failed", "rollback_error": reason,
                          "rollback_completed_at": time.time()}},
            )
            try:
                from services.trust_surface_events import log_trust_event
                await log_trust_event(
                    db, "ship_rollback_failed", user_id=user["user_id"],
                    project_id=project_id, loop_id=loop_id, reason="pr_status_unconfirmed",
                )
            except Exception:                                 # noqa: BLE001
                pass
            return {
                "ok": False, "loop_id": loop_id, "rollback_status": "failed",
                "commit_sha": full_sha, "detail": reason,
            }

        if not pr_status.get("merged"):
            # R1a gap#4 (2026-08-30) — someone pushed to the auremcto/
            # ship branch itself since the fix landed. Auto-deleting it
            # now could destroy that push. Block until acknowledged.
            if expected_head_sha and not body.acknowledge_drift:
                from services.github_api_writer import check_branch_drift
                drift = await check_branch_drift(
                    owner=owner, repo=repo, branch=pr_branch,
                    expected_sha=expected_head_sha, token=user_token,
                )
                if drift["drifted"]:
                    await db.loop_sessions.update_one(
                        {"loop_id": loop_id},
                        {"$set": {
                            "rollback_status": "drift_detected",
                            "rollback_drift": {
                                "branch": pr_branch,
                                "expected": expected_head_sha,
                                "current": drift["current_sha"],
                            },
                        }},
                    )
                    try:
                        from services.trust_surface_events import log_trust_event
                        await log_trust_event(
                            db, "ship_rollback_drift_detected", user_id=user["user_id"],
                            project_id=project_id, loop_id=loop_id, branch=pr_branch,
                            expected=expected_head_sha, actual=drift["current_sha"],
                        )
                    except Exception:                         # noqa: BLE001
                        pass
                    return {
                        "ok": False, "loop_id": loop_id,
                        "rollback_status": "drift_detected", "commit_sha": full_sha,
                        "detail": (
                            f"Branch has changed since the fix was applied. "
                            f"Current: {(drift['current_sha'] or 'unknown')[:12]}. "
                            f"Expected: {expected_head_sha[:12]}. Review and roll "
                            f"back anyway by resending with acknowledge_drift=true, "
                            f"or cancel."
                        ),
                        "drift": {
                            "branch": pr_branch, "expected": expected_head_sha,
                            "current": drift["current_sha"],
                        },
                    }
            await db.loop_sessions.update_one(
                {"loop_id": loop_id},
                {"$set": {"rollback_status": "running",
                          "rollback_started_at": time.time(),
                          "rollback_commit_sha": full_sha}},
            )
            result = await close_and_retract(
                owner=owner, repo=repo, pr_number=pr_number,
                branch=pr_branch, token=user_token,
            )
            ok = bool(result.get("pr_closed")) and bool(result.get("branch_deleted"))
            await db.loop_sessions.update_one(
                {"loop_id": loop_id},
                {"$set": {
                    "rollback_status":       "done" if ok else "failed",
                    "rollback_completed_at": time.time(),
                    "rollback_error":        "; ".join(result.get("errors") or []) or None,
                }},
            )
            if not ok:
                try:
                    from services.trust_surface_events import log_trust_event
                    await log_trust_event(
                        db, "ship_rollback_failed", user_id=user["user_id"],
                        project_id=project_id, loop_id=loop_id, reason="close_and_retract_failed",
                    )
                except Exception:                             # noqa: BLE001
                    pass
            return {
                "ok":              ok,
                "loop_id":         loop_id,
                "rollback_status": "done" if ok else "failed",
                "commit_sha":      full_sha,
                "detail":          ("PR was never merged — closed the PR and deleted "
                                     "the ship branch instead of reverting a commit."),
            }
        # Merged — use the REAL landed sha (merge_commit_sha), which
        # correctly represents a squash/rebase-merged diff, not the
        # stale throwaway-branch sha captured at ship time.
        real_sha = pr_status.get("merge_commit_sha") or full_sha
        full_sha = real_sha
        # Fall through to the unchanged revert-commit path below.
        # (Merged-PR drift is out of scope this round — the real landed
        # sha is always re-fetched live above, which already avoids the
        # stale-throwaway-branch bug; base-branch drift beyond that is
        # a different, not-yet-requested check.)
    elif not pr_url:
        # R1a gap#4 (2026-08-30) — the always-on direct-commit path.
        # `branch` may have moved (another push landed) since this fix
        # shipped. A revert of `full_sha` still targets that SPECIFIC
        # commit's diff regardless of what's now HEAD (git revert is a
        # targeted operation, not a reset) — but the user must
        # consciously acknowledge the branch changed before we proceed
        # blind to it.
        if expected_head_sha and not body.acknowledge_drift:
            from services.github_api_writer import check_branch_drift
            base_owner = proj.get("github_owner") or proj.get("owner")
            base_repo = proj.get("github_repo") or proj.get("repo")
            base_branch = proj.get("branch") or "main"
            drift = await check_branch_drift(
                owner=base_owner, repo=base_repo, branch=base_branch,
                expected_sha=expected_head_sha, token=user_token,
            )
            if drift["drifted"]:
                await db.loop_sessions.update_one(
                    {"loop_id": loop_id},
                    {"$set": {
                        "rollback_status": "drift_detected",
                        "rollback_drift": {
                            "branch": base_branch,
                            "expected": expected_head_sha,
                            "current": drift["current_sha"],
                        },
                    }},
                )
                try:
                    from services.trust_surface_events import log_trust_event
                    await log_trust_event(
                        db, "ship_rollback_drift_detected", user_id=user["user_id"],
                        project_id=project_id, loop_id=loop_id, branch=base_branch,
                        expected=expected_head_sha, actual=drift["current_sha"],
                    )
                except Exception:                             # noqa: BLE001
                    pass
                return {
                    "ok": False, "loop_id": loop_id,
                    "rollback_status": "drift_detected", "commit_sha": full_sha,
                    "detail": (
                        f"Branch has changed since the fix was applied. "
                        f"Current: {(drift['current_sha'] or 'unknown')[:12]}. "
                        f"Expected: {expected_head_sha[:12]}. Review and roll "
                        f"back anyway by resending with acknowledge_drift=true, "
                        f"or cancel."
                    ),
                    "drift": {
                        "branch": base_branch, "expected": expected_head_sha,
                        "current": drift["current_sha"],
                    },
                }

    # Claim in one write: two requests can both pass the checks above, and
    # each queued job would push its own revert commit.
    claim = await db.loop_sessions.update_one(
        {"loop_id": loop_id, "rollback_status": {"$nin": ["queued", "running"]}},
        {"$set": {
            "rollback_status":     "queued",
            "rollback_started_at": time.time(),
            "rollback_commit_sha": full_sha,
        }},
    )
    if claim.modified_count == 0:
        raise HTTPException(409, "Rollback already in progress")

    from services.loop_rollback import run_rollback_bg
    bg.add_task(
        run_rollback_bg,
        db=db, loop_id=loop_id, project=proj,
        commit_sha=full_sha, user_token=user_token,
    )

    return {
        "ok":              True,
        "loop_id":         loop_id,
        "rollback_status": "queued",
        "commit_sha":      full_sha,
    }


# ── Iter 330 — Operation history for auto-collapsing UI ──────────────
#
# Frontend `OperationHistory` renders a stacked timeline of past ship/
# rollback ops per project. This endpoint returns up to `limit` recent
# terminal-state loop sessions, splitting each into 1-2 items:
#   • one "ship" item for the loop's terminal ship state
#   • one additional "rollback" item if `rollback_status` is set
#
# Sorted newest-first by `updated_at`. Query capped at `limit*2`
# candidate sessions since each may yield up to 2 items; we then
# truncate the flattened item list to exactly `limit`.
#
# Read-only. Auth: same `current_dev` pattern as every other
# /loop endpoint. Scoped to `user_id + project_id` so users cannot
# read another user's history.
@router.get("/history")
async def loop_history(
    project_id: str,
    limit: int = 20,
    authorization: Optional[str] = Header(None),
) -> dict:
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "DB unavailable")

    if not project_id or len(project_id) > 200:
        raise HTTPException(400, "project_id required")
    lim = max(1, min(int(limit or 20), 100))

    # Fetch up to lim*2 candidates — some produce 2 items, some 1.
    cursor = db.loop_sessions.find(
        {
            "user_id":    user["user_id"],
            "project_id": project_id,
            "state":      {"$in": ["completed", "failed", "aborted"]},
        },
        {
            "_id":                    0,
            "loop_id":                1,
            "state":                  1,
            "created_at":             1,
            "updated_at":             1,
            "context.commit":         1,
            "rollback_status":        1,
            "rollback_started_at":    1,
            "rollback_completed_at":  1,
            "rollback_sha":           1,
            "rollback_html_url":      1,
            "rollback_error":         1,
            "rollback_steps":         1,
            "error":                  1,
        },
    ).sort("updated_at", -1).limit(lim * 2)

    def _iso_or_ts(v):
        # Sessions store timestamps in mixed formats (ISO string from
        # engine emits, float from rollback code paths). Normalize to
        # ISO for the frontend.
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(v, tz=timezone.utc).isoformat()
        return str(v)

    items: list = []
    async for sess in cursor:
        commit = ((sess.get("context") or {}).get("commit")) or {}
        ship_sha  = commit.get("full_sha") or commit.get("sha")
        ship_url  = commit.get("html_url")
        loop_id   = sess.get("loop_id")
        session_state = sess.get("state")
        # What happened to the repo decides the outcome: a commit that
        # landed stays landed even if a later step marked the run failed.
        if ship_sha:
            outcome = "completed"
        else:
            outcome = {"completed": "no_changes", "aborted": "cancelled"}.get(
                session_state, "failed")

        # (1) Ship item — always emitted for a terminal loop session.
        items.append({
            "loop_id":      loop_id,
            "op_type":      "ship",
            "state":        outcome,
            "started_at":   _iso_or_ts(sess.get("created_at")),
            "finished_at": _iso_or_ts(sess.get("updated_at")),
            "final_status": outcome,
            "all_passed":   outcome == "completed",
            "via_pr":       bool(commit.get("pr_url")),
            "step_count":   0,  # ship step_count not tracked in schema; frontend renders 0 as "—"
            "commit_sha":   ship_sha,
            "html_url":     ship_url,
            "error":        (sess.get("error") or commit.get("error")) if outcome == "failed" else None,
            "steps":        [],
        })

        # (2) Rollback item — only if a rollback was ever fired.
        rb_status = sess.get("rollback_status")
        if rb_status:
            rb_steps_raw = sess.get("rollback_steps") or []
            rb_steps = [
                {
                    "label":  s.get("step", ""),
                    "status": (
                        "failed" if (s.get("status") == "error")
                        else "done"
                    ),
                }
                for s in rb_steps_raw
            ]
            # Map rollback_status → frontend `state` enum values.
            # Part XIII · 1 — "drift_detected" gets its OWN state
            # ("drift_blocked") instead of falling through to the
            # "running" default: a drift-blocked rollback is terminal
            # for that attempt (backend attempted nothing), and the
            # old default rendered it as perpetually in-flight while
            # hiding the ship row's Retry button.
            rb_terminal = {
                "done":    "completed",
                "failed":  "failed",
                "queued":  "running",
                "running": "running",
                "drift_detected": "drift_blocked",
            }.get(str(rb_status).lower(), "running")
            items.append({
                "loop_id":      loop_id,
                "op_type":      "rollback",
                "state":        rb_terminal,
                "started_at":   _iso_or_ts(sess.get("rollback_started_at")),
                "finished_at": _iso_or_ts(sess.get("rollback_completed_at")),
                "final_status": rb_terminal,
                "all_passed":   rb_terminal == "completed",
                "step_count":   len(rb_steps),
                "commit_sha":   sess.get("rollback_sha"),
                "html_url":     sess.get("rollback_html_url"),
                "error":        sess.get("rollback_error"),
                "steps":        rb_steps,
            })

    # Truncate to caller's requested limit AFTER flattening.
    return {"ok": True, "items": items[:lim]}


# ── Iter 282 — deploy-verification diagnostics endpoint ─────────────
#
# Founder-only introspection of the ACTUAL runtime values so we can
# prove-by-inspection (not by "should be on the same ref") that
# Iter 282's Governor + Steady State patches are live in production.
# Reads:
#   • the running process's actual STREAM_MAX_S constant
#   • the actual index_information() from prod Mongo for every
#     loop-machinery collection, filtered to only those carrying
#     `expireAfterSeconds`
# No hardcoded expected values — this is real proof.
@router.get("/_diagnostics")
async def loop_diagnostics(
    authorization: Optional[str] = Header(None),
) -> dict:
    user = await current_dev(authorization)
    if not (user.get("is_admin")
            or user.get("is_unlimited")
            or (user.get("tier") or "").lower() == "founder"):
        raise HTTPException(403, "founder access required")

    db = get_db()
    if db is None:
        raise HTTPException(503, "DB unavailable")

    ttl_report: dict = {}
    for coll in _TTL_MANAGED_COLLECTIONS:
        try:
            idxs = await db[coll].index_information()
        except Exception as e:                                # noqa: BLE001
            ttl_report[coll] = {"error": repr(e)[:200]}
            continue
        ttl_entries = []
        for name, info in idxs.items():
            if "expireAfterSeconds" not in info:
                continue
            ttl_entries.append({
                "name":                 name,
                "key":                  [list(kv) for kv in info.get("key", [])],
                "expireAfterSeconds":   info["expireAfterSeconds"],
            })
        ttl_report[coll] = ttl_entries

    ttl_present = sorted(
        c for c, entries in ttl_report.items()
        if isinstance(entries, list) and entries
    )

    return {
        "ok":                       True,
        "iter":                     282,
        "stream_max_s":             STREAM_MAX_S,
        "ttl_indexes_present":      ttl_present,
        "ttl_indexes_detail":       ttl_report,
        "db_name":                  db.name,
    }
