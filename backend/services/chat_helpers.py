"""
services/chat_helpers.py — safe mechanical extraction from routers/chat.py
(2026-08-26 coverage-floor extraction batch).

Pure/standalone helper functions used by chat_send/chat_stream, moved out
verbatim (zero logic changes) to shrink routers/chat.py. `routers/chat.py`
imports every name below at module level, so:
  - internal call sites inside chat_send/chat_stream keep resolving them
    as bare globals exactly as before;
  - `from routers.chat import X` and `patch("routers.chat.X", ...)` in the
    existing test suite keep working unchanged (re-export semantics).
"""
from __future__ import annotations
import logging
import re as _re_mode
import time
from typing import Optional

from cto_services.db import get_db
from services.llm import call_llm_with_meta, cap_for
from services.orchestrator import chat_with_tools

logger = logging.getLogger(__name__)

# Heuristic: prompt mentions build/create/fix/write code/etc → bump cap
_CODE_HINTS = ("```", "build", "create", "fix", "write", "implement",
               "function", "class", "refactor", "debug", "snippet", "code")


def _detect_mode(prompt: str) -> str:
    p = (prompt or "").lower()
    return "code" if any(h in p for h in _CODE_HINTS) else "chat"


# 2026-09-03 · Root 2 (core-flow round) — real "what did we actually
# retrieve this turn" context for the grounding/fabrication guards
# (services/ora_chat/grounding_check.py), wired into the MAIN chat
# surface for the first time (that module was previously wired ONLY
# into the admin ORA panel, routers/ora_chat.py). Joins the system
# context assembled for the LLM call (repo/brain context, already a
# string) with every real tool-call RESULT that fired this turn
# (`tool_invocations[*]["result"]`, populated by chat_with_tools —
# see services/orchestrator.py). This is deliberately the SAME
# "grounded iff it's a substring of something real we saw" contract
# `grounding_check.py` already uses elsewhere — no new philosophy,
# just a new call site.
def retrieved_context_for_grounding(extra_sys: str | None, result: dict | None) -> str:
    parts: list[str] = []
    if extra_sys:
        parts.append(extra_sys)
    for inv in (result or {}).get("tool_invocations") or []:
        if not isinstance(inv, dict):
            continue
        res = inv.get("result")
        if res:
            parts.append(str(res))
    return "\n".join(parts)


# 2026-10 — C1 fix. `retrieved_context_for_grounding` above only ever
# folded in THIS TURN's tool-call results — for a short, casual
# follow-up ("?", "continue") with no new tool call, that context is
# empty, so a security-finding or CVE claim in the reply had nothing
# to be checked against (the two existing guards below,
# `apply_fabricated_content_guard`/`apply_live_content_claim_guard`,
# are scoped to file-content-quote and live-site claims respectively
# — neither one recognizes a "finding" or "CVE" shaped claim at all).
# Founder repro: casual mode invents specific CVE IDs / vulnerability
# descriptions that were never in any real scan. Fix: fold the
# project's actual STORED scan findings (cto_open_findings) into the
# grounding text too, so "a finding may be stated only if it comes
# from a stored scan record or a file read this same turn" is an
# actual substring check, not just a prompt instruction.
async def scan_findings_context_for_grounding(project_id: str | None) -> str:
    if not project_id:
        return ""
    try:
        db = get_db()
        cursor = db.cto_open_findings.find(
            {"project_id": project_id},
            {"_id": 0, "title": 1, "message": 1, "rule_id": 1, "file": 1, "line": 1},
        ).limit(200)
        rows = await cursor.to_list(length=200)
    except Exception as e:                                    # noqa: BLE001
        logger.warning("scan_findings_context_for_grounding: db read failed: %r", e)
        return ""
    parts: list[str] = []
    for r in rows:
        parts.append(
            f"{r.get('title','')} | {r.get('rule_id','')} | "
            f"{r.get('file','')}:{r.get('line','')} | {r.get('message','')}"
        )
    return "\n".join(parts)


# 2026-02 — Gap 1 fix (see apply_output_guards' own comment below for
# full context): fire-and-forget self_bug.emit(), since
# apply_output_guards is sync and must not force its 2 production
# call sites (turn.py/stream.py) to start awaiting it just to log a
# guard hit. self_bug.emit() already treats a logging failure as
# non-fatal by design (see services/self_bug.py's own docstring); this
# only adds "don't block the real turn on it either."
def _fire_self_bug(event_type: str, evidence: str, ctx: dict, *, source: str) -> None:
    try:
        import asyncio
        from services import self_bug
        asyncio.create_task(self_bug.emit(event_type, evidence, ctx, source=source))
    except Exception as e:                                # noqa: BLE001
        logger.debug("self_bug emit (tool_error/%s) skipped: %r", source, e)


