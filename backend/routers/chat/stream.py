"""
routers/chat/stream.py — POST /chat/stream (the SSE chat loop).
Split from the former routers/chat.py god-file (4184 lines) on
2026-09-08. See routers/chat/__init__.py for the split rationale.
"""
from __future__ import annotations
import asyncio
import json
import logging
import os
import time
from typing import Optional

from fastapi import Header, HTTPException, Request
from fastapi.responses import StreamingResponse

from cto_services.auth import current_dev
from cto_services.db import get_db
from services.orchestrator import chat_with_tools  # noqa: F401 — test patch target (monkeypatch stream.chat_with_tools)
from services.llm import call_emergent_watchdog
from services.repo_context import get_repo_context
from services import usage as _usage
from services.usage import is_founder_email  # Iter 212m-169 — BINContext role check
# assert_has_budget is resolved via the services.usage MODULE attribute
# (_usage.assert_has_budget) — NOT a module-level from-import — so the
# suite-wide patch target patch("services.usage.assert_has_budget")
# (used by phase2c waves 1+3, and matched by turn.py's function-local
# import) actually applies here. A from-import binds the real function
# at import time, so the patch silently missed and the real budget
# check ran against the tests' fake DB -> 404 "User not found"
# (services/usage.py get_usage raises when no dev_users row exists).
from services.chat_helpers import (
    _detect_mode, _deduct_tokens,
    _safe_provenance, detect_prompt_injection,
    classify_intent,
    _maybe_set_title,
    _persist_turn,
    is_advisor_turn,
    retrieved_context_for_grounding, run_rendering_pipeline,
    scan_findings_context_for_grounding,
)
from .misc import (
    _forwardable_failure_mode,
    PLAIN_ENGLISH_EXPLAIN_CONTRACT, BUSINESS_OWNER_VOICE_CONTRACT,
    ORA_PANEL_TONE, business_voice_applies,
)
from .turn import ChatBody, answers_only
from . import router
# Cohesion follow-up (2026-09-08) — moved into their own module; still
# imported by NAME here so `routers.chat.stream._maybe_guard_shell_
# handoff_followup` / `._handoff_brief_is_shell_command` patch targets
# (used throughout the test suite) keep resolving unchanged.
from .handoff_guard import (
    _maybe_guard_shell_handoff_followup,
)
# StreamState refactor (2026-09-08) — gen()'s former ~20-variable
# closure (shared with _worker()/_ticker()) is now one explicit
# object threaded through worker.py (mode dispatch) / watchdog.py
# (queue consumption + timeout race) / retries.py (confidence-
# mismatch gate). See stream_state.py's docstring for the field
# mapping. Mechanical extraction — no behavior change.
from .stream_state import StreamState
from .worker import run_worker
from .watchdog import consume_worker_queue
from .retries import run_confidence_gate
from services.user_response_sanitizer import (
    sanitize_provider_for_user, sanitize_provenance_for_user,
)

logger = logging.getLogger(__name__)


# ─── 2026-09-08 — Turn-Completion Contract: six named failure modes ───
# Each failure surfaced to the user must map to ONE of these named
# modes so the frontend can render the right recovery action (see the
# MASTER PROMPT table this round: retry / auto-backoff-then-retry /
# edit-and-resend / retry-tool). A hard worker-level error (see
# worker.py's outer `except Exception` → `{"type": "error", ...}`)
# used to be silently absorbed into a generic apology sentence with no
# distinguishable recovery UI at all — this classifier + the
# `failure_mode`/`error` fields added to done_payload below close
# that gap without changing the underlying detection (still string-
# pattern matching on the actual raised exception text, same
# convention build_timeout_message already uses for its slow_api vs
# reasoning_loop split).
_PROVIDER_FILTERED_HINTS = ("content_filter", "safety", "blocked", "policy violation")
_PROVIDER_RATE_HINTS = ("rate limit", "429", "too many requests", "quota")
_PROVIDER_5XX_HINTS = ("500", "502", "503", "504", "server error", "bad gateway", "unavailable")
_NETWORK_HINTS = ("connection", "connect", "timed out", "timeout", "reset by peer", "dns")
_TOOL_HINTS = ("tool_call", "tool call", "tool error", "invoke_local_tool")


def _classify_failure_mode(raw_error: Optional[str], result: dict) -> str:
    """Maps a hard worker-level error string into one of the six
    named failure modes. Falls back to `stream_error_mid_response`
    (the most generic "something broke while producing this turn"
    bucket) rather than leaving the mode unclassified — every failure
    gets SOME recovery action, per the contract."""
    text = (raw_error or "").lower()
    if any(h in text for h in _TOOL_HINTS) or result.get("tool_call_error"):
        return "tool_call_error"
    if any(h in text for h in _PROVIDER_FILTERED_HINTS):
        return "provider_filtered"
    if any(h in text for h in _PROVIDER_RATE_HINTS) or any(h in text for h in _PROVIDER_5XX_HINTS):
        return "provider_rate_or_5xx"
    if any(h in text for h in _NETWORK_HINTS):
        # No tokens have been sent yet at this point in gen() (this
        # classifier only runs on the pre-stream hard-error path) —
        # a genuine mid-stream drop is handled separately, by the
        # try/finally around the token-emission loop below.
        return "network_drop_pre_stream"
    return "stream_error_mid_response"


_RECOVERY_ACTION_FOR_MODE = {
    "network_drop_pre_stream":  "retry",
    "network_drop_mid_stream":  "resume_or_restart",
    "provider_rate_or_5xx":     "auto_backoff_then_retry",
    "provider_filtered":        "edit_and_resend",
    "tool_call_error":          "retry_tool_or_escalate",
    "stream_error_mid_response": "continue_or_edit_restart",
}


# INTERACTION_CONTRACT_V1 P1 — idempotent retry replay generator.
# Emits the SAME meta/token/done SSE shape a fresh turn would, but
# from the ALREADY-CACHED completed record — zero new provider call,
# zero new tool dispatch. `replayed_from_retry: True` on both frames
# lets a test/UI positively distinguish this from a fresh completion.
async def _replay_retry_gen(rec: dict, body: "ChatBody"):
    content = rec.get("content", "") or ""
    yield (
        "data: " + json.dumps({
            "meta": True, "session_id": body.session_id,
            "provider": sanitize_provider_for_user(rec.get("provider")) or "ORA",
            "thinking_s": 0.0, "tool_calls_run": rec.get("tool_calls_run", 0),
            "replayed_from_retry": True,
        }) + "\n\n"
    )
    CHUNK = 16
    for i in range(0, len(content), CHUNK):
        yield f"data: {json.dumps({'token': content[i:i + CHUNK]})}\n\n"
        await asyncio.sleep(0.005)
    yield (
        "data: " + json.dumps({
            "done": True, "provider": sanitize_provider_for_user(rec.get("provider")) or "ORA",
            "session_id": body.session_id, "tokens_remaining": None,
            "turn_state": rec.get("turn_state") or "success",
            **(rec.get("scope_confirmation") or {}),
            "replayed_from_retry": True,
            "tool_calls_run": rec.get("tool_calls_run", 0),
        }) + "\n\n"
    )


# NOTE (Fix #22): the Iter 212m-149 Intent Gateway live-classify comment that was here now sits above POST /classify-intent in backend/routers/chat/misc.py.


async def _chat_stream_authenticate_and_tag_request(body, authorization):
    _r10_turn_t0 = time.monotonic()  # R10 FOCUS MODE temp instrumentation
    logger.info("R10_TIMING turn_start prompt=%r session=%s project=%s",
                (body.prompt or "")[:40], body.session_id, body.project_id)
    user = await current_dev(authorization)
    # 2026-09-27 MASTER TASK Part A — tag every LLM call this request
    # makes as surface="cto_chat" for the unified `real_llm_usage`
    # ledger. See `tag_request_surface`'s docstring for why this is
    # safe without an explicit reset in a request handler this size.
    from services.loop_token_ledger import tag_request_surface
    tag_request_surface("cto_chat", session_id=body.session_id or None,
                         project_id=body.project_id or None)
    from services.interaction_contract import request_conflict, finalize, new_request_id
    request_conflict(body.prompt)
    interaction_request_id = new_request_id()
    # Engagement Nudge (2026-09-09), Part 2 — see routers/chat/turn.py
    # for the full rationale; identical fire-and-forget hook here so
    # the SSE streaming chat path (ChatPanel's primary send path) is
    # covered too, not just the non-streaming /chat/send fallback.
    from .turn import _fire_task_sent_bg
    asyncio.ensure_future(_fire_task_sent_bg(user["user_id"], body.prompt))
    return _r10_turn_t0, user, finalize, interaction_request_id


async def _chat_stream_check_injection_and_founder(body, user, request):
    try:
        from services.llm import reset_last_provider
        reset_last_provider()
    except Exception:
        pass
    # Iter 212m-48 — prompt-injection guard. Block known jailbreak
    # markers before any LLM call. We log ONLY the rule label, never
    # the offending content (per security spec). Founders / admins
    # are NOT exempted: the protection is for the model, not the user.
    _pi_hit = detect_prompt_injection(body.prompt or "")
    if _pi_hit:
        logger.warning(
            "prompt_injection_blocked user_id=%s rule=%s",
            user.get("user_id", "?"), _pi_hit,
        )
        raise HTTPException(400, "This message cannot be processed")
    if not (bool(user.get("is_unlimited")) or user.get("tier") == "founder"):
        from services.rate_limiter import check_rate_limit_async, client_ip_from_request
        if not await check_rate_limit_async(f"chat:{client_ip_from_request(request)}", 30):
            raise HTTPException(429, "Rate limit exceeded: 30 chats/min/IP")

    # Iter 212m-58 — Loop-mode prompt enrichment. When the frontend
    # opts in to Loop mode it sends `execution_mode="loop"` plus one
    # of two `loop_phase` hints prefixed to the prompt itself. The
    # backend doesn't drive the loop — the frontend orchestrates the
    # 5 phases across successive /chat/stream calls. Our only job
    # here is to wrap the prompt with a system-style instruction so
    # the model knows to (a) respond plan-only on phase 1 and (b)
    # emit `[STEP X/5: NAME]` markers at every phase boundary.
    #
    # Iter 212m-168 — align _is_founder with email allowlist so ORA
    # dogfood accounts (founders using their real email but not yet
    # promoted to tier=founder in DB) also get local-pod access.
    # NOTE: _is_founder below gates unrelated founder-only surfaces
    # (e.g. the execute_bash tool via _is_fnd_stream at is_founder=)
    # and is intentionally narrower than the Loop Mode tier policy.
    _is_founder = bool(
        user.get("is_admin") or user.get("is_unlimited")
        or (user.get("tier") == "founder")
        or is_founder_email(user.get("email"))
    )
    # Iter 212m-168 — alias for the orchestrator's execute_bash gate.
    _is_fnd_stream = _is_founder
    return _is_founder


async def _chat_stream_handle_loop_mode(body, user):
    if answers_only(body):
        body.execution_mode = "prompt"
    if (body.execution_mode or "").lower() == "loop":
        from services import loop_beta as _lb_gate
        _loop_allowed, _loop_reject = _lb_gate.is_user_allowed(user)
        if _loop_allowed and await _lb_gate.is_kill_switch_on_async(get_db()):
            _loop_allowed, _loop_reject = False, "kill_switch"
        # Iter 212m-182 · Guard 21 — same gate-parity telemetry as
        # /loop/start (see log_gate_decision docstring). Best-effort,
        # never blocks the chat turn.
        await _lb_gate.log_gate_decision(
            get_db(), entry_point="chat_stream", user_id=user.get("user_id", ""),
            tier=user.get("tier"),
            decision="allowed" if _loop_allowed else "denied",
            reject_reason=None if _loop_allowed else _loop_reject,
        )
        if not _loop_allowed:
            body.execution_mode = "prompt"
    if (body.execution_mode or "").lower() == "loop":
        _loop_suffix = (
            "\n\n[LOOP MODE — 5-phase pipeline]\n"
            "Your reply must follow this contract:\n"
            "• If the user message begins with `LOOP_PHASE:plan`, respond "
            "with a NUMBERED PLAN ONLY (3-7 concrete bullets describing "
            "what files you will touch and in what order). Start the "
            "reply with the literal marker `[STEP 1/5: PLAN]` on its own "
            "line. Do NOT write any code, do NOT call any tools, and end "
            "with `[PLAN_READY]` on its own line so the UI knows to show "
            "the Approve button.\n"
            "• If the user message begins with `LOOP_PHASE:execute`, "
            "proceed with the plan you proposed earlier. Emit "
            "`[STEP 2/5: EXECUTE]` before file writes, "
            "`[STEP 3/5: VERIFY]` before linting/tests, "
            "`[STEP 4/5: SECURITY]` before the Vanguard scan, and "
            "`[STEP 5/5: SHIP]` before the final commit. If verification "
            "fails up to 3 times, stop and explain the error.\n"
            "• Otherwise (no loop phase hint), behave as normal."
        )
        body.prompt = (body.prompt or "") + _loop_suffix


