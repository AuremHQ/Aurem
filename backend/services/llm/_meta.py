"""
services/llm/_meta.py — Session D · D-part-2
==========================================

`call_llm_with_meta` (Langfuse-traced public entry-point) and its
real body `_call_llm_with_meta_inner` (472 LOC pre-extraction)
moved out of `services/llm/__init__.py` in D-part-2 to shrink the
package root and keep the routing brain in one sibling file.

Re-exported unchanged via `services/llm/__init__.py` so every
caller — orchestrator, chat router, tests — resolves the same
names byte-for-byte.

Monkeypatch contract
--------------------
Callers historically patch `services.llm._call_claude`,
`services.llm._call_deepseek`, `services.llm._call_glm`,
`services.llm._call_longcat`, `services.llm._openrouter_key`.
Those names all live on the `services.llm` package namespace
(either as canonical defs, in `_openrouter_key`'s case, or as
re-exports from `openrouter_providers`).

Because Python name resolution inside a function walks the
function's `__globals__` (= this module's namespace by default),
a naive `from services.llm import _call_claude` at the TOP of
this file would bind the name locally and a runtime
`monkeypatch.setattr(llm_mod, "_call_claude", ...)` would NOT
reach us.

The idiom used below — a single lazy `from services.llm import
...` line at the top of `_call_llm_with_meta_inner`'s body — re-
resolves every dependency on each call via the `services.llm`
package's module dict, so runtime patches take effect. Cost is a
handful of dict lookups per LLM call (LLM roundtrip is
500ms–5s — the import overhead is unmeasurable).
"""
from __future__ import annotations

import logging
from typing import Optional

import httpx
from fastapi import HTTPException

logger = logging.getLogger(__name__)


def _chain_failure_error(fallback: str) -> str:
    """2026-12-31 — user-facing error for a dead provider chain.
    Prefer the transport's recorded REAL reason (e.g. "OpenRouter
    daily budget is exhausted. It resets at 2027-01-01T00:00:00Z.")
    over a generic "both models unavailable: <raw exc>". The recorded
    message is secret-free by construction (see _state)."""
    try:
        from ._state import get_last_llm_failure
        failure = get_last_llm_failure()
    except Exception:                                        # noqa: BLE001
        failure = None
    if failure and failure.get("message"):
        return failure["message"]
    return fallback


async def call_llm_with_meta(system: str, user: str,
                              max_tokens: int = 1500,
                              mode: str = "chat",
                              user_id: Optional[str] = None,
                              review_mode: Optional[str] = None,
                              step_hook=None,
                              feature: Optional[str] = None,
                              temperature: Optional[float] = None) -> dict:
    """Thin wrapper — sets the ambient `user_id` tag (2026-09-27 P0
    usage-tracking fix) for the duration of this call so
    `call_openrouter_model` can (a) tag the real OpenRouter request
    with it and (b) attribute the real-cost ledger row to it, without
    threading `user_id` through every intermediate agent/function in
    the 4-hop chain below. See `services.loop_token_ledger.
    llm_user_context` for why a contextvar instead of a new parameter
    everywhere. Full implementation + docstring: `_call_llm_with_meta_impl`.

    Part X fix 6 — `temperature` is a real parameter now (was
    missing, so every parliament call raised TypeError on its first
    attempt and the caller's temperature was silently dropped).
    None means "decide from mode" (`temperature_for(mode)`), which
    is what every existing caller gets."""
    from services.loop_token_ledger import llm_user_context, llm_surface_context
    async with llm_user_context(user_id), llm_surface_context(mode=mode):
        # ORA Brain Part 3, Phase E — record-only gateway. claim_recording
        # ensures a Parliament-originated call (which calls this function
        # internally) is recorded ONCE at the outermost level, not twice.
        from services.brain_gateway import claim_recording, record_call
        import time as _time
        async with claim_recording() as _already_claimed:
            _t0 = _time.monotonic()
            # Iter 427 — clear any finish_reason left by an earlier call
            # in this context, so a stale "length" can never be blamed
            # on this call. The client that actually serves it sets it.
            from ._state import (
                _set_finish_reason, clear_last_llm_failure, get_last_provider,
            )
            _set_finish_reason(None)
            clear_last_llm_failure()
            result = await _call_llm_with_meta_impl(
                system, user, max_tokens=max_tokens, mode=mode, user_id=user_id,
                review_mode=review_mode, step_hook=step_hook, feature=feature,
                temperature=temperature,
            )
            if isinstance(result, dict) and result.get("finish_reason") is None:
                result["finish_reason"] = get_last_provider().get("finish_reason")
            if result.get("finish_reason") == "length" if isinstance(result, dict) else False:
                logger.warning(
                    "llm output truncated: finish_reason=length mode=%s "
                    "max_tokens=%s provider=%s", mode, max_tokens,
                    result.get("provider"),
                )
            if not _already_claimed:
                try:
                    from services.loop_token_ledger import current_surface_context
                    _ctx = current_surface_context()
                    _meta = result if isinstance(result, dict) else {}
                    await record_call(
                        user_id=user_id,
                        project_id=_ctx.get("project_id"),
                        task_id=_ctx.get("task_id"),
                        task_type=mode,
                        model=_meta.get("model") or _meta.get("provider"),
                        latency_ms=round((_time.monotonic() - _t0) * 1000, 1),
                        tokens=_meta.get("total_tokens"),
                        system=system, user=user, surface="orchestrator",
                    )
                except Exception as _bge:                        # noqa: BLE001
                    logger.debug("brain_gateway record skipped: %r", _bge)
            return result