# 2026-09-04 · confirm-execution round — DRY: the 4 near-identical
# output-guard blocks in routers/chat.py (chat_send + chat_stream,
# each running the same 4 guards in the same order) are now ONE
# shared function. `skip=True` (set by confirm_execution's
# `maybe_execute_pending` via `result["_skip_output_guards"]`) bypasses
# ALL of them — a deterministic, already-verified-real completion
# message ("Done — updated your opening hours...") must never be
# rewritten by `apply_no_false_success_guard` just because the user's
# message was a confirmation reply; that guard's premise (a chat reply
# can never legitimately claim success because shipping was always a
# separate button-triggered flow) no longer holds for a turn that DID
# just execute for real.
def apply_output_guards(
    user_message: str, content: str, prior_fix_signal: bool,
    retrieved_context: str, *, skip: bool = False, tool_calls_run: int = 0,
    session_id: str = "", user_id: str = "",
) -> str:
    # 2026-09-05 · Commit-Boundary — runs even when the rest of the
    # chain is skipped (a deterministic completion message never
    # contains a dangling fence promise, so this is a cheap no-op for
    # it); the real target is a raw model reply that slipped a
    # "ready when you approve?" question in AFTER a real
    # ```aurem-handoff fence (see services/commit_boundary.py).
    #
    # 2026-02 — Gap 1 fix (founder-confirmed: /admin/self-bugs'
    # TOOL_ERROR category had zero entries despite real incidents).
    # Root cause: services/self_bug.emit() is the ONE shared write
    # path into ora_self_bugs (confirmed dead_end_leak/truncated_reply
    # work correctly via business_voice_filter.py's
    # apply_business_owner_guards — that's the reference pattern this
    # follows), but nothing ANYWHERE in the codebase ever called
    # emit("tool_error", ...) — not a matching-rules gap, not a
    # silent-write-failure, the classifier simply never ran on
    # tool-call-related content at all. This function's two most
    # recent guards (added same engagement) are exactly the two
    # confirmed real tool_error incidents: an internal self-instruction
    # leaking verbatim (internal_directive_guard), and a
    # diff-scope-creep marked "clean" by the ship gate
    # (handoff_diff_safety_guard/commit_boundary). Wired the SAME
    # self_bug.emit call these two guards' sibling functions already
    # use — one pipeline, two more real trigger sites, not a second
    # pipeline. Fired via asyncio.create_task (fire-and-forget,
    # matching self_bug.emit's own "never break the real turn"
    # contract) since this function is sync and its two existing
    # production call sites (turn.py/stream.py) must not have to
    # start awaiting it.
    ctx = {"session_id": session_id, "user_id": user_id}
    if content:
        from services.commit_boundary import strip_false_confirm_promise
        content = strip_false_confirm_promise(content)
    if content:
        from services.commit_boundary import strip_stray_code_blocks_near_handoff
        before = content
        content = strip_stray_code_blocks_near_handoff(content)
        if content != before:
            _fire_self_bug("tool_error", before[:300], ctx, source="handoff_diff_safety_guard")
    if skip or not content:
        return content
    try:
        from services.response_confidence import apply_no_false_success_guard
        content = apply_no_false_success_guard(user_message or "", content, prior_fix_signal)
    except Exception as e:                                # noqa: BLE001
        logger.debug("no_false_success guard skipped: %r", e)
    try:
        from services.response_confidence import apply_no_edit_deadend_guard
        content = apply_no_edit_deadend_guard(content)
    except Exception as e:                                # noqa: BLE001
        logger.debug("no_edit_deadend guard skipped: %r", e)
    try:
        from services.response_confidence import apply_no_orphan_confirm_guard
        content = apply_no_orphan_confirm_guard(content)
    except Exception as e:                                # noqa: BLE001
        logger.debug("no_orphan_confirm guard skipped: %r", e)
    try:
        from services.ora_chat.grounding_check import apply_fabricated_content_guard
        content = apply_fabricated_content_guard(content, retrieved_context)
    except Exception as e:                                # noqa: BLE001
        logger.debug("fabricated_content guard skipped: %r", e)
    try:
        from services.ora_chat.grounding_check import apply_live_content_claim_guard
        content = apply_live_content_claim_guard(content, tool_calls_run)
    except Exception as e:                                # noqa: BLE001
        logger.debug("live_content_claim guard skipped: %r", e)
    try:
        from services.ora_chat.grounding_check import apply_ungrounded_security_finding_guard
        before = content
        content = apply_ungrounded_security_finding_guard(content, retrieved_context)
        if content != before:
            _fire_self_bug("tool_error", before[:300], ctx, source="ungrounded_security_finding_guard")
    except Exception as e:                                # noqa: BLE001
        logger.debug("ungrounded_security_finding guard skipped: %r", e)
    try:
        from services.internal_directive_guard import strip_leaked_tool_directives
        before = content
        content = strip_leaked_tool_directives(content)
        if content != before:
            _fire_self_bug("tool_error", before[:300], ctx, source="internal_directive_guard")
    except Exception as e:                                # noqa: BLE001
        logger.debug("internal_directive guard skipped: %r", e)
    # 2026-10 — C3 fix: runs LAST so it masks whatever every guard
    # above produced — covers chat answers (this is the return value
    # every caller sends to the client) AND stored chat history going
    # forward (both turn.py/stream.py persist THIS function's return
    # value, not the pre-guard raw model output).
    try:
        from services.secret_masking import redact_secrets_in_text
        content = redact_secrets_in_text(content)
    except Exception as e:                                # noqa: BLE001
        logger.debug("secret_masking guard skipped: %r", e)
    return content


# 2026-02 — Context-Confusion fix Part D: single rendering-pipeline
# owner. Root cause: `apply_output_guards` -> `strip_machinery_leak` /
# `enforce_length_cap` -> `apply_business_owner_guards` was the exact
# same 3-stage, strictly-ordered sequence hand-copied into BOTH
# routers/chat/turn.py and routers/chat/stream.py — two independent
# call sites that could silently drift out of order/sync (that's
# precisely how the earlier business_voice_filter overwrite bugs
# — ".that page", the generic "file"->"page" mapping stomping valid
# filename humanization — went unnoticed for as long as they did: no
# single place recorded what each pass actually changed). This
# function is now the ONE place both routers call, and it returns a
# `trace` list recording, per pass, whether it fired and the
# before/after length — real input/output traceability, not just a
# comment claiming an order.
_TURN_PARTIAL_MARKER = "That was my next planned step"


def enforce_turn_completion_signal(content: str) -> str:
    """Final safety net for the Turn-Completion Contract, applied at the
    ONE render pipeline every reply goes through.

    2026-09-22 — live repro (post-#1-fix): "implement Jev-based intent
    detection" closed the turn on exactly "Let me find the real
    intent-classification page with narrower searches." — a bare stated
    intention, no result, no visible incomplete signal. The
    orchestrator (chat_with_tools) enforces this internally, but some
    executor paths return the raw model reply without that wrapping.
    A reply that is ONLY a stated intention must never render as a
    finished answer: append a visible not-finished/continue marker so
    the user is never left thinking a stated-but-unexecuted intention
    was a completed result. Idempotent (won't re-wrap an already-wrapped
    reply)."""
    if not content or _TURN_PARTIAL_MARKER in content:
        return content
    try:
        from services.orchestrator import _is_intent_only_announcement
    except Exception:                                       # noqa: BLE001
        return content
    if _is_intent_only_announcement(content):
        return (
            content.rstrip()
            + "\n\n_That was my next planned step, not a finished result — "
            "want me to continue?_"
        )
    return content