async def _chat_stream_setup_stream_context(authorization, user, body):
    jwt_token = authorization.split(" ", 1)[1] if authorization else ""
    user_id = user.get("user_id", "")

    # Iter 212m-169/170 — Build ORAContext for the stream endpoint.
    # Iter 212m-176 — pre-gen phase timing. PROD showed intermittent
    # zero-frame streams killed by the proxy at ~125s on repo turns
    # ("Analyze the health…", Ask Advisor). These logs bracket every
    # pre-StreamingResponse await so the hanging phase is identifiable
    # from a single grep.
    import time as _pg_time
    _pg_t0 = _pg_time.monotonic()
    _db_bc = get_db()
    _pid_stream = (body.project_id or "").strip()
    bin_ctx = None
    return jwt_token, user_id, _pg_time, _pg_t0, _db_bc, _pid_stream, bin_ctx


async def _chat_stream_setup_project_context(_pid_stream, user_id, _db_bc, user, _r10_turn_t0, bin_ctx):
    if _pid_stream and _pid_stream != "home":
        from services.ora_context import build_ora_context
        _r10_bin_t0 = time.monotonic()
        try:
            # Iter 212m-177 P1-6 — hard cap (Mongo + GitHub /repos call).
            bin_ctx = await asyncio.wait_for(build_ora_context(
                user_id=user_id,
                project_id=_pid_stream,
                db=_db_bc,
                is_founder=bool(
                    user.get("is_admin") or user.get("is_unlimited")
                    or (user.get("tier") == "founder")
                    or is_founder_email(user.get("email"))
                ),
            ), timeout=10.0)
            logger.info("R10_TIMING checkpoint=post_bin_ctx dur=%.2fs bin_dur=%.2fs",
                        time.monotonic() - _r10_turn_t0, time.monotonic() - _r10_bin_t0)
        except asyncio.TimeoutError:
            logger.warning("R10_TIMING checkpoint=bin_ctx_TIMEOUT dur=%.2fs bin_dur=%.2fs",
                            time.monotonic() - _r10_turn_t0, time.monotonic() - _r10_bin_t0)
            raise HTTPException(
                503,
                "Repo context timed out (GitHub slow?) — try again in a "
                "few seconds.",
            )
    return bin_ctx


async def _chat_stream_setup_ora_agent(body, user):
    if (body.agent or "").lower() == "ora":
        # Iter 339m — do NOT re-import is_founder_email here: a local
        # import anywhere in this function makes the name local for the
        # WHOLE function scope, so the earlier _is_founder check (line
        # ~1121) raised UnboundLocalError for every non-admin account →
        # 499 on ALL free-tier prompt chats. Module-level import is used.
        if not is_founder_email(user.get("email")):
            body.agent = "auto"


async def _chat_stream_define_safe():
    async def _safe(coro, label, timeout_s=12.0):
        try:
            return await asyncio.wait_for(coro, timeout=timeout_s)
        except asyncio.TimeoutError:
            logger.warning(
                "chat-context: %s timed out after %ss — degrading",
                label, timeout_s,
            )
            return ""
        except Exception as e:
            logger.warning(
                "chat-context: %s failed (%r) — degrading",
                label, e,
            )
            return ""
    return _safe


# P1/L1 — fail-fast concurrent gather for the pre-flight waves.
# asyncio.gather on its own does NOT cancel siblings when one child
# raises, so a failing gate (budget / injection 400 / rate-limit 429
# / bin_ctx 503) would leave the other pre-flight tasks running
# detached after the request already failed. This wrapper cancels
# them and awaits their settlement before re-raising, so a refused
# turn aborts exactly as immediately as the old sequential awaits
# did. Returns results in input order. (One deliberate difference
# from sequential: when TWO gates would fail, the one that fails
# FIRST in time wins, not the one listed first — both are pre-LLM
# refusals, so the user-visible outcome is the same class of error.)
async def _gather_preflight(*coros):
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for _t in tasks:
            if not _t.done():
                _t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _chat_stream_fetch_brain_context(body, user_id, _safe, bin_ctx=None):
    """P1/L1 — the Mongo + PAT + brain fetch split out of
    `_chat_stream_prepare_project_council_context` so it can run
    CONCURRENTLY with the repo-context build (wave 2) instead of
    after it. The return value is identical to what the old helper
    produced for `brain_ctx` ("" when there is no project, or on any
    failure; "[PROJECT MEMORY]\\n" + blob otherwise).

    Dedupe: when `bin_ctx` (built in wave 1 by `build_ora_context`)
    is available it already carries the ownership-verified owner /
    repo / PAT — the exact same `cto_projects.find_one` +
    `get_repo_token_or_error` that `build_bin_context` ran minutes
    earlier in the same request — so reuse it instead of a SECOND
    find_one + PAT resolution. `bin_ctx=None` (direct callers / no
    project) falls back to the original find_one + PAT path,
    unchanged.
    """
    brain_ctx = ""
    if body.project_id and body.project_id != "home":
        try:
            if bin_ctx is not None:
                owner = (bin_ctx.repo_owner or "")
                repo = (bin_ctx.repo_name or "")
                repo_full = f"{owner}/{repo}" if owner and repo else body.project_id
                _pat = bin_ctx.pat or None
            else:
                _proj = await asyncio.wait_for(get_db().cto_projects.find_one(
                    {"project_id": body.project_id, "user_id": user_id},
                    {"_id": 0, "github_owner": 1, "github_repo": 1,
                     "github_token": 1, "auth_method": 1,
                     "installation_id": 1, "user_id": 1},
                ), timeout=10.0)   # Iter 212m-177 P1-6 hard cap
                owner = (_proj or {}).get("github_owner") or ""
                repo = (_proj or {}).get("github_repo") or ""
                repo_full = f"{owner}/{repo}" if owner and repo else body.project_id
                # Best-effort: surface the GitHub PAT so the brain can pull
                # the last 5 commits from the remote — covers commits made
                # outside AUREM (direct CLI pushes / other contributors).
                # 2026-02-11 · Phase 3b (Bug 2 fix) — dual-auth token resolver.
                _pat = None
                try:
                    # 2026-06 PAT-removal — App-only, no OAuth fallback.
                    from services.pat_vault import get_repo_token_or_error
                    async def _pat_lookup():
                        t, _e, _d = await get_repo_token_or_error(_proj or {})
                        return t
                    _pat = await asyncio.wait_for(_pat_lookup(), timeout=10.0)
                except Exception:
                    _pat = None
            # Iter 157 — also wrap brain context in the same 12s budget;
            # this used to be the slowest of the three on first turn
            # because it pulls remote commit history.
            from services.project_brain import get_brain_context
            brain_ctx = await _safe(
                get_brain_context(
                    get_db(), body.project_id, repo_full,
                    github_token=_pat,
                ),
                "brain_context",
            )
            if brain_ctx:
                brain_ctx = "[PROJECT MEMORY]\n" + brain_ctx
        except Exception:
            logger.exception("chat: brain context fetch failed (continuing)")
            brain_ctx = ""
    return brain_ctx


# P1/L2 — token emission WITHOUT artificial pacing.
# The main-path drip loop used to re-slice the finished reply into
# 6-char frames with `await asyncio.sleep(0.012)` between them —
# ~2 ms of pure pacing delay per character AFTER the model had
# finished, so a 6,000-char reply took ~12 s to reach the user.
# Frames are now content-sized (512 chars) and yielded as fast as
# the transport allows: no sleep, no fixed 6-char slicing. The
# retry-replay path (`_replay_retry_gen`, 16 chars / 5 ms) is
# deliberately UNCHANGED — it replays a persisted record, not a
# live generation.
_TOKEN_EMIT_CHUNK = 512


async def _emit_content_tokens(content: str, chunk_size: int = _TOKEN_EMIT_CHUNK):
    """Yield `content` in content-sized frames, with no pacing delay.
    An async generator (not a plain function) so `gen()` can
    `async for` over it inside its existing mid-stream-drop
    try/finally, which tracks the emitted character count itself.
    """
    for i in range(0, len(content), chunk_size):
        yield content[i:i + chunk_size]


async def _chat_stream_prepare_project_council_context(body, user_id, _safe, repo_ctx, url_ctx, brain_ctx):
    """P1/L1 — join step only now. The Mongo + PAT + brain fetch
    that used to run sequentially INSIDE this helper now runs
    concurrently in wave 2 (`_chat_stream_fetch_brain_context`); the
    caller passes the already-fetched `brain_ctx` in. Signature and
    return shape are unchanged so existing callers keep working, and
    the join order (repo, brain, url) is identical to before. `body`
    / `user_id` / `_safe` are retained for signature compatibility
    (the fetch that needed them moved out)."""
    extra_sys = "\n\n".join(
        s for s in (repo_ctx, brain_ctx, url_ctx) if s
    )

    # Iter 212m-77/78 — ORA Council self-learning (streaming path).
    # Same RAG retrieval as /chat/send. Skip for ora_panel=true. Count
    # is closed over by gen() and emitted as an SSE `council` frame
    # BEFORE token streaming begins so the FE can render the caption.
    _council_recalled = 0
    _council_block = ""
    _recall_mode = None
    _r10_council_t0 = time.monotonic()  # R10 FOCUS MODE temp instrumentation
    return brain_ctx, extra_sys, _council_recalled, _council_block, _recall_mode, _r10_council_t0


async def _chat_stream_prepare_repo_context(_r10_turn_t0, _safe, user_id, body):
    logger.info("R10_TIMING checkpoint=pre_repo_ctx dur=%.2fs", time.monotonic() - _r10_turn_t0)
    repo_ctx = await _safe(get_repo_context(user_id, body.project_id or ""), "repo_context")
    logger.info("R10_TIMING checkpoint=post_repo_ctx dur=%.2fs", time.monotonic() - _r10_turn_t0)
    url_ctx = ""
    return repo_ctx, url_ctx


async def _chat_stream_guard_shell_handoff(body, user_id):
    try:
        _clarify_text = await asyncio.wait_for(
            _maybe_guard_shell_handoff_followup(body=body, user_id=user_id),
            timeout=10.0,
        )
    except (asyncio.TimeoutError, Exception) as _cge:
        logger.warning("chat_stream: shell-handoff guard skipped (%r)", _cge)
        _clarify_text = None
    return _clarify_text