async def _call_llm_with_meta_impl(system: str, user: str,
                              max_tokens: int = 1500,
                              mode: str = "chat",
                              user_id: Optional[str] = None,
                              review_mode: Optional[str] = None,
                              step_hook=None,
                              feature: Optional[str] = None,
                              temperature: Optional[float] = None) -> dict:
    """
    Orchestrator-facing entry point.

    mode="code"  → Claude Sonnet (better code quality, higher token budget)
    mode="chat"  → DeepSeek (fast, cheap)
    mode=other   → DeepSeek

    Iter 94 — Maxx-mode cap (Pro tier = 100/mo):
    If `user_id` is provided and the caller would normally use Claude
    (mode in {code, review}), we first check the user's Maxx budget.
    Capped users transparently fall back to DeepSeek and the response
    includes `maxx_capped=True` + `maxx_remaining=0` so the UI can show
    an upgrade nudge.

    Iter 212m-18 — `review_mode` (Swift/Pro/Maxx) overrides the legacy
    `mode` routing:
      • swift → GLM-5.2 only (no Claude under any circumstance)
      • pro   → GLM-5.2 first; if it returns empty or raises, fall back
                to Claude Sonnet so the user never sees a blank reply
      • maxx  → GLM-5.2 produces the initial response, then GLM-5.3 is
                given that output with a "Review and improve this
                code:" instruction and the IMPROVED text is what
                ships to the user (2026-02 — swapped from Claude
                Sonnet to GLM-5.3 for the review pass: ~1/3 the
                per-token cost, comparable/better SWE-bench score)
    Legacy callers that don't pass `review_mode` keep the original
    behaviour. `step_hook(text, done=False)` is invoked at phase
    boundaries so the chat SSE worker can stream progress frames.

    Iter 212m-118 — `LITELLM_ROUTER_ENABLED=1` short-circuits this
    entire 4-hop chain in favour of the unified litellm.Router (see
    services/llm_router.py). Default OFF so production behaviour is
    unchanged; flip the env var on to migrate.

    Iter 212m-119 — Every call is auto-traced to Langfuse Cloud
    (https://us.cloud.langfuse.com) via services.langfuse_tracing.
    Tracing is silently disabled when LANGFUSE_*_KEY env vars are
    missing; a Langfuse outage never breaks an LLM call.

    2026-09-12 — `feature` (e.g. "Loop Planning", "Self-Heal Retry")
    tags the OpenRouter dashboard's X-Title per call-site so
    background/guard traffic is distinguishable from user-facing
    traffic in openrouter.ai/logs. Optional — every existing caller
    that doesn't pass it keeps the generic "AUREM" title unchanged.
    """
    # X1/W3 hardening (2026-08-30, overnight-loop-2 P0) — this is the
    # ONE shared gateway every orchestrator/loop-plan/Council A/B/C
    # call goes through. Before this fix, MOCK_LLM only short-circuited
    # `ora_chat_v2`'s chat_stream — this entire path (used by
    # loop_engine's planner + council members) called a REAL provider
    # unconditionally, spending real money and making real decisions
    # even while chat replied with the canned mock text. Confirmed via
    # direct source read (no MOCK_LLM reference anywhere in this
    # package before this change) — see REPORT-x1-crossproject.md §W3.
    from services.ora_chat_v2.llm_client import is_mock as _mock_llm_on
    if _mock_llm_on():
        logger.warning("MOCK_DETECTED_IN_LIVE: call_llm_with_meta resolved to mock "
                        "(mode=%s, review_mode=%s)", mode, review_mode)
        try:
            from cto_services.db import get_db as _get_db
            from services.trust_surface_events import log_trust_event
            _db = _get_db()
            if _db is not None:
                await log_trust_event(_db, "mock_detected_in_live",
                                       user_id=user_id or "unknown", path="call_llm_with_meta")
        except Exception as e:                                       # noqa: BLE001
            logger.debug("mock_detected_in_live log skipped: %r", e)
        return {
            "ok": True, "provider": "mock", "mock": True,
            "content": (
                "[MOCK_LLM \u2014 no active model yet] This orchestrator/loop call "
                "was served a deterministic mock response \u2014 no real provider "
                "was called and no tokens were spent."
            ),
            "temperature": 0.0,
            "mode": mode, "review_mode": review_mode, "model": "mock",
            "fallback_chain": ["mock"],
            "maxx_capped": False, "maxx_overage": False, "maxx_remaining": None,
        }

    # Iter 212m-119 — Langfuse observability wrapper.
    from services.langfuse_tracing import trace_llm_call
    # 2026-08 hardening (Task 2 cost audit → Fix 2) — wire the G13 cost
    # breaker that already existed but was never called anywhere real
    # (llm_cost_ledger had 0 rows). Wrapped here at the THIN public
    # entry-point (not the 472-line _inner body's many branches) so
    # every caller — orchestrator, chat router, loop_engine's council
    # calls — is covered from ONE place, with zero signature change.
    from cto_services.db import get_db
    from services.llm_cost_breaker import (
        assert_within_cap, assert_within_user_monthly_cap, record_cost,
    )
    from services.loop_token_ledger import current_loop_context
    from services.customer_cost_tracker import estimate_tokens
    from services.ora_chat.cost_tracker import compute_cost_usd

    db = get_db()
    loop_id, _phase_tag, _ctx_user_id = current_loop_context()
    pre_est_cost = compute_cost_usd(
        "deepseek/deepseek-chat",  # cheapest-plausible model for the pre-check
        estimate_tokens(system) + estimate_tokens(user),
        max_tokens,
    )
    # 2026-08 hardening (F2) — assert_within_cap() raises HTTPException(429)
    # on cap breach (correct — that's a real web-request contract elsewhere).
    # Here, _meta.py is the ONE translation layer every caller (chat,
    # loop plan, Council members, CEO) goes through: we catch it and
    # return the SAME {"ok": False, "error": ...} shape every other LLM
    # failure branch in this function already uses, plus a distinguishable
    # `error_code` so callers (loop_engine.py, core/parliament.py) can
    # tell "budget exhausted" apart from a timeout or a genuine error.
    # This keeps every OTHER caller's existing graceful-failure handling
    # working unchanged — no new raise reaches them.
    try:
        await assert_within_cap(db, loop_id=loop_id, est_cost_usd=pre_est_cost)
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {}
        return {
            "ok": False, "provider": None, "content": "",
            "mode": mode, "review_mode": review_mode,
            "error_code": detail.get("error_code") or "COST_CAP_REACHED",
            "error": detail.get("message") or "LLM cost cap reached.",
        }

    # Audit-2 Prompt 1 (2026-11-26, leak-close #5) — per-user monthly
    # cap. `assert_within_user_monthly_cap` ($6.50/user/month) existed
    # with ZERO call sites repo-wide, so one paid user could burn
    # several times their plan price in provider tokens. Enforce it
    # here, next to the global breaker, for non-founder users with a
    # user_id — same graceful {"ok": False} translation as the global
    # caps above, so no new raise reaches callers. The founder check
    # is one indexed dev_users read, same rule as
    # services/usage.py::get_usage (tier == "founder", is_unlimited,
    # or founder email): a lookup failure or a missing user doc SKIPS
    # the check (allows the call), mirroring the Maxx budget check's
    # "(allowing)" pattern below — a DB hiccup must never 429 the
    # founder's own turns. db is None (tests) also skips.
    if user_id and db is not None:
        _is_founder: bool | None = None
        try:
            from services.usage import is_founder_email as _is_founder_email
            _u = await db.dev_users.find_one(
                {"user_id": user_id},
                {"tier": 1, "is_unlimited": 1, "email": 1},
            )
            _is_founder = (
                None
                if _u is None
                else bool(
                    _u.get("tier") == "founder"
                    or _u.get("is_unlimited")
                    or _is_founder_email(_u.get("email"))
                )
            )
        except Exception as e:                                # noqa: BLE001
            logger.debug("[leak-close #5] founder check skipped (allowing): %r", e)
        if _is_founder is False:
            try:
                await assert_within_user_monthly_cap(
                    db, user_id=user_id, est_cost_usd=pre_est_cost,
                )
            except HTTPException as e:
                detail = e.detail if isinstance(e.detail, dict) else {}
                return {
                    "ok": False, "provider": None, "content": "",
                    "mode": mode, "review_mode": review_mode,
                    "error_code": detail.get("error_code") or "COST_CAP_USER_MONTHLY",
                    "error": detail.get("message") or "Monthly usage cap reached.",
                }

    with trace_llm_call(
        name="ora.llm.call_llm_with_meta",
        mode=mode, review_mode=review_mode,
        user_id=user_id,
        system_prompt=system, user_prompt=user,
        extra_metadata={"max_tokens": max_tokens, "feature": feature},
    ) as _lf:
        result = await _call_llm_with_meta_inner(
            system=system, user=user, max_tokens=max_tokens,
            mode=mode, user_id=user_id, review_mode=review_mode,
            step_hook=step_hook, feature=feature,
            temperature=temperature,
        )
        _lf["success"](result)

        # Best-effort, never raises — a logging failure must never
        # affect the response the caller already has in hand.
        try:
            model_slug = _provider_to_model_slug(result.get("provider") or "")
            in_tok  = estimate_tokens(system) + estimate_tokens(user)
            out_tok = estimate_tokens(result.get("content") or "")
            from services.llm_ledger_fields import build_fields
            await record_cost(
                db, provider=result.get("provider") or "unknown",
                cost_usd=compute_cost_usd(model_slug, in_tok, out_tok),
                user_id=user_id, loop_id=loop_id, model=model_slug,
                extra=build_fields(
                    result, phase_tag=_phase_tag, mode=mode,
                    review_mode=review_mode, feature=feature),
            )
        except Exception as e:
            logger.debug(f"[hardening F2] record_cost skipped: {e!r}")

        return result