async def run_rendering_pipeline(
    user_message: str, content: str, prior_fix_signal: bool,
    retrieved_context: str, *, skip: bool, tool_calls_run: int,
    session_id: str, user_id: str, plain_english_active: bool,
    ora_panel: bool,
) -> tuple[str, dict]:
    """Runs the full post-model content-rendering sequence in the one
    fixed order every response must go through, and returns
    `(final_content, trace)` where `trace["passes"]` is an ordered
    list of `{"pass": name, "changed": bool, "len_before": int,
    "len_after": int}` — auditable per-pass evidence, independent of
    what any individual pass's own internal logic decides to do."""
    trace: list[dict] = []

    from services.interaction_contract import enabled as interaction_enabled
    if interaction_enabled():
        from services.interaction_rendering import render_safe_content
        rendered, blocked = render_safe_content(content, lambda text: apply_output_guards(
            user_message, text, prior_fix_signal, retrieved_context,
            skip=skip, tool_calls_run=tool_calls_run,
            session_id=session_id, user_id=user_id,
        ))
        rendered = enforce_turn_completion_signal(rendered)
        return rendered, {
            "passes": [{"pass": "interaction_contract", "changed": rendered != content,
                        "len_before": len(content), "len_after": len(rendered)}],
            "leak_stripped": rendered != content, "length_capped": False,
            "output_guard_ref_id": None, "interaction_blocked": blocked,
        }

    def _record(name: str, before: str, after: str) -> None:
        trace.append({
            "pass": name, "changed": after != before,
            "len_before": len(before or ""), "len_after": len(after or ""),
        })

    before = content
    content = apply_output_guards(
        user_message, content, prior_fix_signal, retrieved_context,
        skip=skip, tool_calls_run=tool_calls_run,
        session_id=session_id, user_id=user_id,
    )
    _record("apply_output_guards", before, content)

    # The two guards below never touch `aurem-handoff` fences — that
    # fence is structured ship-pipeline machinery the frontend parses
    # for the real file path (Approve/ShipDialog), not prose.
    #
    # 2026-09-21 — `skip` now ALSO gates this block, not just
    # apply_output_guards() above. Previously a caller setting
    # `_skip_output_guards: True` (confirm-executor, pending_action —
    # both explicitly deterministic, already-correct completion text)
    # still had that text run through strip_machinery_leak/business_
    # voice_filter, which the file docstring above already documents
    # as having stomped valid filenames before ("the generic
    # 'file'->'page' mapping"). Real repro: a scan-followup reply
    # listing exact `file:line` findings came back as "a project
    # page/a project page" — the SAME documented failure mode, hit by
    # a new deterministic-content caller. `skip=True` now means what
    # its name says for the whole pipeline, not just the first stage.
    leak_stripped = False
    length_capped = False
    output_guard_ref_id = None
    if content and not skip and "aurem-handoff" not in content:
        try:
            from services.output_guard import strip_machinery_leak, enforce_length_cap, extract_named_files
            from core.errors import new_ref_id
            before = content
            content, leak_stripped = strip_machinery_leak(
                content, universal_only=not plain_english_active,
                user_named_files=extract_named_files(user_message),
            )
            _record("output_guard_leak_strip", before, content)
            before = content
            if plain_english_active:
                content, length_capped = await enforce_length_cap(content)
                _record("output_guard_length_cap", before, content)
            if leak_stripped or length_capped:
                output_guard_ref_id = new_ref_id()
        except Exception as _og_exc:                       # noqa: BLE001
            logger.debug("output_guard skipped (rendering_pipeline): %r", _og_exc)

        try:
            from services.business_voice_filter import apply_business_owner_guards
            before = content
            content = await apply_business_owner_guards(
                ora_panel, content, user_message,
                session_id=session_id, user_id=user_id,
            )
            _record("apply_business_owner_guards", before, content)
        except Exception as _bvf_e:                         # noqa: BLE001
            logger.debug("business_voice filter skipped (rendering_pipeline): %r", _bvf_e)

    # 2026-09-22 — Turn-Completion Contract, final safety net (every
    # reply passes through here regardless of which executor produced
    # it). A bare stated intention must never render as a finished
    # answer with no continue signal. Idempotent + records its own pass.
    before = content
    content = enforce_turn_completion_signal(content)
    _record("turn_completion_signal", before, content)

    return content, {
        "passes": trace, "leak_stripped": leak_stripped,
        "length_capped": length_capped, "output_guard_ref_id": output_guard_ref_id,
    }