async def _chat_stream_setup_ora_panel(body, user, extra_sys, _recall_mode, _council_block, _council_recalled):
    if not body.ora_panel:
        # P1/L1 — council retrieval and knowledge injection are
        # independent (both read body.prompt / user / project, both
        # only PREPEND to extra_sys). They used to run sequentially;
        # now they run concurrently and are composed in the SAME
        # order as before: knowledge prepended last, so it lands
        # FIRST, council second, incoming extra_sys third.
        #
        # Exactness notes (checked against the old sequential code):
        #   • `_recall_mode` is assigned exactly when the old code
        #     assigned it: DB present + imports OK + classify_intent
        #     did not raise. A council fetch failure still degrades
        #     to an empty block (never raises out of here).
        #   • Knowledge still runs even when there is no DB (old
        #     code ran it unconditionally after the council block).
        _council_coro = None
        _council_mode = None
        try:
            from cto_services.db import get_db as _get_db
            from services.ora_council_retriever import get_council_few_shot
            _db_ref = _get_db()
            if _db_ref is not None:
                # Iter 212m-177 P1-6 — hard cap: the retriever's lazy
                # _rebuild_index() can walk a large ora_council_logs
                # collection; unbounded it stalls the whole stream.
                # 2026-08-27 · mode-taxonomy fix — same as chat/send:
                # the recall index is keyed "A"/"B"/"D"/"E" (classify_
                # intent's taxonomy), not "code"/"chat" (_detect_mode's).
                # Computed once here and reused below at the existing
                # A/B/C/D/E broadcast so we don't classify twice.
                _council_mode = classify_intent(body.prompt or "", body.f12_payload, body.project_id)

                async def _council_fetch():
                    try:
                        _block, _count = await asyncio.wait_for(
                            get_council_few_shot(
                                _db_ref, body.prompt or "",
                                mode=_council_mode,
                                user_id=user.get("user_id"),
                                project_id=body.project_id,
                                k=2,
                                tenant_id=user.get("tenant_id"),
                            ), timeout=10.0)
                        return _block, _count
                    except Exception as _cre:
                        logger.debug("council retrieval skipped (chat/stream): %r", _cre)
                        return "", 0

                _council_coro = _council_fetch()
        except Exception as _cre:
            logger.debug("council retrieval skipped (chat/stream): %r", _cre)
            _council_coro = None

        # ORA Brain Part 1, Phase D — ONE shared context builder (off
        # by default; see
        # services/knowledge_injector.py::build_answer_context for the
        # full off/shadow/on contract). Same "byte-identical prompt at
        # off/shadow" guarantee as the council block above.
        async def _knowledge_fetch():
            try:
                from services.knowledge_injector import build_answer_context
                _block, _files = await build_answer_context(
                    user.get("user_id"), body.project_id, body.prompt or "",
                )
                return _block or ""
            except Exception as _kce:
                logger.debug("knowledge context skipped (chat/stream): %r", _kce)
                return ""

        _knowledge_block = ""
        if _council_coro is not None:
            _recall_mode = _council_mode
            (_council_block, _council_recalled), _knowledge_block = await _gather_preflight(
                _council_coro, _knowledge_fetch(),
            )
        else:
            _knowledge_block = await _knowledge_fetch()
        if _council_block:
            extra_sys = (_council_block
                         + ("\n\n" + extra_sys if extra_sys else ""))
        if _knowledge_block:
            extra_sys = (_knowledge_block
                         + ("\n\n" + extra_sys if extra_sys else ""))
    return _recall_mode, _council_block, _council_recalled, extra_sys


async def _chat_stream_setup_plain_english_panel(_r10_council_t0, _recall_mode, _council_recalled, user, extra_sys, body, user_id):
    logger.info(
        "R10_TIMING intent_and_council dur=%.2fs recall_mode=%s recalled=%d",
        time.monotonic() - _r10_council_t0, _recall_mode, _council_recalled,
    )

    # P1/L1 — the plain-English flag check is independent of the
    # house-rules pair below (it appends to the END of extra_sys;
    # they prepend to the START). They used to run sequentially;
    # now the flag check runs concurrently with the pair and the
    # final string is composed in the SAME order as before:
    #   plain-English append, voice-contract append,
    #   house-rules prepend, chat-prompt prepend.
    # The house-rules pair itself stays sequential: one shared
    # try/except — if the rules read fails, the chat-prompt read is
    # skipped, exactly as before.
    async def _plain_flag():
        try:
            if _recall_mode != "A":
                return False
            from services.feature_flags import is_enabled as _pee_enabled
            return bool(await _pee_enabled(
                "explain_plain_english_v1",
                user_id=user.get("user_id"), tier=user.get("tier"),
            ))
        except Exception as _pee_exc:
            logger.debug("plain_english_contract skipped (chat/stream): %r", _pee_exc)
            return False

    async def _house_rules_pair():
        """Returns (hr_block, chat_block). Never raises."""
        try:
            from services.house_rules import (
                get_active_house_rules, format_house_rules_block,
                get_active_chat_prompt,
            )
            _hr_prompt = await asyncio.wait_for(get_active_house_rules(
                "chat", (body.mode or "swift").lower(),
            ), timeout=10.0)   # Iter 212m-177 P1-6
            _hr_block = (
                format_house_rules_block(_hr_prompt) if _hr_prompt else ""
            )
            # Iter 212m-171 — dedicated CHAT prompt slot.
            _chat_extra = await asyncio.wait_for(
                get_active_chat_prompt(), timeout=10.0)  # Iter 212m-177 P1-6
            _chat_block = (
                "=== ADMIN CHAT PROMPT (Iter 212m-171) ===\n"
                f"{_chat_extra}\n"
                "=== END ADMIN CHAT PROMPT ===\n\n"
            ) if _chat_extra else ""
            return _hr_block, _chat_block
        except Exception as _hre:
            logger.debug("house_rules injection skipped (chat/stream): %r", _hre)
            return "", ""

    # 2026-08-27 · Plain-English Output Contract (Phase 1, flag-gated).
    # Reuses `_recall_mode` computed above (None when ora_panel=True,
    # so this block naturally never fires for Ask Advisor).
    _plain_english_active = False
    if not body.ora_panel:
        _plain_english_active, (_hr_block, _chat_block) = await _gather_preflight(
            _plain_flag(), _house_rules_pair(),
        )
        if _plain_english_active:
            extra_sys = (extra_sys + "\n\n" + PLAIN_ENGLISH_EXPLAIN_CONTRACT).strip()

        # 2026-08-31 · Business-Owner Voice Contract — every non-ora_panel
        # turn, not flag-gated (see BUSINESS_OWNER_VOICE_CONTRACT docstring).
        # P0 audit fix (2026-11-25, B5) — scoped to non-technical turns
        # via business_voice_applies(): code/debug/audit turns (recall
        # modes C/D/E) and loop-execution turns never get it, so it can no
        # longer ban commit/push/deploy/repo/file/API from a code task.
        if business_voice_applies(
            _recall_mode, getattr(body, "execution_mode", None),
        ):
            extra_sys = (extra_sys + "\n\n" + BUSINESS_OWNER_VOICE_CONTRACT).strip()

        # Iter 212m-24 — Admin House Rules (HIGHEST PRIORITY).
        # For SSE chat (non-Advisor), scope is "chat" + the requested mode.
        # For Ask Advisor turns (body.ora_panel == True) we re-resolve
        # below with target="advisor" so the advisor toggle drives that
        # flow. Either way the rules block is PREPENDED to extra_sys so
        # ORA reads them BEFORE its own persona / tools / project ctx.
        if _hr_block:
            extra_sys = (
                _hr_block
                + ("\n\n" + extra_sys if extra_sys else "")
            )
        if _chat_block:
            extra_sys = _chat_block + (extra_sys or "")

    # Iter 159 — ASK ORA panel uses a deliberately CASUAL voice.
    # This block is injected ONLY when the caller sets ora_panel=true
    # (the floating right-side panel). The main coding chat is
    # untouched — it keeps the professional `AUREM_CTO_PERSONA` tone
    # from orchestrator.py. The block goes LAST in extra_sys so it
    # overrides the default TONE & FORMAT layer for this turn only.
    # Iter 185 — replaced the older Iter 160 TTS-only voice override
    # with the ORA_PANEL_TONE constant (defined at module top): a
    # two-mode Ask Advisor framework with a hard 150-word ceiling and
    # direct, project-context-aware answers. See ORA_PANEL_TONE for
    # the full prompt.
    if body.ora_panel:
        extra_sys = (extra_sys + "\n\n" + ORA_PANEL_TONE).strip()
        # Iter 212m-24 — House Rules for Ask Advisor (advisor toggle).
        # Iter 212m-211 — SENTINEL LOG so we can assert in tests +
        # monitor in prod that the advisor role is really seeing the
        # house-rules payload (not silently skipped by the try/except
        # on a DB hiccup).
        _hr_prompt_adv_seen = False
        try:
            from services.house_rules import (
                get_active_house_rules, format_house_rules_block,
            )
            _hr_prompt_adv = await asyncio.wait_for(
                get_active_house_rules("advisor", None),
                timeout=10.0)  # Iter 212m-177 P1-6
            if _hr_prompt_adv:
                extra_sys = (
                    format_house_rules_block(_hr_prompt_adv)
                    + ("\n\n" + extra_sys if extra_sys else "")
                )
                _hr_prompt_adv_seen = True
        except Exception as _hre:
            logger.debug("house_rules injection skipped (advisor): %r", _hre)
        logger.info(
            "advisor_house_rules: injected=%s (project_id=%s, user=%s)",
            _hr_prompt_adv_seen, body.project_id, user_id,
        )
    return _plain_english_active, extra_sys