def _provider_to_model_slug(provider: str) -> str:
    """Map call_llm_with_meta's free-form `provider` label (e.g.
    'claude-sonnet-pro-fallback', 'deepseek-v3-council-c') to the
    OpenRouter model slug services.ora_chat.cost_tracker's price
    table expects. Substring-matched so it stays correct even as new
    provider labels get added — falls through to compute_cost_usd's
    own conservative default for anything unrecognized (e.g. longcat,
    not yet in the price table)."""
    p = (provider or "").lower()
    if "glm-review" in p:
        return "z-ai/glm-5.3"
    if "claude" in p:
        return "anthropic/claude-sonnet-4.5"
    if "glm" in p:
        return "z-ai/glm-5.2"
    if "deepseek" in p:
        return "deepseek/deepseek-chat"
    return ""


async def _call_llm_with_meta_inner(system: str, user: str,
                                     max_tokens: int = 1500,
                                     mode: str = "chat",
                                     user_id: Optional[str] = None,
                                     review_mode: Optional[str] = None,
                                     step_hook=None,
                                     feature: Optional[str] = None,
                                     temperature: Optional[float] = None) -> dict:
    """Real body of call_llm_with_meta — Iter 212m-119 split for tracing.

    Iter 367 (audit cleanup) — Removed the litellm.Router opt-in path
    (services.llm_router) that was permanently gated behind
    LITELLM_ROUTER_ENABLED=1 — an env flag that was never set anywhere
    in the codebase. The 167-line dead module has been deleted; the
    legacy multi-provider chain below IS the production LLM path.
    """
    # Session D · D-part-2 — lazy imports for monkeypatch-contract
    # preservation. `services.llm.<name> = X` at test-time must reach
    # us; a module-top `from services.llm import ...` would bind the
    # names into _meta.py's namespace and silently bypass the patch.
    from services.llm import (
        _CLAUDE_MODES,
        _CLAUDE_MODEL,
        _GLM_MODEL,
        _GLM_REVIEW_MODEL,
        _LONGCAT_MODEL,
        LONGCAT_ENABLED,
        COUNCIL_B_GLM_ENABLED,
        _call_claude,
        _call_deepseek,
        _call_glm,
        _call_glm_review,
        _call_longcat,
        _deepseek_model,
        _openrouter_key,
        temperature_for,
    )

    # Part X fix 6 — an explicit caller temperature wins; None keeps
    # the old mode-derived default, so existing callers are unchanged.
    temperature = temperature if temperature is not None else temperature_for(mode)
    # P0 audit fix (2026-11-25, B1) — the per-mode cap used to clamp
    # EVERY request here: `actual_tokens = min(max_tokens,
    # cap_for(mode))` silently overrode council requests of up to
    # 32,000 (core/parliament/councils.py) down to the per-mode budget
    # (code 3500 / chat 4000 / review 4096 / analysis 2000), truncating
    # long reviews mid-sentence. The requested max_tokens now passes
    # through unchanged; the per-mode budgets in _routing.MAX_TOKENS
    # remain the DEFAULTS callers pass when they don't ask for more,
    # and each provider still enforces its own model maximum.
    # `cap_for` stays importable from services.llm (via _routing) for
    # callers/tests that read the default budgets.
    actual_tokens = max_tokens

    # ── Iter 212m-18 — Review-mode routing (Swift / Pro / Maxx) ─────────
    # Iter 212m-159 — Council A primary swaps GLM-5.2 → LongCat-2.0 when
    # LONGCAT_ENABLED=true AND mode=="code".  Claude rescue path unchanged.
    # Iter 212m-165 — Council B (`mode="analysis"`) and Council C
    # (`mode="write"`) BYPASS the swift/pro/maxx routing entirely so
    # writing tasks land on DeepSeek (cheap + good fit) and analysis
    # tasks land on the GLM-5.2 + DeepSeek rescue chain — not on the
    # GLM-forced swift path.  Legacy callers using mode="code" or
    # mode="chat" with review_mode set are unaffected.
    rm = (review_mode or "").lower().strip()
    if rm in {"swift", "pro", "maxx"} and mode not in {"analysis", "write"}:
        # Maxx-budget gate still applies — Pro/Maxx tiers track Claude
        # usage even when GLM is the primary because Claude is the
        # fallback/reviewer.
        maxx_remaining: Optional[int] = None
        maxx_capped = False
        maxx_overage = False
        if rm in {"pro", "maxx"} and user_id:
            try:
                from services.usage import get_maxx_usage
                u = await get_maxx_usage(user_id)
                maxx_remaining = u.get("remaining")
                if u.get("capped"):
                    tier = u.get("tier", "free")
                    if tier in ("pro", "team", "founder"):
                        maxx_overage = True
                    else:
                        # Free/Starter at cap → degrade Pro/Maxx to Swift
                        # (GLM only) so the chat path never silently
                        # falls back to Claude past the budget.
                        rm = "swift"
                        maxx_capped = True
            except Exception as e:
                logger.warning(f"maxx budget check failed (allowing): {e!r}")

        # Iter 212m-159 — pick Council A primary based on flag + mode.
        use_longcat = LONGCAT_ENABLED and mode == "code"
        primary_model_id   = _LONGCAT_MODEL if use_longcat else _GLM_MODEL
        primary_provider   = "longcat-2.0" if use_longcat else "glm-5.2"
        primary_caller     = _call_longcat if use_longcat else _call_glm

        # Step 1 — primary first.
        if step_hook:
            try:
                step_hook("🤔 Thinking…")
            except Exception:
                pass
        glm_content = ""
        glm_err: Optional[Exception] = None
        try:
            glm_content = await primary_caller(
                system=system, user=user,
                max_tokens=actual_tokens, temperature=temperature,
                feature=feature,
            )
        except Exception as e:
            glm_err = e
            logger.warning(f"{primary_provider} call raised: {e!r}")

        if rm == "swift":
            return {
                "ok":             True if (glm_content or not glm_err) else False,
                "provider":       primary_provider,
                "content":        glm_content,
                "temperature":    temperature,
                "mode":           mode,
                "review_mode":    "swift",
                "model":          primary_model_id,
                "fallback_chain": [primary_provider],
                "maxx_capped":    maxx_capped,
                "maxx_overage":   False,
                "maxx_remaining": maxx_remaining,
                **({"error": _chain_failure_error(
                    f"{primary_provider} unavailable: {glm_err}")} if glm_err else {}),
            }

        if rm == "pro":
            # GLM ok → use it. Otherwise fall back to Claude so the user
            # never sees an empty reply.
            if glm_content.strip():
                return {
                    "ok":             True,
                    "provider":       primary_provider,
                    "content":        glm_content,
                    "temperature":    temperature,
                    "mode":           mode,
                    "review_mode":    "pro",
                    "model":          primary_model_id,
                    "fallback_chain": [primary_provider],
                    "maxx_capped":    maxx_capped,
                    "maxx_overage":   maxx_overage,
                    "maxx_remaining": maxx_remaining,
                }
            logger.info(
                "Pro mode: %s returned empty (err=%r) — falling back to Claude",
                primary_provider, glm_err,
            )
            if step_hook:
                try:
                    step_hook(f"⚙️ {primary_provider} empty — falling back to Claude…")
                except Exception:
                    pass
            try:
                claude_content = await _call_claude(
                    system=system, user=user,
                    max_tokens=actual_tokens, temperature=temperature,
                    feature=feature,
                )
            except Exception as e:
                logger.error(f"Pro mode: Claude fallback also failed: {e!r}")
                return {
                    "ok": False, "provider": None, "content": "",
                    "temperature": temperature, "mode": mode,
                    "review_mode": "pro",
                    "fallback_chain": [primary_provider, "claude-sonnet"],
                    "maxx_capped":    maxx_capped,
                    "maxx_overage":   maxx_overage,
                    "maxx_remaining": maxx_remaining,
                    "error": _chain_failure_error(
                        f"Both {primary_provider} and Claude unavailable: {e}"),
                }
            _pro_ok = bool(claude_content.strip())
            return {
                "ok":             _pro_ok,
                "provider":       "claude-sonnet-pro-fallback",
                "content":        claude_content,
                "temperature":    temperature,
                "mode":           mode,
                "review_mode":    "pro",
                "model":          _CLAUDE_MODEL,
                "fallback_chain": [primary_provider, "claude-sonnet"],
                "maxx_capped":    maxx_capped,
                "maxx_overage":   maxx_overage,
                "maxx_remaining": maxx_remaining,
                **({} if _pro_ok else {"error": _chain_failure_error(
                    f"Both {primary_provider} and Claude unavailable.")}),
            }

        # rm == "maxx" — primary produces the draft, Claude reviews+improves.
        if not glm_content.strip():
            # primary gave nothing → Claude has no draft to improve, so just
            # let Claude answer directly (graceful degrade vs hard fail).
            logger.info(
                "Maxx mode: %s empty — Claude answers directly (no review)",
                primary_provider,
            )
            if step_hook:
                try:
                    step_hook(f"⚙️ {primary_provider} empty — Claude answering directly…")
                except Exception:
                    pass
            try:
                claude_content = await _call_claude(
                    system=system, user=user,
                    max_tokens=actual_tokens, temperature=temperature,
                    feature=feature,
                )
            except Exception as e:
                return {
                    "ok": False, "provider": None, "content": "",
                    "temperature": temperature, "mode": mode,
                    "review_mode": "maxx",
                    "fallback_chain": [primary_provider, "claude-sonnet"],
                    "maxx_capped":    maxx_capped,
                    "maxx_overage":   maxx_overage,
                    "maxx_remaining": maxx_remaining,
                    "error": _chain_failure_error(
                        f"{primary_provider} empty and Claude failed: {e}"),
                }
            return {
                "ok":             bool(claude_content.strip()),
                "provider":       "claude-sonnet-maxx-direct",
                "content":        claude_content,
                "temperature":    temperature,
                "mode":           mode,
                "review_mode":    "maxx",
                "model":          _CLAUDE_MODEL,
                "fallback_chain": [primary_provider, "claude-sonnet"],
                "maxx_capped":    maxx_capped,
                "maxx_overage":   maxx_overage,
                "maxx_remaining": maxx_remaining,
            }

        if step_hook:
            try:
                step_hook("🔍 GLM-5.3 reviewing & improving…")
            except Exception:
                pass
        # 2026-02 cost-optimization — the Maxx reviewer is now GLM-5.3
        # (`_call_glm_review`), not Claude Sonnet. See `_GLM_REVIEW_MODEL`
        # comment in openrouter_providers.py for the cost/benchmark
        # rationale. NB: the original `system` is preserved so the
        # reviewer keeps the same persona/safety rules — the review
        # instruction lives in the user turn so the orchestrator's
        # tool-call grammar isn't disturbed.
        review_user = (
            "The following is an initial response. Review it for "
            "correctness, hallucinations, and code quality. Improve it "
            "where needed while preserving the same answer structure "
            "(if it contains tool_call code fences, keep them intact). "
            "Return ONLY the improved response — no preamble.\n\n"
            f"---\n{glm_content}\n---"
        )
        try:
            reviewed_content = await _call_glm_review(
                system=system, user=review_user,
                max_tokens=actual_tokens, temperature=temperature,
                feature=feature,
            )
        except Exception as e:
            logger.warning(
                f"Maxx mode: GLM-5.3 review failed ({e!r}) — returning {primary_provider} draft"
            )
            return {
                "ok":             bool(glm_content.strip()),
                "provider":       f"{primary_provider}-no-review",
                "content":        glm_content,
                "temperature":    temperature,
                "mode":           mode,
                "review_mode":    "maxx",
                "model":          primary_model_id,
                "fallback_chain": [primary_provider],
                "maxx_capped":    maxx_capped,
                "maxx_overage":   maxx_overage,
                "maxx_remaining": maxx_remaining,
                "error": f"GLM-5.3 review unavailable: {e}",
            }
        if not reviewed_content.strip():
            # Reviewer returned empty — keep the primary draft, never blank-ship.
            return {
                "ok":             True,
                "provider":       f"{primary_provider}-no-review",
                "content":        glm_content,
                "temperature":    temperature,
                "mode":           mode,
                "review_mode":    "maxx",
                "model":          primary_model_id,
                "fallback_chain": [primary_provider],
                "maxx_capped":    maxx_capped,
                "maxx_overage":   maxx_overage,
                "maxx_remaining": maxx_remaining,
            }
        # Count this Maxx call against the user's monthly quota.
        if user_id:
            try:
                from services.usage import incr_maxx_usage, get_maxx_usage as _u
                await incr_maxx_usage(user_id)
                fresh = await _u(user_id)
                maxx_remaining = fresh.get("remaining")
            except Exception as e:
                logger.warning(f"maxx counter incr failed: {e!r}")
        return {
            "ok":             True,
            "provider":       f"{primary_provider}+glm-review",
            "content":        reviewed_content,
            "temperature":    temperature,
            "mode":           mode,
            "review_mode":    "maxx",
            "model":          _GLM_REVIEW_MODEL,
            "fallback_chain": [primary_provider, "glm-5.3-review"],
            "maxx_capped":    maxx_capped,
            "maxx_overage":   maxx_overage,
            "maxx_remaining": maxx_remaining,
        }

    # ── Iter 212m-159 — Council B "analysis" mode routing ──────────────
    # When COUNCIL_B_GLM_ENABLED, analysis primary = GLM-5.2 (reasoning
    # model) with DeepSeek V3 rescue.  When the flag is OFF, behaves
    # identically to mode="chat" (DeepSeek only) so Council B falls
    # back to legacy behaviour with zero diff.
    if mode == "analysis":
        if not COUNCIL_B_GLM_ENABLED:
            # Pre-V2 behaviour: just DeepSeek (same as mode="chat" path
            # below — fall through by rebranding mode for the legacy
            # selector).
            mode = "chat"
        else:
            try:
                glm_content = await _call_glm(
                    system=system, user=user,
                    max_tokens=actual_tokens, temperature=temperature,
                    feature=feature,
                )
            except Exception as e:
                logger.warning(f"Council B GLM-5.2 raised: {e!r} — using DeepSeek rescue")
                glm_content = ""
            if glm_content.strip():
                return {
                    "ok":             True,
                    "provider":       "glm-5.2",
                    "content":        glm_content,
                    "temperature":    temperature,
                    "mode":           "analysis",
                    "model":          _GLM_MODEL,
                    "fallback_chain": ["glm-5.2"],
                    "maxx_capped":    False,
                    "maxx_overage":   False,
                    "maxx_remaining": None,
                }
            # GLM empty/failure → DeepSeek rescue
            logger.info("Council B: GLM-5.2 empty — falling back to DeepSeek V3")
            try:
                ds_content = await _call_deepseek(
                    messages=[{"role": "user", "content": user}],
                    system=system,
                    max_tokens=actual_tokens, temperature=temperature,
                    feature=feature,
                )
            except Exception as e:
                logger.error(f"Council B: both GLM and DeepSeek failed: {e!r}")
                return {
                    "ok": False, "provider": None, "content": "",
                    "temperature": temperature, "mode": "analysis",
                    "fallback_chain": ["glm-5.2", "deepseek-v3"],
                    "maxx_capped": False, "maxx_overage": False,
                    "maxx_remaining": None,
                    "error": _chain_failure_error(
                        f"Both GLM-5.2 and DeepSeek unavailable: {e}"),
                }
            return {
                "ok":             bool(ds_content.strip()),
                "provider":       "deepseek-v3-council-b-rescue",
                "content":        ds_content,
                "temperature":    temperature,
                "mode":           "analysis",
                "model":          _deepseek_model(),
                "fallback_chain": ["glm-5.2", "deepseek-v3"],
                "maxx_capped":    False,
                "maxx_overage":   False,
                "maxx_remaining": None,
            }

    # ── Iter 212m-165 — Council C "write" mode routing ─────────────────
    # Writing tasks (email/copy/draft) → DeepSeek primary, no GLM
    # rescue.  DeepSeek is both cheaper and a better fit for prose
    # than GLM-5.2 (reasoning-heavy).  If DeepSeek fails the call
    # falls back to the legacy DeepSeek + free-OpenRouter walk that
    # `_call_deepseek` already implements, so no extra rescue layer
    # is needed at this level.
    if mode == "write":
        try:
            content = await _call_deepseek(
                messages=[{"role": "user", "content": user}],
                system=system,
                max_tokens=actual_tokens, temperature=temperature,
                feature=feature,
            )
        except Exception as e:
            logger.error(f"Council C: DeepSeek write failed: {e!r}")
            return {
                "ok": False, "provider": None, "content": "",
                "temperature": temperature, "mode": "write",
                "fallback_chain": ["deepseek-v3"],
                "maxx_capped": False, "maxx_overage": False,
                "maxx_remaining": None,
                "error": _chain_failure_error(f"DeepSeek unavailable: {e}"),
            }
        return {
            "ok":             bool((content or "").strip()),
            "provider":       "deepseek-v3-council-c",
            "content":        content or "",
            "temperature":    temperature,
            "mode":           "write",
            "model":          _deepseek_model(),
            "fallback_chain": ["deepseek-v3"],
            "maxx_capped":    False,
            "maxx_overage":   False,
            "maxx_remaining": None,
        }

    # ── Legacy mode routing (unchanged) ─────────────────────────────────
    wants_claude = mode in _CLAUDE_MODES and bool(_openrouter_key())

    # ── Iter 94/101: Maxx-mode budget gate + overage tracking ────────
    # 100-task included monthly. Past that:
    #   • Pro tier: KEEP using Claude (don't degrade UX), track overage
    #     for end-of-month $0.50/task invoice.
    #   • Free/Starter: fall back to DeepSeek (tier has 0 included).
    maxx_capped     = False        # legacy field — true only when we degraded
    maxx_overage    = False        # iter 101 — true when this call is billable overage
    maxx_remaining: Optional[int] = None
    if wants_claude and user_id:
        try:
            from services.usage import get_maxx_usage
            u = await get_maxx_usage(user_id)
            maxx_remaining = u.get("remaining")
            if u.get("capped"):
                tier = u.get("tier", "free")
                if tier in ("pro", "team", "founder"):
                    # Pro+: keep Claude, charge overage (real billing impact).
                    maxx_overage = True
                else:
                    # Free/Starter: degrade to DeepSeek (zero overage policy).
                    maxx_capped = True
                    wants_claude = False
        except Exception as e:
            # Never block on the meter — fall through to whatever was
            # planned. Maxx-cap is a soft commercial guard, not a
            # hard correctness gate.
            logger.warning(f"maxx budget check failed (allowing): {e!r}")

    use_claude = wants_claude
    provider_name = "claude-sonnet-openrouter" if use_claude else "deepseek"

    try:
        if use_claude:
            content = await _call_claude(system, user, actual_tokens, temperature, feature=feature)
            # Count the Claude call against the user's monthly Maxx quota.
            if user_id:
                try:
                    from services.usage import incr_maxx_usage, get_maxx_usage as _u
                    await incr_maxx_usage(user_id)
                    # Recompute remaining so the UI can show "97 left"
                    # without a second DB hit.
                    fresh = await _u(user_id)
                    maxx_remaining = fresh.get("remaining")
                except Exception as e:
                    logger.warning(f"maxx counter incr failed: {e!r}")
        else:
            content = await _call_deepseek(
                messages=[{"role": "user", "content": user}],
                system=system,
                max_tokens=actual_tokens,
                temperature=temperature,
                feature=feature,
            )
        return {
            "ok":           True,
            "provider":     provider_name,
            "content":      content,
            "temperature":  temperature,
            "mode":         mode,
            "fallback_chain": [provider_name],
            "maxx_capped":    maxx_capped,
            "maxx_overage":   maxx_overage,
            "maxx_remaining": maxx_remaining,
        }
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.error(f"LLM HTTP {status}: {e.response.text[:300]}")
        # Iter 124 — surface a friendly, specific message for rate limits
        # so the UI doesn't say a generic 'API rate limits' line.
        if status == 429:
            err_msg = ("Upstream model is rate-limited right now — I retried "
                       "but couldn't get a slot. Try again in ~10 seconds.")
        elif status in (502, 503, 504):
            err_msg = (f"Upstream model is briefly unavailable (HTTP {status}) "
                       "— try again in a moment.")
        else:
            err_msg = _chain_failure_error(f"LLM unavailable (HTTP {status})")
        return {
            "ok": False, "provider": None, "content": "",
            "temperature": temperature, "mode": mode,
            "fallback_chain": [provider_name],
            "maxx_capped":    maxx_capped,
            "maxx_overage":   maxx_overage,
            "maxx_remaining": maxx_remaining,
            "error": err_msg,
        }
    except Exception as e:
        logger.error(f"LLM call failed: {e!r}")
        return {
            "ok": False, "provider": None, "content": "",
            "temperature": temperature, "mode": mode,
            "fallback_chain": [provider_name],
            "maxx_capped":    maxx_capped,
            "maxx_overage":   maxx_overage,
            "maxx_remaining": maxx_remaining,
            "error": _chain_failure_error(f"LLM unavailable: {e}"),
        }