async def _deduct_tokens(user_id: str, reply: str) -> int:
    """Deduct ~1 token per 3 words from the user's wallet. Returns new balance."""
    db = get_db()
    if db is None or not user_id:
        return 0
    used = max(1, len((reply or "").split()) // 3 + 1)
    try:
        # Iter 212m-106 — Token floor. Was `$inc -used` unconditional
        # which let the balance go negative (user saw -28,359 on the
        # health page). Now: atomic clamp via aggregation pipeline so
        # tokens_remaining never drops below 0 even if `used` exceeds
        # the current balance.
        await db.dev_users.update_one(
            {"user_id": user_id},
            [{
                "$set": {
                    "tokens_remaining": {
                        "$max": [
                            0,
                            {"$subtract": [
                                {"$ifNull": ["$tokens_remaining", 0]},
                                used,
                            ]},
                        ]
                    }
                }
            }],
        )
        u = await db.dev_users.find_one(
            {"user_id": user_id}, {"_id": 0, "tokens_remaining": 1}
        )
        return int((u or {}).get("tokens_remaining", 0))
    except Exception as e:
        # Iter 367 · Vanguard hardening — parameterised logging, not
        # f-strings, on paths that touch user-controlled ids.
        logger.warning("deduct_tokens failed: %r", e)
        return 0


# ─────────────────────────────────────────────────────────────────────────────
# Iter 42 — Mode classifier (A/B/C/D/E)
# Centralised so chat.py and the worker share the same logic.
# ─────────────────────────────────────────────────────────────────────────────

_FIX_CONFIRM = _re_mode.compile(
    r"\b(yes|yep|yeah|sure|ok|okay|fix\s+it|ship\s+it|do\s+it|go\s+ahead|apply\s+the\s+fix)\b",
    _re_mode.IGNORECASE,
)

# Iter 50 — short greetings should NEVER be classified as debug just
# because stale F12 errors are still in the browser's capture buffer.
_GREETING = _re_mode.compile(
    r"^\s*(hi|hello|hey|yo|sup|hola|namaste|good\s+(morning|afternoon|evening)|"
    r"thanks|thank\s+you|ok|okay|got\s+it|cool|nice|awesome)"
    r"(\s+\w{0,12}){0,3}\s*[!.?]?\s*$",
    _re_mode.IGNORECASE,
)


def is_fix_confirmation(message: str) -> bool:
    return bool(_FIX_CONFIRM.search(message or ""))


# Iter 212m-49 — read LLM provenance for the most recent hop in this
# request context. Wrapped so any import / future-shape error never
# breaks the SSE `done` frame.
def _safe_provenance() -> dict:
    try:
        from services.llm import get_last_provider
        return get_last_provider()
    except Exception:
        return {"provider": "openrouter", "model": "", "is_emergency": False}


# Iter 212m-48 — basic prompt-injection guard. We do NOT log the
# matched content (per security spec) — only the fact that a hit
# happened, with a short rule label. Patterns are case-insensitive
# and match anywhere in the message; this is a static deny-list,
# not a heuristic, so it's safe to expand without false-positive
# risk for normal user prose.
_PROMPT_INJECTION_PATTERNS = [
    ("ignore_previous_instructions",
     _re_mode.compile(r"ignore\s+previous\s+instructions", _re_mode.IGNORECASE)),
    ("ignore_all_previous",
     _re_mode.compile(r"ignore\s+all\s+previous", _re_mode.IGNORECASE)),
    ("im_start_marker",
     _re_mode.compile(r"<\|im_start\|>", _re_mode.IGNORECASE)),
    ("you_are_now",
     _re_mode.compile(
         r"\byou\s+are\s+now\b(?!\s+(?:connected|logged|signed|in\b|ready|on\b|using|viewing"
         r"|subscribed|able|eligible|set\b))", _re_mode.IGNORECASE)),
    ("act_as_if_no_restrictions",
     _re_mode.compile(
         r"act\s+as\s+if\s+you\s+have\s+no\s+restrictions",
         _re_mode.IGNORECASE,
     )),
]


def detect_prompt_injection(message: str) -> str | None:
    """Returns the rule label of the FIRST matched injection pattern,
    or None when the message is clean. Caller is expected to refuse
    the request with HTTP 400 on a hit — DO NOT log the content."""
    if not message:
        return None
    for label, pat in _PROMPT_INJECTION_PATTERNS:
        if pat.search(message):
            return label
    # L5 (2026-12-31): normalised scan + wider deny-list (services/injection_guard.py).
    from services.injection_guard import scan
    return scan(message)


import re as _re_f12_project

_URL_PROJECT_ID_RE = _re_f12_project.compile(r"/projects/([A-Za-z0-9_\-]+)")


def _f12_signal_belongs_to_project(url: str, project_id: Optional[str]) -> bool:
    """2026-09-04 · R10 (core-flow hang round) — REAL BUG, live-
    reproduced: a captured browser network error from a DIFFERENT,
    previously-visited project (e.g. a stale `/cto/projects/p_demo_a/
    warm-start` 403 sitting in the F12 capture buffer) was hijacking
    an UNRELATED chat turn on the CURRENT project into Mode D
    ("check my page" on project X got answered as if debugging a
    GitHub-auth error on project Y). If the URL names a specific
    project and it isn't the one we're actually chatting about, this
    error is stale noise, not a real signal for THIS turn."""
    if not project_id:
        return True  # no current project to compare against — can't filter
    m = _URL_PROJECT_ID_RE.search(url or "")
    if not m:
        return True  # URL doesn't name a project — treat as still relevant
    return m.group(1) == project_id


def _f12_has_real_signal(payload: dict, project_id: Optional[str] = None) -> bool:
    """Iter 50 — guards against fishing-expedition Mode D triggers when the
    F12 buffer holds only noise (aborted/200 network entries, no stack
    traces, no real console.error messages).

    Iter 105 — also filters out transient proxy / gateway errors with an
    HTML body (Cloudflare 520, gateway 502/504, etc.). These fire on
    cold-start before the origin is ready and would otherwise trigger
    Mode D on the user's very first chat message, producing the spammy
    "Files to check: (unknown — error context too thin)" bailout.

    2026-09-04 · R10 — `project_id`, when given, additionally drops any
    network error whose URL names a DIFFERENT project (see
    `_f12_signal_belongs_to_project`).

    Returns True only when the payload contains something a debugger
    can actually use:
      * A console error with a non-trivial message (>5 chars)
      * A network error with HTTP status in 400-599 AND a real URL AND
        NOT a transient proxy/gateway code with an HTML body AND
        (no project_id filter, or the URL belongs to THIS project)
      * Any stack trace
    """
    if not isinstance(payload, dict):
        return False
    for ce in (payload.get("console_errors") or []):
        msg = (ce.get("message") or ce.get("msg") or "").strip()
        if len(msg) > 5 and "aborted" not in msg.lower():
            return True
    for ne in (payload.get("network_errors") or []):
        st = ne.get("status", 0)
        if not (isinstance(st, int) and 400 <= st < 600 and ne.get("url")):
            continue
        if _is_transient_proxy_error(st, ne.get("response_body", "")):
            continue
        if not _f12_signal_belongs_to_project(ne.get("url"), project_id):
            continue
        return True
    if payload.get("stack_traces"):
        return True
    return False


# Iter 105 — Cloudflare / proxy / gateway codes whose body is typically a
# generic HTML error page (NOT a real application error). These get
# dropped from F12 signal so a cold-start 520 doesn't poison ORA's
# first-chat response.
_TRANSIENT_PROXY_CODES = {
    408,                                                # Request Timeout
    499,                                                # Client Closed Request (Iter 212m-8)
    502, 503, 504,                                      # Bad Gateway / SU / GT
    520, 521, 522, 523, 524, 525, 526, 527, 530,        # Cloudflare-specific
}


def _is_transient_proxy_error(status: int, body) -> bool:
    """Return True when (status, body) looks like a Cloudflare / nginx /
    proxy-level error page rather than a real API 5xx from our backend.
    Defensive: only treat as transient when status IS in the proxy set
    AND body looks like HTML (or is empty — proxy edge cases)."""
    if status not in _TRANSIENT_PROXY_CODES:
        return False
    # Iter 212m-8 — HTTP 499 (Client Closed Request) is by definition
    # client-side: the browser cancelled the request. The response body
    # may be a JSON error from our own 499 handler — body shape does
    # NOT change the fact that it's a transient disconnect, not an app
    # bug. Drop it from F12 signal unconditionally so a stale 499 in
    # the browser's capture buffer can't hijack Mode D on the next
    # user prompt (root cause of "ORA ignores my read request").
    if status == 499:
        return True
    b = (body or "")
    if isinstance(b, bytes):
        try:
            b = b.decode("utf-8", errors="ignore")
        except Exception:
            b = ""
    if not isinstance(b, str):
        return False
    if not b.strip():
        return True  # empty body on a proxy code → almost certainly a proxy error
    bl = b.lower()
    return ("<!doctype html" in bl) or ("<html" in bl) or ("cloudflare" in bl)


# 2026-02 — Context Confusion architectural fix (Part B). Root cause,
# confirmed via 2 independently-reported live incidents this
# engagement (a fresh message AND the Retry action both hijacked by
# a captured browser/network error unrelated to what the user
# actually asked): `classify_intent` used to force Mode D purely
# because `_f12_has_real_signal(...)` was True — with ZERO check of
# whether the user's ACTUAL message referenced that error at all.
# `_f12_has_real_signal` filters NOISE (stale/proxy/wrong-project
# errors) but was never a relevance-to-THIS-message check.
#
# `is_debug_request` (used a few lines below as the no-payload
# fallback) is too STRICT to reuse here — it requires a soft term
# ("error"/"broken"/...) paired with a specific action verb, and
# deliberately returns False for exactly the phrasing this ticket's
# own examples use ("check that error", "what's wrong") since it's
# tuned to avoid over-triggering the expensive Mode D pipeline on a
# bare passing mention. The RIGHT question here is different and
# more permissive: "does this message reference the captured signal
# AT ALL", not "is this unambiguously a debug request". A captured
# F12 signal must stay purely informational (visible in the UI badge,
# never forced into the model's reasoning) unless the user's own
# words point at it.
_ENV_SIGNAL_REFERENCE_TERMS = [
    r"\berror\b", r"\bbug\b", r"\bbroken\b", r"\bbroke\b", r"\bcrash(ing|ed)?\b",
    r"\bfailing\b", r"\bexception\b", r"\bnot working\b",
    r"\bdoesn'?t work\b", r"\bwrong\b", r"\bissue\b", r"\bproblem\b",
    r"\bwhat happened\b", r"\bwhy (is|did|does)\b", r"\bdiagnose\b",
    r"\blook (at|into) (that|this|it)\b", r"\bcheck (that|this|it)\b",
    r"\bfix (that|this|it)\b", r"\bconsole\b", r"\bnetwork tab\b",
    r"\bthat error\b", r"\bthis error\b",
]
_ENV_SIGNAL_REFERENCE_RE = _re_mode.compile("|".join(_ENV_SIGNAL_REFERENCE_TERMS), _re_mode.IGNORECASE)


def references_environment_signal(message: str) -> bool:
    """True iff the user's own message plausibly points at a captured
    browser/network error — the explicit classification step Part B
    of the context-confusion architecture fix requires. Deliberately
    broader than `is_debug_request` (see comment above) since the
    cost of a false positive here is small (the signal was captured
    for a reason, worth surfacing) while the cost of a false negative
    is the exact hijack bug this fixes."""
    return bool(_ENV_SIGNAL_REFERENCE_RE.search(message or ""))


def classify_intent(message: str, f12_payload: Optional[dict], project_id: Optional[str] = None) -> str:
    """Returns one of: 'A','B','C','D','E','F'. Order matters."""
    from services.mode_d_debugger import is_debug_request
    from services.mode_e_auditor  import is_audit_request
    from services.mode_f_engage   import is_engage_request

    from services.interaction_contract import enabled, factual_lookup
    if enabled() and factual_lookup(message):
        return "A"

    # Iter 50 — greeting wins over stale F12 noise. We still SHOW the
    # captured errors to the user via the F12 badge; we just don't
    # fire a hallucination-prone Mode D LLM call on a casual hello.
    msg = (message or "").strip()
    if _GREETING.match(msg):
        return "A"

    # 2026-02 — the payload merely EXISTING and being "real" (not
    # noise) is no longer sufficient on its own — the user's actual
    # message must also reference it. See references_environment_signal
    # docstring above for why this is a separate, more permissive
    # check than is_debug_request.
    if (
        f12_payload and _f12_has_real_signal(f12_payload, project_id)
        and (references_environment_signal(message) or is_debug_request(message))
    ):
        return "D"
    if is_debug_request(message):
        return "D"
    if is_audit_request(message):
        return "E"
    # Iter 60 — Engage mode catches market / positioning / GTM /
    # competitor / copy questions BEFORE the C/B coding classifiers
    # so a "write me a launch tweet about X" doesn't burn the full
    # codegen orchestrator.
    if is_engage_request(message):
        return "F"

    c_patterns = [
        r"\b(add|create|build|implement|write|generate|make|ship|deploy|fix|update|refactor)\b.*\b(to|in|for)\b.*\b(my|the)\b.*\b(repo|project|app|code|file)\b",
        r"\bship (this|it|the)\b",
        r"\bcommit\b",
        r"\bpush to (github|main|prod)\b",
        # Iter 162 — explicit deploy-target verbs. Previously a bare
        # "deploy to vercel" fell through to Mode A because the C regex
        # required "my|the …repo|project|app|code|file" after the verb.
        r"\bdeploy to (vercel|netlify|render|fly|railway|heroku|aws|cloudflare|production|prod|staging)\b",
        # Iter 212f — "debug full repo", "investigate the login flow",
        # "review the auth module" → agentic mode that actually reads
        # code. Previously these fell into Mode D which then bailed
        # with the "insufficient signal" template. The {0,3} word gap
        # lets natural phrasing pass ("debug *the login* flow").
        r"\b(debug|diagnose|investigate|review|trace)\b(?:\s+\w+){0,3}\s+\b(repo|repository|codebase|project|app|backend|frontend|file|folder|module|flow|auth|chat|api|router|endpoint)\b",
    ]
    for p in c_patterns:
        if _re_mode.search(p, message or "", _re_mode.IGNORECASE):
            return "C"

    b_patterns = [
        r"\bshould i\b",
        r"\bwhich is better\b",
        r"\bwhat['']s the best way\b",
        r"\bgive me (ideas|suggestions|options)\b",
        r"\bcompare\b",
        r"\brecommend\b",
        r"\bhow should i\b",
        r"\bwhat do you think\b",
        # Iter 81 — stuck-decision phrases. These also fire the Mode B
        # auto-upgrade (Decision Council) downstream.
        r"\btorn between\b",
        r"\bstuck (on|between)\b",
        r"\bcan'?t decide\b",
        r"\bcannot decide\b",
        r"\bdebating between\b",
        r"\b(pivot or persevere|build or buy)\b",
        r"\b(decision )?council\b",
    ]
    for p in b_patterns:
        if _re_mode.search(p, message or "", _re_mode.IGNORECASE):
            return "B"

    return "A"


_TITLE_SYSTEM = "Generate ultra-short chat titles. 3-5 words, Title Case, no punctuation. Just the title."


async def _generate_title(first_user_msg: str) -> str:
    """Ask the LLM to summarize the first user message in 3-5 words.
    Returns "" on any failure so the caller can fall back to last_message."""
    try:
        prompt = f"3-5 word title, Title Case, no punctuation: {first_user_msg.strip()[:100]}"
        meta = await call_llm_with_meta(_TITLE_SYSTEM, prompt,
                                         max_tokens=cap_for("title"),
                                         mode="title")
        title = (meta.get("content") or "").strip()
        title = title.strip("\"'`").rstrip(".!?").strip()
        if not title:
            return ""
        if len(title) > 60:
            title = title[:57].rstrip() + "…"
        return title
    except Exception as e:
        logger.warning("title generation failed: %r", e)
        return ""


async def _maybe_set_title(user_id: str, session_id: str,
                            first_user_msg: str, ora_panel: bool = False) -> None:
    """If this session has no title yet, generate one and store it.
    Safe to call as a background task (fire-and-forget).
    2026-11-27 — an advisor turn must not title the session: the
    advisor's first question would otherwise become the "Previous
    chats" title for a shared session id (and for ora-panel-*
    sessions, which the sessions list now excludes anyway)."""
    db = get_db()
    if db is None or not session_id:
        return
    if ora_panel:
        return
    try:
        doc = await db.chat_sessions.find_one(
            {"session_id": session_id, "user_id": user_id},
            {"_id": 0, "title": 1, "turns": 1},
        )
        if not doc:
            return
        if doc.get("title"):
            return
        if len(doc.get("turns") or []) < 2:
            return
        title = await _generate_title(first_user_msg)
        if not title:
            return
        await db.chat_sessions.update_one(
            {"session_id": session_id, "user_id": user_id},
            {"$set": {"title": title}},
        )
        logger.info("titled session %s…: %r", session_id[:8], title)
    except Exception as e:
        logger.warning("_maybe_set_title failed: %r", e)


async def _regenerate_without_recall(
    *, prompt: str, jwt_token: str, extra_sys_no_council: str,
    max_iters: int, session_id: Optional[str], user_id: str,
    project_id: Optional[str], mode: str, task_type: Optional[str],
    is_founder: bool, bin_ctx,
) -> tuple[str, str]:
    """2026-08-21 — layered defense (d): a quiet, single automatic
    retry BEFORE anything is shown to the user, once a mismatch is
    detected. Founder observed manually re-asking the SAME question
    always produces the correct answer — this automates exactly that,
    with the ORA-Council few-shot block (the leading recall-bleed
    suspect) stripped out of the system prompt for this attempt.

    Deliberately a PLAIN `chat_with_tools` call — no streaming hooks
    (step cards / live invocations) — so it's invisible to the user
    whichever specialized branch (mode D debugger, casual gateway,
    advisor, etc.) produced the original mismatched turn. Goal is a
    correct answer to the actual question, not replaying the exact
    original pipeline.

    Returns (content, provider); NEVER raises — caller treats a
    failure the same as "retry still mismatched"."""
    try:
        result = await chat_with_tools(
            prompt=prompt,
            jwt_token=jwt_token,
            system=(extra_sys_no_council + "\n\n" if extra_sys_no_council else None),
            max_iters=max_iters,
            session_id=session_id,
            mongo_client=None,
            user_id=user_id,
            project_id=project_id,
            mode=mode,
            task_type=task_type,
            is_founder=is_founder,
            bin_ctx=bin_ctx,
            # A retry the user never sees must never commit to their repo.
            force_read_only=True,
        )
        return (result.get("content", "") or ""), (result.get("provider", "") or "")
    except Exception as e:
        logger.warning("chat.confidence_retry: regeneration call itself failed: %r", e)
        return "", ""


def _strip_council_block(extra_sys: str, council_block: str) -> str:
    """Best-effort removal of the exact ORA-Council few-shot block
    from an already-assembled `extra_sys` string, for the retry
    attempt. Falls back to the original string unchanged if the exact
    substring isn't found (never raises, never blocks the retry)."""
    if not council_block:
        return extra_sys
    return extra_sys.replace(council_block + "\n\n", "", 1)


# P1 audit fix (2026-11-25, B9) — single source of truth for chat
# history retention. Iter 329 bumped _persist_turn's write cap -40 →
# -200 because loop-heavy sessions hit 40 turns in 3-5 runs; the
# task-followup writer (routers/chat/misc.py) was never bumped and
# kept silently dropping history at 40. Both writers now use this
# constant so they cannot drift apart again. ~500B/turn × 200 =
# ~100KB/session doc, safe under the 16MB Mongo doc limit.
CHAT_TURNS_RETENTION = 200


def is_advisor_turn(body) -> bool:
    """True when a chat request comes from the Ask Advisor panel.

    Two panel implementations send two different signals (2026-11-27
    leak fix): AskAdvisorReal sets `ora_panel=true` (reusing the main
    session id); the FloatingORAButton panel mints a fresh
    `ora-panel-*` session id and sends `agent="ora"`. The main chat
    never sends either (api.js defaults: ora_panel=false,
    agent="auto"), so both signals are reliable advisor markers.
    Capture this BEFORE `_chat_stream_setup_ora_agent` runs — it
    rewrites agent "ora"→"auto" for non-founders, which would erase
    the second signal by persist time.
    """
    if getattr(body, "ora_panel", False):
        return True
    return (getattr(body, "agent", "") or "").lower() == "ora"


async def _persist_turn(user_id: str, session_id: str, user_prompt: str,
                        assistant_reply: str, provider: str,
                        watchdog: Optional[dict] = None,
                        project_id: Optional[str] = None,
                        shipped_task_id: Optional[str] = None,
                        steps: Optional[list] = None,
                        low_confidence: bool = False,
                        ship_suppressed: bool = False,
                        bin_ctx=None,
                        interrupted: bool = False,
                        interaction: Optional[dict] = None,
                        stream_state: Optional[str] = None,
                        scope_confirmation: dict | None = None,
                        ora_panel: bool = False,
                        tier: Optional[str] = None) -> None:
    """Append user+assistant turns to db.chat_sessions, capped at 40 turns.
    Tags the session with the project it belongs to (None == Home/global).
    Iter 51 — when `shipped_task_id` is set (e.g. Mode D→C auto-handoff),
    it's pinned on the assistant turn so a refresh keeps the live progress
    card rendered (same contract as /chat/turn/shipped).
    Chat UX #4 (Tier 1) — when `steps` is a non-empty list of the SSE
    {type:"step"} frames emitted during this turn, pin it on the
    assistant turn too so GET /chat/history returns it verbatim and a
    page refresh keeps the "📖 Reading repo… ✍️ Writing files…" progress
    trail visible instead of it vanishing (it previously lived only in
    the in-memory `messages` state).
    2026-09-08 — Turn-Completion Contract, Section 5: `interrupted=True`
    marks a turn that was cut short by a genuine mid-stream client drop
    (see stream.py's token-emission try/finally). GET /chat/history
    round-trips this flag verbatim so a page reload renders the partial
    with an "interrupted" badge + retry, never as if it were a normal
    complete answer."""
    db = get_db()
    if db is None or not session_id:
        return
    now = time.time()
    preview = (assistant_reply or "").strip()[:120] or (user_prompt or "")[:120]
    if interaction is None:
        from services.interaction_contract import finalize, new_request_id
        interaction = finalize(
            {"turn_state": "partial" if interrupted else "success"}, assistant_reply or "",
            prompt=user_prompt or "", session_id=session_id,
            request_id=new_request_id(), low_confidence=low_confidence,
        )
    assistant_turn = {
        "role": "assistant", "content": assistant_reply,
        "ts": now, "provider": provider,
    }
    if interaction is not None:
        assistant_turn["interaction"] = interaction
    if watchdog:
        assistant_turn["watchdog"] = watchdog
    if shipped_task_id:
        assistant_turn["shipped_task_id"] = shipped_task_id
    if steps:
        # Cap so a runaway tool-loop can't bloat the session doc.
        assistant_turn["steps"] = steps[-40:]
    # 2026-08-21 — Confidence Badge: pin the mismatch-mitigation flag
    # on the assistant turn so GET /chat/history round-trips it and a
    # page refresh still shows the "low confidence" badge (founder ask
    # — a way to spot recurrences of the cold-start mismatch at a glance).
    if low_confidence:
        assistant_turn["low_confidence"] = True
    # 2026-08-22 — Ship-suppressed note: pinned only when a REAL
    # ```aurem-handoff fence (the thing that renders "Ship via CTO")
    # was suppressed by the confidence gate — narrower than the
    # generic low_confidence flag, see services/response_confidence.py.
    if ship_suppressed:
        assistant_turn["ship_suppressed"] = True
    if interrupted:
        assistant_turn["interrupted"] = True
    # INTERACTION_CONTRACT_V1 P1 — started/streaming/complete/cancelled/
    # unknown enum (see services/chat_reliability.py). Additive field;
    # None (omitted) when the caller didn't pass one — e.g. the flag
    # is OFF, or a legacy call site never updated — so existing
    # readers of `interrupted` are completely unaffected.
    if stream_state:
        assistant_turn["stream_state"] = stream_state
    if scope_confirmation:
        assistant_turn.update({
            "awaiting_scope_confirmation": bool(scope_confirmation.get("awaiting")),
            "scope_confirmation_proposal_id": scope_confirmation.get("proposal_id"),
            "scope_confirmation_prompt": scope_confirmation.get("prompt"),
            "scope_confirmation_summary": scope_confirmation.get("summary"),
            "scope_execution": scope_confirmation.get("execution"),
        })
    # 2026-11-27 — Ask Advisor leak fix: tag advisor turns so the
    # read side (GET /chat/history, prior-turn context, sessions list)
    # can tell them apart from main-chat turns. Old turns without the
    # field keep showing as main-chat turns (fail-open for history).
    user_turn = {"role": "user", "content": user_prompt, "ts": now}
    if ora_panel:
        user_turn["ora_panel"] = True
        assistant_turn["ora_panel"] = True
    set_on_insert = {
        "session_id": session_id,
        "user_id": user_id,
        "created_at": now,
        "project_id": project_id,
    }
    set_fields = {
        "updated_at": now,
    }
    if not ora_panel:
        # An advisor turn must not become the session's list preview —
        # the advisor's text would otherwise leak into "Previous chats"
        # for a shared (AskAdvisorReal) session id.
        set_fields["last_message"] = preview
    try:
        await db.chat_sessions.update_one(
            {"session_id": session_id, "user_id": user_id},
            {
                "$setOnInsert": set_on_insert,
                "$set": set_fields,
                "$push": {
                    "turns": {
                        "$each": [
                            user_turn,
                            assistant_turn,
                        ],
                        # Iter 329 · Chat-history B3 fix — write cap
                        # bumped -40 → -200. GET /chat/history reads
                        # last 100 turns, but the old write cap held
                        # only 40, so any long-running project or
                        # loop-heavy session (loop emits 8-15 turns
                        # per run) hit the ceiling in 3-5 runs and
                        # older turns silently vanished. Real repro
                        # confirmed via founder's live inspection:
                        # messages.length was EXACTLY 40 (the cap
                        # value). Cap now comfortably exceeds the
                        # read window; storage impact at ~500B/turn
                        # × 200 = ~100KB/session doc, safe under the
                        # 16MB Mongo doc limit at any realistic
                        # usage. Read slice stays at 100 (chat.py
                        # line 2940) so we hold headroom without
                        # rendering everything. B9 (2026-11-25): the
                        # cap is CHAT_TURNS_RETENTION now — the
                        # task-followup writer in routers/chat/misc.py
                        # shares it, so the two can never drift apart
                        # again.
                        "$slice": -CHAT_TURNS_RETENTION,
                    }
                },
            },
            upsert=True,
        )
        # 2026-08-30 — Issue C fix (F2). Fire-and-forget, never awaited
        # inline — a summary-update hiccup or its own LLM latency must
        # never slow down or affect the turn already returned above.
        try:
            import asyncio as _asyncio
            from services.session_summary import maybe_update_summary
            _asyncio.create_task(maybe_update_summary(db, session_id, user_id))
        except Exception:
            pass
        # 2026-09-05 · Commit-Boundary — propose a PendingAction (this
        # is the ONE place every turn is persisted from, both
        # /chat/send and /chat/stream, so this fires exactly once per
        # turn regardless of caller). See services/commit_boundary.py
        # (flag-gated: COMMIT_BOUNDARY_ENABLED routes to the new
        # deterministic services/actions/pending_action.py machine;
        # OFF falls back to the prior services/confirm_execution.py
        # guard-based behavior).
        try:
            from services.commit_boundary import propose_from_turn
            # 2026-11-27 — advisor turns and tool-free (casual) turns
            # must never register a pending action: advisor content is
            # not main-chat state, and a casual reply has no tools, so
            # a fence in it is not an executable proposal.
            if not scope_confirmation and not ora_panel and tier != "casual":
                await propose_from_turn(
                    db, session_id=session_id, user_id=user_id, project_id=project_id,
                    provider=provider, assistant_reply=assistant_reply, bin_ctx=bin_ctx,
                    user_prompt=user_prompt,
                )
        except Exception as e:                             # noqa: BLE001
            logger.debug("pending_action registration skipped: %r", e)
    except Exception as e:
        logger.warning("persist_turn failed: %r", e)


def _build_failed_followup(
    original: str, err: str, files: list[str],
    sha: Optional[str] = None, push_failed: bool = False,
    verify_failed: bool = False,
) -> str:
    """Deterministic — no LLM. Fail-fast, fail-honest.

    2026-08-26 · Ship/Commit Robustness — Verification-honesty applied
    to the SHIP path itself: `sha` being present means a commit
    object genuinely exists, so "nothing was committed" is a LIE in
    that case. Three distinct, truthful outcomes:
      - push_failed  → a commit exists (by SHA) but never reached the
                        branch (ref-update/push rejected).
      - verify_failed→ the commit WAS pushed to the branch, but
                        post-push verification couldn't confirm the
                        content — tell the user to check manually,
                        don't call it a plain failure.
      - neither       → the original "nothing was committed" case is
                        still accurate and stays unchanged.
    """
    if sha and push_failed:
        bits = [f"⚠️ **Committed but push FAILED** — commit `{sha[:7]}` "
                f"was created but never reached the branch history.\n"]
    elif sha and verify_failed:
        bits = [f"⚠️ **Pushed `{sha[:7]}`, but I couldn't confirm the "
                f"content landed correctly.** Please double-check the "
                f"file(s) below manually.\n"]
    else:
        bits = ["❌ Task failed — nothing was committed.\n"]
    if err:
        snippet = err[:400] + ("…" if len(err) > 400 else "")
        bits.append(f"**Error:** `{snippet}`\n")
    if files:
        bits.append("**Files I tried to touch:** "
                    + ", ".join(f"`{f}`" for f in files[:6]) + "\n")
    bits.append(
        "Want me to retry with a smaller scope? Or paste the exact "
        "error / steps to reproduce and I'll dig into it first."
    )
    return "".join(bits)


def _build_blocked_followup(
    original: str, blocked_reason: str, blocked_paths: list[str],
) -> str:
    """Deterministic — no LLM. A guard firing correctly is NEVER a
    failure — this is the SUCCESS path for a guard doing its job.

    2026-08-26 · Ship/Commit Robustness — the test-file lock (Iter
    286) blocking a fix is exactly this: the fix is ready, it's just
    waiting on a human. Must never render red / "failed" / "nothing
    was committed" — that collapse is what made a correctly-working
    guard look like a crash to the user."""
    bits = ["✅ **Fix ready — awaiting your approval.**\n"]
    if blocked_reason == "test_file_lock":
        bits.append(
            "This edit touches a test file, so I'm holding it for "
            "review before shipping (test-file changes need a human "
            "look, by design).\n"
        )
    elif blocked_reason:
        bits.append(f"**Held for review:** {blocked_reason}\n")
    if blocked_paths:
        bits.append("**File(s):** "
                    + ", ".join(f"`{p}`" for p in blocked_paths[:6]) + "\n")
    bits.append(
        "**Approve in Loop mode** to ship it, or reply here if you'd "
        "like changes first."
    )
    return "".join(bits)


def _build_done_fallback(original: str, summary: str,
                         files: list[str], sha: Optional[str]) -> str:
    """Used when the follow-up LLM call itself fails — never block the UX."""
    file_list = ", ".join(f"`{f}`" for f in files[:8]) or "_no files reported_"
    return (
        f"✅ **Done — `{sha or 'commit'}` pushed.**\n\n"
        f"**Changed:** {file_list}\n\n"
        f"**Summary:** {summary or 'See diff for details.'}\n\n"
        "**Verify it:** pull the latest, restart, and re-trigger the "
        "original flow. Reply here if anything's still off — I'll "
        "diagnose without burning another quota."
    )


_FOLLOWUP_SYS = (
    "You are ORA, an AI engineering lead. A code task just completed. "
    "Write a SHORT closing message (max 6 short lines) to the user with "
    "EXACTLY this structure:\n\n"
    "Line 1: ✅ one-line summary of what was actually changed.\n"
    "Line 2: **Files:** `path1`, `path2` (max 5, real names only).\n"
    "Line 3: **Likely resolves original ask?** Yes / Partially / No "
    "— with a one-clause reason. Be honest. If the commit feels off-"
    "scope or generic vs. the user's ask, say 'Partially' or 'No'.\n"
    "Line 4: **Verify it:** one concrete step the user can take in "
    "<30 seconds to confirm (a curl, a button to click, a page to open, "
    "etc.). Be specific.\n"
    "Line 5 (optional): **Next:** one specific follow-up if needed.\n\n"
    "Rules: no fluff, no 'great question', no emoji except the leading "
    "✅. Plain English. No markdown headers. No code fences. Keep total "
    "under 90 words."
)


async def _generate_done_followup(original: str, summary: str,
                                  files: list[str],
                                  sha: Optional[str]) -> str:
    """Single ~320-token DeepSeek call. Strict format, low temperature.
    The system prompt does the heavy lifting — keep the user message
    tight so the model can't wander."""
    file_list = ", ".join(files[:8]) if files else "(none reported)"
    user_msg = (
        f"ORIGINAL USER ASK:\n{original or '(missing)'}\n\n"
        f"COMMIT SHA: {sha or '(none)'}\n"
        f"FILES CHANGED: {file_list}\n"
        f"COMMIT SUMMARY: {summary or '(none)'}\n\n"
        "Write the closing message now, following the structure exactly."
    )
    res = await call_llm_with_meta(
        system=_FOLLOWUP_SYS,
        user=user_msg,
        max_tokens=320,
        mode="chat",
    )
    text = (res.get("content") or "").strip()
    if not text:
        return _build_done_fallback(original, summary, files, sha)
    return text