async def _chat_stream_run_preflight(body, user, request, authorization, _r10_turn_t0):
    """P1/L1 — the whole pre-flight: sync setups + wave 1 (budget /
    injection / project-context) + loop-mode + ora-agent + wave 2
    (repo-context / brain fetch / shell-handoff guard). Returns a
    dict of everything `chat_stream` needs after the pre-flight.
    Extracted as one function (instead of inline awaits) so the
    concurrency is unit-testable: patch the six helpers and assert
    wall time / overlap. Ordering constraints live in the comment
    block inside the body.
    """
    # Iter 364 · Phase 3 · Token hard-stop enforcement (streaming path).
    # Same as /chat/send — refuse the request before spending any LLM
    # tokens when the wallet is empty or the monthly task cap is blown.
    # 2026-09 · D3 freemium fix — the task/fix-ship monthly cap is now
    # gated INSIDE resolve_pre_llm (only fires for an actual agentic
    # fix/ship attempt, never plain chat). Only the token budget is
    # checked unconditionally here — "chat is unlimited, token-capped
    # only" per founder decision.
    #
    # P1/L1 — the pre-flight awaits below used to run SEQUENTIALLY
    # (12 awaits, each 10 s-capped, before any LLM call). They now run
    # in TWO CONCURRENT WAVES via `_gather_preflight` (fail-fast:
    # the first error cancels the siblings, so a refused turn still
    # aborts immediately). Ordering constraints, verified against the
    # old sequential code:
    #   • The injection scan reads the ORIGINAL prompt, so it runs in
    #     wave 1, BEFORE loop-mode appends its suffix. The shell-
    #     handoff guard also reads the prompt, but AFTER the suffix
    #     (a suffixed prompt is always > 60 chars, so the guard never
    #     fires on loop turns) — it runs in wave 2.
    #   • Budget / injection / project-context are mutually
    #     independent (user_id / prompt / project only).
    #   • The brain fetch needs `bin_ctx` (wave 1) for the find_one
    #     + PAT dedupe, so it runs in wave 2 alongside the
    #     repo-context build.
    #   • The two sync setups (stream context, _safe) cost ~nothing
    #     and run first so wave 1 has its inputs; the ora-agent
    #     setup (also sync) runs after loop-mode, as before.
    # Wave 1 — budget + injection/founder + project context.
    # Iter 212m-49 — clear stale LLM provenance from a previous turn
    # in the same worker so the SSE `done` frame for THIS turn only
    # reflects what we actually hit this request.
    jwt_token, user_id, _pg_time, _pg_t0, _db_bc, _pid_stream, bin_ctx = await _chat_stream_setup_stream_context(authorization, user, body)
    _safe = await _chat_stream_define_safe()
    _, _is_founder, bin_ctx = await _gather_preflight(
        _usage.assert_has_budget(user["user_id"]),
        _chat_stream_check_injection_and_founder(body, user, request),
        _chat_stream_setup_project_context(_pid_stream, user_id, _db_bc, user, _r10_turn_t0, bin_ctx),
    )
    # NOTE on the wave-1 return order: _gather_preflight returns
    # results in INPUT order — budget returns None, so the three
    # results unpack as (_, _is_founder, bin_ctx). assert_has_budget
    # is first because it was first in the old sequential order too
    # (fastest fail for an empty wallet).
    # Iter 212m-181 — Loop Mode gate. This used to hardcode "founder
    # only" here (stale since 2026-08-21's Pro/Team rollout — see
    # services/loop_beta.py), which silently downgraded execution_mode
    # to "prompt" for every real Pro/Team customer hitting this stream
    # path (continuation/fallback turns), even though the dedicated
    # /loop/start kick-off endpoint had already been unlocked for them.
    # loop_beta.is_user_allowed() is now the single source of truth for
    # tier eligibility on both entry points so they can't drift apart
    # again. Concurrency cap / wall-clock budget / stuck-loop auto-trip
    # live entirely in loop_engine and are unaffected either way. The
    # kill-switch is checked explicitly below (is_user_allowed() only
    # answers "is this tier eligible", not "is loop globally off") so
    # flipping it also stops the [STEP X/5] contract from being
    # injected into continuation turns, not just new /loop/start calls.
    await _chat_stream_handle_loop_mode(body, user)

    # Iter 212m-139 — Ask Advisor "No repo connected" bug fix.
    # Iter 212m-141 — Hardened to filter by ACTUAL GitHub reachability.
    #
    # When the frontend hasn't yet stamped an active-project tab (e.g.
    # the user has exactly one connected repo and never had to click a
    # tab to switch), `body.project_id` arrives as null/empty. Every
    # downstream tool (`read_repo_files`, `get_repo_structure`, etc.)
    # then hits `_resolve_project(..., project_id=None)` and returns
    # "No project connected", which the LLM faithfully reports back as
    # "no repo is connected right now" — even though the user has one
    # Iter 212m-169 — BINContext hardening: the SILENT auto-infer at
    # this entry point is REMOVED.  When `body.project_id` is
    # blank/"home" we simply do NOT build a bin_ctx; the caller either
    # explicitly picked a project (bin_ctx built and validated below)
    # or they are on the Home casual-chat surface (no repo tools —
    # the tool dispatch layer refuses cleanly).
    #
    # No more silent "one project fits all" heuristic that could
    # mis-route a chat about Project 1 into Project 2's PAT.  The FE
    # is responsible for stamping the active project_id on every turn.

    # Iter 38: ORA is founder-only. The ORA API key is shared across all
    # founders, so we gate at the surface to avoid customer quota burn.
    # Iter 205 — The Ask Advisor side panel (ORASidePanel) hardcodes
    # `agent="ora"` for every user. Instead of 403'ing free-tier users
    # (breaking Ask Advisor entirely), silently downgrade to the default
    # orchestrator so they get Claude/DeepSeek from their own quota.
    await _chat_stream_setup_ora_agent(body, user)

    # Iter 157 — COLD START FIX (P1/L1: now actually parallel).
    # Three context-builders below used to run sequentially with NO
    # outer timeout:
    #   - get_repo_context()  → 5-15 GitHub API calls (worst case 15-45s)
    #   - get_brain_context() → Mongo read + optional GH PAT call (1-5s)
    #   - build_url_context() → external URL scrape (1-10s)
    #
    # On a fresh chat session against a real repo the wall-clock for
    # JUST the context build was hitting 30-60s BEFORE the LLM was
    # even invoked, which fed the 300s "thinking…" stalls users were
    # reporting on production.
    #
    # The old comment here claimed the three "run IN PARALLEL via
    # asyncio.gather" — no gather existed in the file; they ran one
    # after another. P1/L1 makes it true: repo-context and brain
    # fetch run concurrently in wave 2 below (each wrapped in
    # _safe, 12 s budget, degrade-to-empty), and the project
    # context (bin_ctx) already ran concurrently in wave 1.
    # Total upper bound for the context phase: ~12s (not 60s+).

    # Iter 212m-23 — URL fetching is NO LONGER done eagerly here.
    # The orchestrator force-invokes `fetch_url` tool when the prompt
    # contains an http(s) URL (see services/orchestrator.py forced
    # URL pre-fetch block). This routes URL content through the
    # standard tool-invocation pipeline so users see a 📖 Reading URL…
    # step card and a 🌐 web_sources chip — no more silent context
    # stuffing that bypassed the tool UI.
    # Wave 2 — repo context + brain fetch (bin_ctx dedupe) + shell-
    # handoff guard, concurrently. The guard MUST run after loop-mode
    # above: it reads body.prompt, and a loop-suffixed prompt is
    # always > 60 chars, so the guard never fires on loop turns.
    (repo_ctx, url_ctx), brain_ctx, _clarify_text = await _gather_preflight(
        _chat_stream_prepare_repo_context(_r10_turn_t0, _safe, user_id, body),
        _chat_stream_fetch_brain_context(body, user_id, _safe, bin_ctx),
        _chat_stream_guard_shell_handoff(body, user_id),
    )
    return {
        "jwt_token": jwt_token,
        "user_id": user_id,
        "pg_time": _pg_time,
        "pg_t0": _pg_t0,
        "pid_stream": _pid_stream,
        "bin_ctx": bin_ctx,
        "is_founder": _is_founder,
        "repo_ctx": repo_ctx,
        "url_ctx": url_ctx,
        "brain_ctx": brain_ctx,
        "clarify_text": _clarify_text,
        "safe": _safe,
    }


@router.post("/stream")
async def chat_stream(
    request: Request,
    body: ChatBody,
    authorization: Optional[str] = Header(None),
):
    """SSE token-streaming chat. Iter 45: rate-limited to 30 req/min per IP.
    Iter 50.1: founders / unlimited accounts bypass the rate-limit."""
    # P0 audit fix (2026-11-25, D1/D2) — validated client timezone,
    # same _valid_tz whitelist as the v2 /message path (#373).
    # Threaded via StreamState.user_tz to the casual reply, the
    # advisor panel, and the orchestrator base-system clock. Invalid /
    # absent header → None → env / Toronto fallback downstream.
    # (Moved here from the old inline head when p1a extracted the
    # pre-flight into _chat_stream_run_preflight — _user_tz is read
    # below at the StreamState(...) construction.)
    try:
        from routers.ora_chat import _valid_tz as _valid_tz_stream
        _user_tz = _valid_tz_stream(request.headers.get("x-client-tz"))
    except Exception:                                          # noqa: BLE001
        _user_tz = None
    _r10_turn_t0, user, finalize, interaction_request_id = await _chat_stream_authenticate_and_tag_request(body, authorization)
    # 2026-11-27 — Ask Advisor leak fix: capture the advisor flag
    # HERE, before _chat_stream_run_preflight (line ~966) — its
    # _chat_stream_setup_ora_agent rewrites agent "ora"→"auto" for
    # non-founders, which would erase the panel signal by persist
    # time. Every _persist_turn / _maybe_set_title call below uses
    # this value, never body.agent / body.ora_panel directly.
    is_advisor = is_advisor_turn(body)
    # P1F (ORA audit P3) — [project_id, session_id] ownership guard at
    # the router boundary, immediately after auth and before the mock
    # short-circuit / scope-resume / retry-replay branches: a
    # client-supplied session_id bound to another project is rejected
    # (403) instead of having this turn appended to that project's
    # session. Also covers the Ask Advisor panel (ora_panel /
    # agent="ora") and scope-resume, which branch off this handler
    # below. A session with no row yet is a freshly client-minted id
    # and passes (first persist binds it) — see session_guard.py.
    from .session_guard import assert_session_belongs_to_project
    await assert_session_belongs_to_project(
        get_db(), session_id=body.session_id,
        project_id=body.project_id, user_id=user["user_id"],
    )
    # Overnight loop W2 Step 2 (2026-08-29) — MOCK_LLM short-circuit,
    # BEFORE any provider routing/tool/repo-context construction. The
    # live main-chat path (this function) was the one surface
    # MOCK_LLM=true never actually reached — services/ora_chat_v2's
    # admin advisor chat already honored it, this one always made a
    # real paid call. Deliberately NO aurem-handoff fence (never fake
    # a ship/approve signal) and zero downstream construction, so a
    # spy provider that raises on construction is never even touched.
    from services.ora_chat_v2.llm_client import is_mock as _mock_llm_on
    # Fix #14 (2026-11-18): Ask Advisor (ora_panel=True or agent='ora') must never
    # take the mock path -- it always goes to the real advisor in worker.py
    # (_advisor_panel) or fails clearly there. The mock is only for non-advisor chat.
    if _mock_llm_on() and not getattr(body, 'ora_panel', False) and (getattr(body, 'agent', None) or '').lower() != 'ora':
        async def _mock_gen():
            yield f"data: {json.dumps({'meta': True, 'session_id': body.session_id, 'provider': 'ORA', 'mode': 'A', 'temperature': 0.0, 'thinking_s': 0.0, 'tool_calls_run': 0})}\n\n"
            _mock_text = (
                "I'm ORA (mock mode). The live model isn't connected on "
                "this instance — no real LLM calls are being made. This "
                "is a placeholder for UX testing."
            )
            yield f"data: {json.dumps({'token': _mock_text})}\n\n"
            yield f"data: {json.dumps({'done': True, 'provider': 'ORA', 'session_id': body.session_id, 'tokens_remaining': None})}\n\n"
        return StreamingResponse(
            _mock_gen(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                     "Connection": "keep-alive"},
        )
    # Resume explicit saved consent before ANY fresh intent/context routing.
    # 2026-11-28 — a bare confirmation ("yes") after a scope confirmation
    # also resumes here when a confirmable proposal is pending for this
    # conversation; otherwise it falls through and the normal path
    # answers "I don't have a change waiting" for a proposal that IS
    # waiting. Same decision as /chat/send (see turn.py).
    from services.scope_resume import should_resume_scope
    if not answers_only(body) and await should_resume_scope(
        get_db(), user_id=user["user_id"], session_id=body.session_id,
        project_id=body.project_id, prompt=body.prompt,
        proposal_id=body.scope_confirmed_proposal_id,
    ):
        from .scope_resume import scope_resume_stream
        return await scope_resume_stream(
            request=request, body=body, user=user,
            authorization=authorization, db=get_db(),
        )

    # INTERACTION_CONTRACT_V1 P1 — idempotent retry replay. See
    # services/chat_reliability.py's module docstring for the full
    # rationale. Checked BEFORE any budget/rate-limit/provider work —
    # a genuine replay costs zero new tokens and must never be refused
    # for a reason that only makes sense for a fresh attempt. Placed
    # AFTER the mock-mode short-circuit deliberately: mock mode never
    # writes ledger rows, so `retry_of_request_id` naturally finds
    # nothing there and this is a guaranteed no-op under MOCK_LLM.
    from services.interaction_contract import enabled as _ic_enabled
    if _ic_enabled() and body.retry_of_request_id:
        from services.chat_reliability import lookup_retry
        _retry_rec = await lookup_retry(
            get_db(), retry_of_request_id=body.retry_of_request_id,
            session_id=body.session_id or "", user_id=user["user_id"],
        )
        if _retry_rec:
            logger.info(
                "chat_stream: retry_of_request_id=%s replayed from ledger "
                "(no new provider/tool call) session=%s",
                body.retry_of_request_id, body.session_id,
            )
            return StreamingResponse(
                _replay_retry_gen(_retry_rec, body),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                         "Connection": "keep-alive"},
            )
    # P1/L1 — the whole pre-flight (sync setups + wave 1 + loop-mode +
    # ora-agent + wave 2) lives in _chat_stream_run_preflight, so the
    # concurrency is unit-testable; ordering constraints are in its
    # docstring + the comment block inside it.
    _pre = await _chat_stream_run_preflight(body, user, request, authorization, _r10_turn_t0)
    jwt_token = _pre["jwt_token"]
    user_id = _pre["user_id"]
    _pg_time = _pre["pg_time"]
    _pg_t0 = _pre["pg_t0"]
    _pid_stream = _pre["pid_stream"]
    bin_ctx = _pre["bin_ctx"]
    _is_founder = _pre["is_founder"]
    repo_ctx = _pre["repo_ctx"]
    url_ctx = _pre["url_ctx"]
    brain_ctx = _pre["brain_ctx"]
    _clarify_text = _pre["clarify_text"]
    _safe = _pre["safe"]

    # ── Iter 212m-26 — Auto-ship-shortcut REMOVED ─────────────────────
    # Previously this point invoked `_maybe_ship_shortcut(...)` which
    # auto-fired a CTO task whenever the user typed a short confirma-
    # tion ("yes", "ok", "fix", "go") after an assistant turn with an
    # aurem-handoff fence. That bypassed the user's manual click on
    # the "🚀 Approve the fix" button (MessageBubble.jsx → ShipDialog).
    #
    # The sibling `_maybe_clarify_short_fix` guard depended on the
    # same keyword detection and is also gone. Shipping now ONLY
    # happens when the user explicitly clicks the button. Short
    # conversational replies flow into the normal orchestrator.

    if _clarify_text is not None:
        async def _clarify_stream():
            import time as _t, json as _j
            meta = {
                "meta": True,
                "session_id": body.session_id,
                # Same provider the turn is persisted with below
                # (aurem-clarify-fix) — the SSE frames and the stored
                # turn must agree, or the UI shows "ORA" for a turn
                # history records as a clarify fix.
                "provider": "aurem-clarify-fix",
                "mode": "A",
                "temperature": 0.0,
                "thinking_s": 0.0,
                "tokens_in": 0,
                "tokens_out": 0,
                "t_started": _t.monotonic(),
            }
            yield f"data: {_j.dumps(meta)}\n\n"
            yield f"data: {_j.dumps({'delta': _clarify_text})}\n\n"
            clarification_contract = finalize(
                {"turn_state": "blocked"}, _clarify_text, prompt=body.prompt,
                session_id=body.session_id or "", request_id=interaction_request_id,
            )
            await _persist_turn(
                user_id=user_id,
                session_id=body.session_id or "",
                user_prompt=body.prompt or "",
                assistant_reply=_clarify_text,
                provider="aurem-clarify-fix",
                project_id=body.project_id,
                interaction=clarification_contract,
                ora_panel=is_advisor,
            )
            yield f"data: {_j.dumps({'done': True, 'provider': 'aurem-clarify-fix', 'content': _clarify_text, **({'interaction': clarification_contract} if clarification_contract else {})})}\n\n"
        return StreamingResponse(
            _clarify_stream(), media_type="text/event-stream",
        )
    # Inject the project's persistent memory (recent commits, tech stack,
    # past decisions, rejected ideas, recurring bugs) so a fresh chat
    # turn knows what AUREM has already shipped on this repo. Previously
    # only the CTO worker used the brain — chat never read it, which is
    # why users kept getting "I don't know about that feature" replies
    # for things AUREM itself had committed minutes earlier.
    brain_ctx, extra_sys, _council_recalled, _council_block, _recall_mode, _r10_council_t0 = await _chat_stream_prepare_project_council_context(body, user_id, _safe, repo_ctx, url_ctx, brain_ctx)
    _recall_mode, _council_block, _council_recalled, extra_sys = await _chat_stream_setup_ora_panel(body, user, extra_sys, _recall_mode, _council_block, _council_recalled)
    _plain_english_active, extra_sys = await _chat_stream_setup_plain_english_panel(_r10_council_t0, _recall_mode, _council_recalled, user, extra_sys, body, user_id)

    async def gen():
        import time as _t
        # Iter 36: hard wall-clock ceiling — if the worker doesn't return
        # within HARD_TIMEOUT_S we abort and emit a friendly error so the
        # UI can never "thinking…" for 15 minutes again. Iter 169 — 180s
        # wall + 150s orch budget gives a 30s reserve. See watchdog.py's
        # module docstring for the timeout-race mechanics.
        HARD_TIMEOUT_S = float(os.getenv("CHAT_HARD_TIMEOUT_S", "180"))
        # 2026-08-23 audit fix — proxy-safe soft budget, same graceful
        # timeout path, triggered earlier when there's been little/no
        # tool-call progress yet. See watchdog.py for the full rationale.
        SOFT_TIMEOUT_S = float(os.getenv("CHAT_SOFT_TIMEOUT_S", "48"))
        # 2026-09-08 — Turn-Completion Contract, stream-idle clock.
        # Production repro: "Model API was slow to respond — waited
        # 48s and only got 1 tool call through" was reported as a
        # confusing SILENT wait — the 48s SOFT_TIMEOUT_S message was
        # correct, but nothing told the user anything was slow until
        # it fired. This is a genuinely separate, earlier clock: once
        # elapsed crosses this threshold with little/no progress, the
        # tick frame below flips `slow_notice: true` so the UI can
        # show "this is running slower than usual" immediately —
        # never silence until the hard cutoff.
        STREAM_SLOW_NOTICE_S = float(os.getenv("CHAT_SLOW_NOTICE_S", "12"))
        # StreamState refactor (2026-09-08) — replaces the ~20-var
        # closure formerly shared between gen()/_ticker()/_worker().
        # See stream_state.py for the field mapping.
        state = StreamState(
            request=request, body=body, authorization=authorization,
            user=user, user_id=user_id, jwt_token=jwt_token,
            pid_stream=_pid_stream, user_tz=_user_tz,
            bin_ctx=bin_ctx, repo_ctx=repo_ctx, brain_ctx=brain_ctx,
            extra_sys=extra_sys, council_recalled=_council_recalled,
            council_block=_council_block, recall_mode=_recall_mode,
            plain_english_active=_plain_english_active, is_founder=_is_founder,
            hard_timeout_s=HARD_TIMEOUT_S, soft_timeout_s=SOFT_TIMEOUT_S,
            interaction_request_id=interaction_request_id,
            # 2026-11-27 — Ask Advisor leak fix: the advisor flag as
            # captured at the top of chat_stream (before preflight
            # rewrites agent "ora"→"auto"). The watchdog reads this so
            # a timed-out advisor turn is still tagged on persist.
            is_advisor=is_advisor,
        )
        state.t_start = _t.monotonic()
        # INTERACTION_CONTRACT_V1 P1 — durable acceptance record BEFORE
        # any provider/tool call runs (see services/chat_reliability.py
        # module docstring — this is the "task accepted, not silently
        # lost" durability point a crashed worker would otherwise
        # leave no trace of), plus the 4-clock timeout tracker.
        if _ic_enabled():
            from services.chat_reliability import record_started
            from services.timeout_clocks import TimeoutClocks
            state.timeout_clocks = TimeoutClocks(
                t_start=state.t_start, hard_deadline_s=HARD_TIMEOUT_S)
            await record_started(
                get_db(), request_id=interaction_request_id,
                session_id=body.session_id or "", user_id=user_id,
                project_id=body.project_id, prompt=body.prompt or "",
                route="chat_stream",
            )
        # Iter 212m-78 — Council recall caption. Emit FIRST so the
        # FE renders "📚 ORA recalled N similar past answers" before
        # any tokens arrive. Skipped silently when count is 0.
        if state.council_recalled and state.council_recalled > 0:
            yield (
                "data: " + json.dumps({
                    "type":             "council",
                    "council_recalled": int(state.council_recalled),
                }) + "\n\n"
            )

        async def _ticker():
            _prev_inv_count = 0
            _prev_label = state.activity.get("label")
            while True:
                try:
                    await asyncio.wait_for(state.stop_event.wait(), timeout=0.6)
                    return
                except asyncio.TimeoutError:
                    elapsed = round(_t.monotonic() - state.t_start, 1)
                    # Iter 149 — also emit the LIVE tool invocations list so
                    # the UI can render chips ("read_repo_file ✓", "search_repo …")
                    # right below the thinking bar instead of only the label.
                    _inv = list(state.activity.get("invocations") or [])
                    _label = state.activity["label"]
                    # INTERACTION_CONTRACT_V1 P1 — real progress signal for
                    # the 4-clock tracker's `stream_idle`/`connect` clocks:
                    # a new tool invocation landed, or the activity label
                    # moved away from whatever it last was.
                    if state.timeout_clocks is not None and (
                        len(_inv) > _prev_inv_count or _label != _prev_label
                    ):
                        state.timeout_clocks.mark_activity()
                    _prev_inv_count, _prev_label = len(_inv), _label
                    await state.q.put({
                        "type": "tick",
                        "elapsed_s": elapsed,
                        "activity": _label,
                        "invocations": _inv,
                        # 2026-09-08 — Turn-Completion Contract stream-idle
                        # notice (see STREAM_SLOW_NOTICE_S comment above).
                        "slow_notice": elapsed >= STREAM_SLOW_NOTICE_S and len(_inv) <= 1,
                    })

        ticker_t = asyncio.create_task(_ticker())
        worker_t = asyncio.create_task(run_worker(state))

        # Iter 141 — emit an immediate meta frame so the client gets
        # progress feedback inside 10 ms instead of waiting for the
        # orchestrator's first LLM round-trip (which can be 1-5 s on
        # OpenRouter cold-start). The frontend uses this to anchor the
        # real-progress bar at 15% the moment the request is accepted.
        # INTERACTION_CONTRACT_V1 P1 — `request_id` is carried so the
        # frontend's "Retry" action can send it back as
        # `retry_of_request_id` on a follow-up attempt (see
        # ChatPanel.jsx's performRetry).
        yield (
            "data: " + json.dumps({
                "meta": True,
                "session_id": body.session_id,
                "provider": "ORA",
                "thinking_s": 0.0,
                "tool_calls_run": 0,
                "request_id": interaction_request_id,
            }) + "\n\n"
        )

        # 2026-10 — bug fix: a provider timeout with ZERO tool calls
        # yet (nothing a retry could duplicate) used to go straight to
        # "Model API was slow..." + a manual Retry button every time.
        # Bounded to ONE silent auto-retry: attempt 0 asks
        # consume_worker_queue to SUPPRESS finalization on a
        # zero-tool-call timeout (so nothing is streamed/persisted),
        # then this resets the run-scoped state and tries exactly
        # once more with suppression OFF — a second timeout (or any
        # timeout with 1+ tool calls, on either attempt) finalizes
        # normally, unchanged from before.
        for _attempt in range(2):
            try:
                async for _chunk in consume_worker_queue(
                    state, worker_t, ticker_t,
                    suppress_zero_tool_timeout=(_attempt == 0),
                ):
                    yield _chunk
            except (asyncio.CancelledError, GeneratorExit):
                # INTERACTION_CONTRACT_V1 P1 — client disconnected / task
                # cancelled WHILE STILL WAITING on the worker/provider,
                # before any content existed to chunk out yet. The
                # pre-existing mid-stream-drop handler further below only
                # covers a disconnect AFTER content exists (inside the
                # token-chunking loop) — this is the OTHER, often longer,
                # window. Without this, a disconnect here left the ledger
                # row stuck at `started` forever (still durable proof the
                # task was accepted, but never resolved to a
                # positively-known `cancelled` outcome) — live-verified via
                # a real killed-client repro during this implementation
                # before this except clause existed.
                if _ic_enabled():
                    try:
                        from services.chat_reliability import record_cancelled
                        from services.interaction_contract import finalize as _fin
                        partial_invocations = list(state.activity.get("invocations") or [])
                        await record_cancelled(
                            get_db(), request_id=interaction_request_id,
                            reason="client_disconnect_while_waiting_for_worker",
                            partial_content="", tool_calls_run=len(partial_invocations),
                        )
                        await _persist_turn(
                            user_id, body.session_id or "", body.prompt, "",
                            "aurem-cto", project_id=body.project_id,
                            interrupted=True, stream_state="cancelled",
                            interaction=_fin(
                                {"turn_state": "partial" if partial_invocations else "error",
                                 "failure_mode": "client_disconnect_while_waiting_for_worker"},
                                "", prompt=body.prompt, session_id=body.session_id or "",
                                request_id=interaction_request_id,
                            ),
                            ora_panel=is_advisor,
                        )
                    except Exception:
                        logger.debug("chat_reliability record_cancelled skipped (disconnect while waiting)")
                worker_t.cancel()
                ticker_t.cancel()
                raise
            if not state.zero_tool_timeout_suppressed:
                break  # normal outcome, or the final (non-suppressed) attempt
            # P1 L7 — the zero-tool-call timeout on attempt 0 used to
            # be SILENT: the user waited out the soft budget (~48 s)
            # seeing nothing, and the turn then re-ran from scratch
            # (up to the 180 s hard budget) with no signal — the
            # 48 s→96 s+ double-timeout cascade. Surface it instead:
            # yield a visible retry notice BEFORE resetting state, so
            # the UI can show "timed out before starting — retrying
            # once", and mark the state so that if attempt 1 ALSO
            # times out, watchdog.py's terminal `done` payload reports
            # `timeout_retry_exhausted: true` (retry already spent —
            # terminal/paused, manual Retry) instead of looking like
            # a first-attempt timeout. The retry itself stays bounded
            # to exactly one attempt; only its silence is removed.
            yield (
                "data: " + json.dumps({
                    "type": "notice",
                    "code": "provider_timeout_retry",
                    "message": (
                        "The model timed out before it started — "
                        "retrying once…"
                    ),
                    "retry_attempt": 1,
                    "max_attempts": 2,
                    "waited_s": round(_t.monotonic() - state.t_start, 1),
                }) + "\n\n"
            )
            state.timeout_retried = True
            # Attempt 0's zero-tool-call timeout was suppressed (notice
            # yielded above). watchdog.py already issued
            # worker_t.cancel()/ticker_t.cancel() — but
            # .cancel() only SCHEDULES the CancelledError; the task may
            # not have actually stopped touching `state` yet. MUST wait
            # for both to fully settle before reusing `state` for a
            # fresh run, or the still-unwinding attempt-0 worker could
            # race the brand-new attempt-1 worker and (worst case) still
            # land a real tool call/side-effect AFTER we decided "0 tool
            # calls, safe to retry" — exactly the double-apply this
            # whole guard exists to prevent.
            for _old_t in (worker_t, ticker_t):
                try:
                    await _old_t
                except (asyncio.CancelledError, Exception):
                    pass
            # Now safe to reset the run-scoped fields and go again once.
            state.timed_out = False
            state.zero_tool_timeout_suppressed = False
            state.t_start = _t.monotonic()
            state.q = asyncio.Queue()
            state.stop_event = asyncio.Event()
            state.activity = {"label": "thinking…", "invocations": []}
            if state.timeout_clocks is not None:
                from services.timeout_clocks import TimeoutClocks
                state.timeout_clocks = TimeoutClocks(
                    t_start=state.t_start, hard_deadline_s=HARD_TIMEOUT_S)
            ticker_t = asyncio.create_task(_ticker())
            worker_t = asyncio.create_task(run_worker(state))
        if state.timed_out:
            return
        result = state.result
        collected_steps = state.collected_steps

        # Iter 331 — founder-reported prod crash on long pasted inputs:
        # "'NoneType' object has no attribute 'get'" surfaced as the
        # chat reply. Any pipeline branch that lands a non-dict (None)
        # result must degrade into the empty-content fallback below,
        # never crash the stream.
        if not isinstance(result, dict):
            logger.warning("chat_stream: pipeline returned %s instead of dict — "
                           "engaging fallback", type(result).__name__)
            result = {"content": "", "error": "pipeline returned no result"}

        # Iter 51 — SSE Task Progress Streamer.
        # When the worker auto-enqueued a Mode C task (Mode D→C handoff,
        # or any future flow that lands a `task_id` on the result), surface
        # it to the frontend BEFORE meta/content streaming so the chat
        # bubble can pin the live ShipStatusCard without waiting for the
        # full text reply.
        handoff_task_id = result.get("task_id") if isinstance(result, dict) else None
        handoff_project_id = result.get("project_id") if isinstance(result, dict) else None
        if handoff_task_id:
            yield (
                "data: " + json.dumps({
                    "type": "task_handoff",
                    "task_id": handoff_task_id,
                    "project_id": handoff_project_id,
                    "source": sanitize_provider_for_user(result.get("provider")) or "auto_handoff",
                }) + "\n\n"
            )

        content = result.get("content", "") or ""
        provider = result.get("provider", "") or ""
        mode = _detect_mode(body.prompt)
        from services.llm import temperature_for
        temperature = temperature_for(mode)

        # 2026-09-08 — Turn-Completion Contract: six named failure
        # modes (see MASTER PROMPT table), each with its own visible
        # recovery action — never a silent fallback swallowed into
        # plain apology text. Captured BEFORE the empty-content
        # fallback below rewrites `content`, so the real error is
        # still on `done_payload` even once the user-facing text is
        # a friendly message.
        _hard_error = result.get("error") or None
        _failure_mode = _classify_failure_mode(_hard_error, result) if _hard_error else None
        # A turn that ran out of steps is "partial", not an error, but the
        # client must still be told WHY (this must not depend on the
        # INTERACTION_CONTRACT_V1 flag, which is off by default). Only
        # this one known tag is forwarded from the orchestrator result.
        if not _failure_mode:
            _failure_mode = _forwardable_failure_mode(result)

        # Iter 212m-155 — SAFETY NET against silent SSE close.
        # On PROD, the agentic tier occasionally returned an empty
        # `content` (caused by upstream LLM throttle / mid-loop bail
        # / no-tools-needed branch that produced no text).  The
        # streaming loop below then yielded zero token frames and
        # the user was stuck on "thinking…" forever.  We now emit a
        # graceful fallback so the bubble always has something to
        # render — even when the upstream pipeline failed silently.
        if not content.strip():
            _fb_reasons = []
            _fb_err = result.get("error") or result.get("warning")
            if _fb_err:
                _fb_reasons.append(str(_fb_err)[:160])
            if result.get("tool_calls_run", 0) == 0 and (result.get("iterations", 0) or 0) > 0:
                _fb_reasons.append("the model decided no tools were needed")
            _tier_hint = result.get("tier") or (result.get("intent") or {}).get("tier") or "agentic"
            content = (
                f"_(I wasn't able to produce a reply for this {_tier_hint} request"
                + (f": {_fb_reasons[0]}" if _fb_reasons else ".")
                + " Please rephrase or try again — the chat itself is healthy.)_"
            )
            logger.warning(
                "chat_stream: empty content fallback used (tier=%s tool_calls_run=%s iters=%s)",
                _tier_hint, result.get("tool_calls_run"), result.get("iterations"),
            )

        # 2026-08-21 — cold-start / recall-mismatch mitigation. See
        # services/response_confidence.py. Must run BEFORE the token
        # stream loop below so the user never sees the mismatched
        # content stream in — swapping it after streaming has begun
        # is too late. 2026-08-22 — hardened with a quiet auto-retry
        # (layer d) and verbose real-log observation (founder ask)
        # before falling back to the canned message. Extracted to
        # retries.py (2026-09-08 StreamState refactor) — mechanical
        # move, same side effects now land on `state.*`.
        if not result.get("awaiting_scope_confirmation"):
            content, provider = await run_confidence_gate(state, content, provider)

        # 2026-08-28 · NEW P0 Task 2 — final defense-in-depth (see
        # chat_send's identical comment for the full rationale).
        # 2026-09-04 — consolidated into ONE shared helper.
        #
        # 2026-02 — Context-Confusion fix Part D: this call plus the
        # leak-strip/length-cap/business-voice passes that used to be
        # hand-copied separately here AND in turn.py are now ONE
        # shared, traced pipeline (`run_rendering_pipeline`,
        # chat_helpers.py) — the exact same call turn.py makes, so
        # the two call sites can never silently drift out of
        # order/sync.
        # 2026-10 — C1 fix: same scan-findings grounding fold as
        # turn.py's chat_send path (see chat_helpers.
        # scan_findings_context_for_grounding's docstring).
        _scan_ctx = await scan_findings_context_for_grounding(body.project_id)
        # CitationGuard (below) must verify the model's ACTUAL draft,
        # not the rendered text: run_rendering_pipeline's business
        # voice filter rewrites every `*.py` path to "that file"
        # (services/business_voice_filter.py) BEFORE the guard runs,
        # so the guard's path check — which only matches paths with a
        # file extension — could never fire on a customer turn and its
        # correction/retry path was dead code. Save the pre-render
        # draft here (post confidence gate, pre render) for the guard.
        _content_before_render = content
        content, _render_trace = await run_rendering_pipeline(
            body.prompt or "", content, state.prior_fix_signal,
            retrieved_context_for_grounding(extra_sys, result) + "\n" + _scan_ctx,
            skip=bool(result.get("_skip_output_guards")),
            tool_calls_run=result.get("tool_calls_run", 0) if isinstance(result, dict) else 0,
            session_id=body.session_id, user_id=user_id,
            plain_english_active=_plain_english_active,
            ora_panel=getattr(body, "ora_panel", False),
        )
        _leak_stripped = _render_trace["leak_stripped"]
        _length_capped = _render_trace["length_capped"]
        _output_guard_ref_id = _render_trace["output_guard_ref_id"]


        # Part B3 enforcement — deterministic override, placed as the
        # ABSOLUTE LAST content-mutating step (mirrors turn.py's
        # identical fix). Confirmed live: run_confidence_gate /
        # apply_output_guards / business_voice_filter above can each
        # independently rewrite `content` back into the exact
        # clarifying-question class this gate exists to prevent, with
        # zero awareness of required_read_gate — worker.py's earlier
        # attempt to enforce this (right after _run_orchestrator, now
        # removed) ran too early and got overwritten by these same
        # guards. This MUST be the true last word before streaming.
        if state.required_read_gate and not result.get("awaiting_scope_confirmation"):
            from services.required_tool_gate import enforce_required_read_gate
            content = enforce_required_read_gate(state.required_read_gate, content)
            # 2026-02 round-4 — see turn.py's identical fix: this
            # gate's read happens outside the orchestrator's own
            # tool-dispatch loop, so append it to result["tool_calls"]
            # so B1's persisted trace (log_task_chain below) reflects
            # the read that actually happened.
            _gate_tcr = state.required_read_gate.get("tool_call_record")
            if _gate_tcr and isinstance(result, dict):
                result["tool_calls"] = (result.get("tool_calls") or []) + [_gate_tcr]

        from services.interaction_contract import strip_write_offer
        content = strip_write_offer(body.prompt, content, force=answers_only(body))
        meta = {"meta": True, "session_id": body.session_id,
                "provider": sanitize_provider_for_user(provider) or "ORA", "mode": mode, "temperature": temperature,
                "thinking_s": round(_t.monotonic() - state.t_start, 1),
                "tool_calls_run": result.get("tool_calls_run", 0),
                "low_confidence": state.low_confidence,
                "bail_reason": state.bail_reason,
                "ship_suppressed": state.ship_suppressed}
        yield f"data: {json.dumps(meta)}\n\n"

        # P1/L2 — the token loop below used to re-slice the finished
        # reply into 6-char frames with a 12 ms sleep between them
        # (~2 ms/char of pure pacing delay AFTER the model finished).
        # It now yields `_emit_content_tokens` frames (512 chars, no
        # sleep) as fast as the transport allows. The mid-stream-drop
        # try/finally is unchanged: `i` still counts emitted chars
        # so a torn-down stream persists exactly what the user saw.
        i = 0
        # 2026-09-08 — Turn-Completion Contract, Section 5 (stream
        # state persistence). Before this fix, a genuine mid-stream
        # drop (client closes the tab / network dies while tokens are
        # still being emitted) meant NOTHING downstream ever ran —
        # `_persist_turn` sits AFTER this loop, so the partial content
        # the user had already read was silently discarded and a page
        # reload showed nothing for that turn at all. The try/finally
        # below persists whatever was actually emitted, marked
        # `interrupted: True`, even when this loop is torn down mid-
        # way by GeneratorExit/CancelledError on a real client drop.
        _mid_stream_dropped = False
        try:
            async for chunk in _emit_content_tokens(content):
                yield f"data: {json.dumps({'token': chunk})}\n\n"
                i += len(chunk)
        except (asyncio.CancelledError, GeneratorExit):
            _mid_stream_dropped = i < len(content)
            raise
        finally:
            if _mid_stream_dropped:
                _emitted_so_far = content[:i]
                logger.warning(
                    "chat_stream: mid-stream drop after %d/%d chars — "
                    "persisting partial as interrupted", i, len(content),
                )
                try:
                    await _persist_turn(
                        user_id, body.session_id or "", body.prompt,
                        _emitted_so_far, provider, watchdog=None,
                        project_id=body.project_id,
                        steps=collected_steps,
                        low_confidence=state.low_confidence,
                        ship_suppressed=state.ship_suppressed,
                        bin_ctx=bin_ctx, interrupted=True,
                        stream_state="cancelled" if _ic_enabled() else None,
                        interaction=finalize(
                            {"turn_state": "partial", "failure_mode": "network_drop_mid_stream"},
                            _emitted_so_far, prompt=body.prompt, session_id=body.session_id or "",
                            request_id=interaction_request_id,
                        ),
                        ora_panel=is_advisor,
                    )
                except Exception:
                    logger.exception("mid-stream-drop persist_turn failed")
                # INTERACTION_CONTRACT_V1 P1 — ledger terminal state: WE
                # know the outcome (cancelled by a real client drop),
                # so this is `cancelled`, not `unknown`. Never replayed
                # by a future retry (only `completed` records are).
                if _ic_enabled():
                    try:
                        from services.chat_reliability import record_cancelled
                        await record_cancelled(
                            get_db(), request_id=interaction_request_id,
                            reason="network_drop_mid_stream",
                            partial_content=_emitted_so_far,
                            tool_calls_run=(result.get("tool_calls_run", 0) if isinstance(result, dict) else 0),
                        )
                    except Exception:
                        logger.debug("chat_reliability record_cancelled skipped (mid-stream drop)")
                # 2026-09-08 — task-chain logging. Awaited directly (not
                # create_task) — the enclosing generator is already being
                # torn down by CancelledError/GeneratorExit here, so a
                # detached task would race the event loop shutdown.
                try:
                    from services.task_chain_logging import log_task_chain
                    from services.tool_failure_evidence import turn_tool_calls
                    await log_task_chain(
                        get_db(), user_id=user_id, session_id=body.session_id or "",
                        project_id=body.project_id, user_prompt=body.prompt or "",
                        tool_calls=turn_tool_calls(result),
                        final_response=_emitted_so_far, turn_state="partial",
                        failure_mode="network_drop_mid_stream",
                        sequential_thoughts=(result.get("sequential_thoughts") if isinstance(result, dict) else None) or [],
                    )
                except Exception:
                    logger.debug("task_chain logging skipped (mid-stream drop)")

        # Maxx mode: emit a stream marker, then run watchdog and emit result
        # Iter 161 — when `body.mode == "maxx"` Claude has ALREADY written
        # the code (use_code_model forces Claude inside orchestrator), so
        # running the Emergent watchdog on top is duplicate work and just
        # adds the misleading "Watchdog · passed 8/18" pill on a reply
        # that didn't need it. We keep the watchdog path alive ONLY for
        # legacy clients that still set maxx_mode without the new mode
        # pill — those exist in the wild from older cached bundles.
        watchdog = None
        is_new_maxx_pill = (body.mode or "").lower() == "maxx"
        if body.maxx_mode and content.strip() and not is_new_maxx_pill:
            yield f"data: {json.dumps({'watchdog_pending': True})}\n\n"
            watchdog = await call_emergent_watchdog(content)
            yield f"data: {json.dumps({'watchdog': watchdog})}\n\n"
            provider = (provider or "deepseek") + "+emergent-watchdog"

        # Iter 212m-154 — non-blocking quality scoring.  Fire-and-forget
        # AFTER the user has seen their reply.  Writes to quality_scores
        # collection and raises drift alerts when avg drops sharply.
        # Never propagates errors — wrapped in try/except inside.
        try:
            from core.quality_monitor import QualityMonitor as _QM
            asyncio.create_task(_QM(db=get_db()).score_async(
                response=content or "",
                user_message=body.prompt or "",
                tier=result.get("tier") or "agentic",
                session_id=body.session_id or "",
                tenant_id=user_id,
            ))
        except Exception:
            pass    # quality monitor never blocks the user flow

        # Iter 145 — ORA shadow-learning. For ALL users, detect
        # low-confidence AUREM replies and fire a background ORA call
        # whose output is logged (never shown) so ORA can learn
        # patterns from real weak-spots. NEVER replaces user reply.
        try:
            from services.ora_learning import maybe_log_ora_escalation
            asyncio.create_task(maybe_log_ora_escalation(
                db=get_db(),
                user_id=user_id,
                session_id=body.session_id or "",
                project_id=body.project_id,
                prompt=body.prompt or "",
                aurem_response=content or "",
                provider=provider,
            ))
        except Exception:
            pass

        # Iter 212m — Session Learning. Fire-and-forget extraction of
        # hot files + stack signals into `ora_patterns` so the next
        # turn's warm context can pre-load what this user/project
        # tends to touch. Never blocks the response path.
        try:
            from services.ora_learning import extract_session_patterns
            if body.session_id:
                asyncio.create_task(extract_session_patterns(
                    db=get_db(),
                    user_id=user_id,
                    project_id=body.project_id,
                    session_id=body.session_id,
                ))
        except Exception as e:
            # Iter 331 — fail-open stays, but silently no more.
            logger.warning(
                "ORA shadow-learning (session patterns) skipped — fail-open: %r", e)

        # ORA council log (Mode A/B only) + project brain update.
        # Fire-and-forget; never blocks user reply.
        # BUG 5 fix — Mode D (debug) and E (audit) replies were getting
        # logged as A or B which poisons the training data. Only
        # conversational modes (A/B) belong in ora_council_logs from this
        # path; Mode C uses log_code_task, Mode D/E aren't part of the
        # fine-tuning corpus.
        # Iter 331 · #3-b callsite reattach — the casual intent-gateway
        # and advisor paths label their result `mode: "chat"` (proven
        # via live Mongo before/after: council count froze at 89 while
        # extract_session_patterns kept writing). Those ARE
        # conversational turns — the label mismatch silently detached
        # this callsite for the platform's main chat path. "chat" is
        # now accepted; D/E stay excluded (they carry explicit "D"/"E").
        _classified_mode = result.get("mode") if isinstance(result, dict) else None
        if _classified_mode in (None, "A", "B", "chat"):
            try:
                from services.ora_council_logger import log_conversational
                from services.project_brain import update_brain_from_conversation
                council_mode = "B" if "aurem-handoff" in (content or "") else "A"
                _db = get_db()
                if _db is not None:
                    await log_conversational(
                        db=_db,
                        mode=council_mode,
                        user_message=body.prompt or "",
                        ora_reply=content or "",
                        user_id=user_id,
                        project_id=body.project_id,
                        low_confidence=state.low_confidence,
                    )
                    # Lightweight conversation → brain update (rejections, decisions, stack)
                    if body.project_id and body.project_id != "home":
                        asyncio.create_task(update_brain_from_conversation(
                            db=_db,
                            project_id=body.project_id,
                            user_message=body.prompt or "",
                            ora_reply=content or "",
                            mode=council_mode,
                        ))
            except Exception as e:
                # Iter 331 — fail-open stays, but silently no more.
                logger.warning(
                    "ORA shadow-learning (council log / brain update) skipped — fail-open: %r", e)

        if body.session_id:
            asyncio.create_task(
                _maybe_set_title(user_id, body.session_id, body.prompt,
                                 ora_panel=is_advisor)
            )
        tokens_remaining = await _deduct_tokens(user_id, content)
        # 2026-08-19 P0 fix — same cost-logging gap as /chat/send.
        try:
            from services.customer_cost_tracker import log_customer_chat_cost
            await log_customer_chat_cost(
                user_id=user_id, session_id=body.session_id or "",
                project_id=body.project_id, route="chat_stream",
                provider=(result.get("provider") if isinstance(result, dict) else "") or "",
                prompt_text=body.prompt,
                system_text=state.sys_for_advisor or "", output_text=content,
            )
        except Exception as e:
            logger.warning("customer chat cost log skipped (chat_stream): %r", e)

        # ─── Iter 209: Core verification foundation ──────────────────
        # CitationGuard runs as a HARD blocker on the final draft. If
        # the model referenced file paths it didn't read this turn, we
        # auto-fetch them and re-run once with the verified content
        # injected as system context. Audit log records the outcome.
        # System signals (Core 2) are forwarded to the frontend via the
        # `system_signals` field so SystemSignalBanner.jsx can render
        # typed banners — the LLM never has to describe tool errors.
        guard_triggered = False
        guard_unverified: list[str] = []
        guard_fetched:    list[str] = []
        system_signals = list(result.get("system_signals") or [])

        try:
            from services.citation_guard import CitationGuard
            _turn_tool_calls = result.get("tool_calls") or []
            # 2026-08-23 — P0 fix: this `_ctx` was missing `bin_ctx`,
            # which every repo tool (`read_repo_file` et al.) requires
            # via `_repo_ctx_from()` — see services/local_tools.py.
            # Without it, EVERY re-fetch attempt below returned
            # `_NO_BIN_CTX_ERROR` (ok=False), which enforce() then
            # reports as "FILE NOT FOUND" for paths that were, in
            # fact, correctly read earlier this same turn — causing a
            # detailed, accurate audit reply to be immediately
            # rewritten into "none of the referenced files were found
            # or accessible" for those SAME files. `bin_ctx` is
            # already built earlier in this function (see above) and
            # scoped to this user/project — reuse it here.
            _ctx = {
                "user_id":     user_id,
                "project_id":  body.project_id,
                "github_token": result.get("_github_token"),
                "bin_ctx":     bin_ctx,
            }

            async def _llm_retry(*, original_messages=None,
                                 additional_context=None,
                                 instruction=None):
                # Lightweight retry: ask the same provider for a rewrite
                # with the injection appended as a system note. Falls
                # back to returning the original draft if the call fails.
                #
                # 2026-08-19 · Customer Chat Regen fix — this called
                # `services.orchestrator.respond_text`, a function that
                # has NEVER existed anywhere in the codebase. Every real
                # retry silently hit the `except Exception: return
                # content` fallback below and returned the ORIGINAL
                # (fabricated) draft unchanged — the guard's `retried`
                # flag went True, a no-op "reset" frame fired, but the
                # customer never actually got a corrected answer.
                # `call_llm()` (services/llm) is the real, existing
                # plain single-turn completion used elsewhere in this
                # file (see `_call_groq`/`_call_deepseek` rescue chain).
                try:
                    from services.llm import call_llm  # type: ignore
                    return await call_llm(
                        messages=original_messages or [],
                        system=f"{instruction or ''}\n\n{additional_context or ''}".strip(),
                    )
                except Exception:
                    return content

            guard_out = await CitationGuard().enforce(
                response_text=_content_before_render,
                tool_calls=_turn_tool_calls,
                ctx=_ctx,
                llm_caller=_llm_retry,
                original_messages=result.get("messages") or [],
            )
            if guard_out.get("retried"):
                guard_triggered  = True
                guard_unverified = guard_out["guard"]["unverified_paths"]
                guard_fetched    = list((guard_out.get("fetched") or {}).keys())
                # Re-emit the rewritten content as a single token frame
                # so the frontend overwrites the (hallucinated) draft.
                content = guard_out["text"]
                yield f"data: {json.dumps({'token': content, 'reset': True})}\n\n"

                # 2026-08 — Fabrication learning loop. Log every real
                # CitationGuard trigger (fire-and-forget, never blocks
                # the response) so recurring per-project patterns can
                # surface a caution on future turns.
                try:
                    from services.ora_fix_learning import record_fabrication_incident
                    _db_fab = get_db()
                    asyncio.create_task(record_fabrication_incident(
                        _db_fab, source="customer_chat",
                        project_id=body.project_id, route="chat_stream",
                        user_prompt=body.prompt, unverified_paths=guard_unverified,
                        corrected=True, user_id=user_id,
                    ))
                except Exception as _fabrec_err:
                    logger.warning("fabrication incident record skipped: %r", _fabrec_err)
        except Exception as _guard_err:
            logger.warning("citation_guard skipped: %r", _guard_err)

        # 2026-08-19 · Customer Chat Regen — `_persist_turn` used to run
        # BEFORE the CitationGuard block above, so a fabricated file path
        # that got auto-corrected still landed in Mongo verbatim. The
        # live viewer saw the fix (via the `reset: True` token frame
        # above); a page refresh (GET /chat/history) showed the
        # ORIGINAL, uncorrected draft. Persisting `content` here
        # (post-guard) closes that gap.
        interaction = finalize(result, content, prompt=body.prompt,
                               session_id=body.session_id or "", request_id=interaction_request_id,
                               low_confidence=state.low_confidence)
        if interaction:
            result["turn_state"] = interaction["turn_state"]
            result["continue_available"] = interaction["continue_available"]
        # INTERACTION_CONTRACT_V1 P1 — stream-state enum (started →
        # streaming → complete/cancelled/unknown), replacing the sole
        # boolean `interrupted` flag for this normal-completion path.
        # The transport DID finish (we're about to yield `done: true`
        # below) regardless of whether the CONTENT itself is a
        # success/error/partial turn_state — a worker-level `error`
        # event (see watchdog.py's `ev["type"]=="error"` branch) means
        # we can't positively confirm no tool side effect happened
        # before the error, so that specific case is `unknown`, not
        # `complete`.
        _stream_state = "unknown" if _hard_error else "complete"
        await _persist_turn(user_id, body.session_id or "",
                            body.prompt, content, provider, watchdog=watchdog,
                            project_id=body.project_id,
                            shipped_task_id=handoff_task_id,
                            steps=collected_steps,
                            low_confidence=state.low_confidence,
                            ship_suppressed=state.ship_suppressed,
                            bin_ctx=bin_ctx, interaction=interaction,
                            stream_state=_stream_state if _ic_enabled() else None,
                            ora_panel=is_advisor,
                            tier=(result or {}).get("tier"),
                            scope_confirmation={
                                "proposal_id": result["scope_confirmation_proposal_id"],
                                "awaiting": True,
                                "prompt": result.get("scope_confirmation_prompt"),
                                "summary": result.get("scope_confirmation_summary"),
                            } if result.get("awaiting_scope_confirmation") else None)
        # INTERACTION_CONTRACT_V1 P1 — ledger terminal state. See
        # services/chat_reliability.py: only a `completed` record with
        # a non-"error" turn_state is ever replayed by a future retry.
        if _ic_enabled():
            try:
                from services.chat_reliability import record_completed, record_unknown
                _final_turn_state = result.get("turn_state") or ("error" if _hard_error else "success")
                if _stream_state == "unknown":
                    await record_unknown(
                        get_db(), request_id=interaction_request_id,
                        reason=str(_hard_error)[:300],
                    )
                else:
                    await record_completed(
                        get_db(), request_id=interaction_request_id,
                        content=content, provider=provider,
                        tool_calls_run=result.get("tool_calls_run", 0),
                        turn_state=_final_turn_state,
                        scope_confirmation={
                            "awaiting_scope_confirmation": True,
                            "scope_confirmation_proposal_id": result["scope_confirmation_proposal_id"],
                            "scope_confirmation_prompt": result.get("scope_confirmation_prompt"),
                            "scope_confirmation_summary": result.get("scope_confirmation_summary"),
                        } if result.get("awaiting_scope_confirmation") else None,
                    )
            except Exception:
                logger.debug("chat_reliability ledger record skipped (normal completion)")

        # 2026-09-08 — Chain-of-thought pattern analysis (structured,
        # not raw). Fire-and-forget, same convention as the audit_log/
        # quality_monitor calls elsewhere in this function — never
        # blocks the user's response.
        try:
            from services.task_chain_logging import log_task_chain, log_unverified_tool_claims
            from services.tool_failure_evidence import turn_tool_calls
            _tc_turn_state = "error" if _hard_error else (result.get("turn_state") or "success")
            asyncio.create_task(log_task_chain(
                get_db(), user_id=user_id, session_id=body.session_id or "",
                project_id=body.project_id, user_prompt=body.prompt or "",
                tool_calls=turn_tool_calls(result), final_response=content,
                turn_state=_tc_turn_state, failure_mode=_failure_mode,
                sequential_thoughts=result.get("sequential_thoughts") or [],
            ))
            asyncio.create_task(log_unverified_tool_claims(
                get_db(), user_id=user_id, session_id=body.session_id or "",
                project_id=body.project_id,
                claims=result.get("unverified_tool_claims_blocked") or [],
            ))
        except Exception as _tc_exc:
            logger.debug("task_chain logging skipped (chat_stream): %r", _tc_exc)

        # Fire-and-forget audit row — never block the response.
        try:
            from services.audit_log import record_turn
            asyncio.create_task(record_turn(
                user_id=user_id,
                project_id=body.project_id,
                tools_called=[
                    f"{(tc.get('tool') or tc.get('name') or '?')}:" +
                    str((tc.get('args') or tc.get('arguments') or {}).get('path', ''))
                    for tc in (result.get("tool_calls") or [])
                ],
                citation_guard_triggered=guard_triggered,
                citation_guard_paths_fetched=guard_fetched,
                citation_guard_unverified=guard_unverified,
                system_signals_emitted=[s.get("signal") for s in system_signals if s.get("signal")],
                llm_model=provider or "",
                response_tokens=len((content or "").split()),
                was_retry=guard_triggered,
                # 2026-08-27 — P2 audit-spine: leak-stripped + recall-
                # candidate events, reusing this existing `ora_audit`
                # row (no new collection). `_leak_stripped` only fires
                # when the output_guard net actually removed a
                # machinery token this turn; `recall_candidate` mirrors
                # the A0 council-recall counter so an admin can query
                # "how many turns pulled in past-answer recall".
                extra={
                    "leak_stripped": bool(_leak_stripped),
                    "length_capped": bool(_length_capped),
                    "recall_candidate": bool(_council_recalled),
                    "council_recalled_count": int(_council_recalled or 0),
                },
            ))
        except Exception as _aud_err:
            logger.warning("audit_log skipped: %r", _aud_err)

        done_payload = {
            "done": True,
            **({"interaction": interaction} if interaction else {}),
            "provider": sanitize_provider_for_user(provider) or "ORA",
            "session_id": body.session_id,
            "tokens_remaining": tokens_remaining,
            # 2026-08-27 · P5 — was `bool(result.get("council"))`,
            # which coerced a real council label (e.g. "B") into a
            # bare boolean the frontend then rendered verbatim as
            # "via Council true". Pass the real value (letter/label
            # or None) through unchanged.
            "council": result.get("council"),
            # 2026-09 · D2/D3 — surfaces checkout_url / upgrade_url /
            # quota_exceeded so ChatPanel/MessageBubble can render a
            # working "Unlock Pro" CTA instead of a dead-end text
            # mention buried in the reply.
            "meta": result.get("meta") or {},
            "low_confidence": state.low_confidence,
            "ship_suppressed": state.ship_suppressed,
            # Iter 212m-171 — Scope Badge echo (see /chat/send).
            "repo_owner": getattr(bin_ctx, "repo_owner", None) if bin_ctx else None,
            "repo_name":  getattr(bin_ctx, "repo_name", None)  if bin_ctx else None,
            "branch":     getattr(bin_ctx, "branch", None)     if bin_ctx else None,
            # Iter 212m-49 — provenance of the last LLM hop. The frontend
            # surfaces a "⚡ free mode" pill in the chat header when this
            # turn was served by the Groq emergency fallback (i.e. both
            # the primary OpenRouter call AND every free-tier candidate
            # failed). `is_emergency=False` means OpenRouter served it
            # normally and the pill stays hidden.
            "llm_provenance": sanitize_provenance_for_user(_safe_provenance()),
            # Iter 85 — paths the model actually read this turn.
            # Frontend uses this to enforce ABSOLUTE NEGATIVE rule (d):
            # any path inside the ```aurem-handoff fence that is NOT in
            # this set is a fabricated citation, so the Ship button is
            # suppressed.
            "verified_paths": result.get("verified_paths") or [],
            # Iter 119 — web sources (URLs the model actually fetched via
            # Tavily / Firecrawl / fetch_url). Frontend renders these as
            # 🌐 citation chips below the assistant message so users can
            # one-click verify external claims.
            "web_sources": result.get("web_sources") or [],
            # Iter 209 — typed tool-failure signals + citation-guard meta.
            "system_signals":          system_signals,
            "citation_guard_triggered": guard_triggered,
            # Iter 212m-78 — duplicate the Council recall counter on
            # the done frame so refresh flows + retry handlers can
            # still surface the caption even if the client missed the
            # early `council` frame.
            "council_recalled":        int(_council_recalled or 0),
            # 2026-08-27 — mirrors chat/send's field; true when the
            # explain-only plain-English contract was injected.
            "plain_english_contract_active": bool(_plain_english_active),
            # 2026-08-27 — Output Guard net results (Phase 1).
            "leak_stripped": bool(_leak_stripped),
            "length_capped": bool(_length_capped),
            "output_guard_ref_id": _output_guard_ref_id,
            # 2026-08-23 — findings-to-fix bridge. Critical/high
            # `save_finding` calls made this turn — lets the frontend
            # show a reliable "N issues found" teaser instead of
            # depending on the aurem-handoff fence to bundle them.
            "findings_saved": result.get("findings_saved_this_turn") or [],
            # Item 2 (2026-08-31) — palette nudges made this turn (before/
            # after swatches rendered by PaletteNudgeBubble.jsx, no jargon).
            "palette_nudges": result.get("palette_nudges") or [],
            # 2026-09-08 — Turn-Completion Contract (root fix for 3
            # separate silent-idle bugs — see orchestrator.py's module
            # comment above _is_intent_only_announcement). A turn may
            # only end in one of three states: "success" (real result
            # delivered), "error" (see error/failure_mode below, with
            # a recovery action), or "partial" (continue_available is
            # True — the frontend must render a working Continue
            # action, never let this go silent).
            "turn_state": ("error" if _hard_error else (result.get("turn_state") or "success")),
            "continue_available": bool(result.get("continue_available")) and not _hard_error,
            "error": _hard_error,
            **({
                "awaiting_scope_confirmation": True,
                "scope_confirmation_proposal_id": result["scope_confirmation_proposal_id"],
                "scope_confirmation_prompt": result.get("scope_confirmation_prompt"),
                "scope_confirmation_summary": result.get("scope_confirmation_summary"),
            } if result.get("awaiting_scope_confirmation") else {}),
            "failure_mode": _failure_mode,
            "recovery_action": _RECOVERY_ACTION_FOR_MODE.get(_failure_mode) if _failure_mode else None,
        }
        logger.info(
            "R10_TIMING turn_done total_dur=%.2fs session=%s tool_calls=%s",
            time.monotonic() - _r10_turn_t0, body.session_id,
            done_payload.get("tool_calls_run"),
        )
        yield f"data: {json.dumps(done_payload)}\n\n"

    _pg_elapsed = _pg_time.monotonic() - _pg_t0
    if _pg_elapsed > 15:
        logger.warning(
            "chat_stream PRE-GEN SLOW: %.1fs before StreamingResponse "
            "(user=%s project=%s prompt=%.60s)",
            _pg_elapsed, user_id, _pid_stream, (body.prompt or ""),
        )
    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


