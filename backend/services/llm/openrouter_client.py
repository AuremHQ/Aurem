"""services/llm/openrouter_client.py — OpenRouter transport layer.

Session D · D-2a (LLM Split Phase 4, 2026-02) — extracted from
`services/llm/__init__.py`. Owns:

  • The `OPENROUTER_URL` endpoint constant.
  • Retry + fallback policy constants (`_RETRY_STATUS`, `_MAX_RETRIES`,
    `_BASE_DELAY_S`, `_FALLBACK_STATUSES`, `_DEFAULT_FREE_MODELS`).
  • Pure classifier / helper functions (`_free_fallback_models`,
    `_is_fallback_worthy`, `_retryable`, `_retry_delay`).
  • The unified `call_openrouter_model` entry-point used by
    `services.agents._call` and internal `_call_claude`/`_call_glm`/
    `_call_longcat` transports.

The provider-specific helpers (`_call_deepseek_direct`, `_call_groq`)
remain in `services/llm/__init__.py` for D-2a — they'll move in
D-2b / D-2d respectively. To avoid a circular import,
`call_openrouter_model` uses LAZY imports for those two — the imports
resolve at call time when both modules are fully loaded.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from typing import AsyncIterator, Optional

import httpx

from ._http import get_shared_client

logger = logging.getLogger(__name__)


# ─── Endpoint + retry policy ─────────────────────────────────────────────
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# 2026-09-12 — OpenRouter dashboard attribution. Fixed branding value,
# intentionally NOT read from the APP_URL env var (that one correctly
# tracks this deployment's OAuth-callback domain, currently aurem.dev
# — an unrelated concern).
_OPENROUTER_REFERER = "https://auremcto.com"

# Iter 124 — retry policy for transient upstream failures (rate limit / 5xx).
# Exponential backoff with full jitter so concurrent callers don't sync up.
_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_MAX_RETRIES = 1      # Iter 129 — was 3. 4 attempts × 5.6s of backoff
                      # was killing chat latency under load (every 429
                      # cascade burned ~10 s of wall time for no
                      # behavioural win — LLM rate limits are STICKY,
                      # repeated retries hit the same wall). 1 retry
                      # catches the flapping-network case and surfaces
                      # genuine outages to the user fast.
_BASE_DELAY_S = 0.4   # Iter 129 — was 0.8. Halves the worst-case
                      # delay window. With _MAX_RETRIES=1 this is the
                      # ONLY backoff that fires.


# ─── Iter 212m-47 — Free-model fallback chain ─────────────────────────────
# When OpenRouter rejects a paid-model call with one of these statuses
# (most commonly 402 = insufficient credits, also 429 / 5xx / network),
# we retry the SAME prompt against OpenRouter's `:free` models. These
# don't consume credits and live on independent infra so a credit-
# exhaustion or paid-model outage still gets the user a response.
#
# Order matters: best quality → smallest. Env override:
#   OPENROUTER_FREE_MODELS=model1,model2,model3
# 401/403 (2026-12-31): account-level blocks (auth, workspace daily
# budget) used to be "non-retryable" — the chain aborted before the
# DeepSeek-direct / Groq hops and every user got a generic failure
# while a working Groq key sat unused. They are fallback-worthy now;
# _parse_openrouter_account_block additionally SKIPS the remaining
# OpenRouter candidates for budget/auth blocks (same account, same
# wall — hammering them only burns time).
_FALLBACK_STATUSES = {400, 401, 402, 403, 404, 408, 425, 429, 500, 502, 503, 504}
# 404 → primary model slug isn't routable on OpenRouter (rare config
# drift). Treat as "this candidate is broken — try the next" rather
# than a hard fail.
# 400 → Part XII (c2): a 400 from OpenRouter is often provider/model-
# side (routing, deprecation, a `max_tokens` the model rejects), not
# a broken prompt — so it now falls through to the free chain, the
# DeepSeek-direct attempt, and the Groq emergency net instead of
# returning "" and killing the whole call. Only 422 still aborts the
# chain (a genuinely malformed request that no other model will
# accept either). Worst case the chain is walked exactly as it
# already is for any other fallback-worthy error (429/5xx).
# 2027-01-01 — Teji order: free Nemotron is THE first fallback.
# Nemotron 3 Ultra free variant on OpenRouter (tool calling, 1M
# context). Env may swap the slug, but only to another `:free` slug —
# a paid slug here would silently bill the account on every fallback.
_NEMOTRON_FREE_MODEL_DEFAULT = "nvidia/nemotron-3-ultra-550b-a55b:free"


def _nemotron_free_model() -> str:
    slug = os.getenv("NEMOTRON_FREE_MODEL", "").strip()
    return slug if slug.endswith(":free") else _NEMOTRON_FREE_MODEL_DEFAULT


_DEFAULT_FREE_MODELS = [
    # Order: Nemotron free first, then best quality → smallest. The
    # chain stops at the first model that produces non-empty content.
    _NEMOTRON_FREE_MODEL_DEFAULT,
    "openai/gpt-oss-120b:free",
    "qwen/qwen3-coder:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "qwen/qwen3-next-80b-a3b-instruct:free",
    "meta-llama/llama-3.2-3b-instruct:free",
]


# ─── Pure helpers ────────────────────────────────────────────────────────

def _free_fallback_models() -> list[str]:
    """Free fallback chain, Nemotron first — always.

    OPENROUTER_FREE_MODELS may add/reorder the models AFTER Nemotron,
    but a stale env list must not remove the ordered free Nemotron
    fallback. Duplicates are dropped, order preserved."""
    raw = os.getenv("OPENROUTER_FREE_MODELS", "").strip()
    rest = ([m.strip() for m in raw.split(",") if m.strip()]
            if raw else list(_DEFAULT_FREE_MODELS))
    chain: list[str] = []
    for slug in [_nemotron_free_model(), *rest]:
        if slug not in chain:
            chain.append(slug)
    return chain


def _is_fallback_worthy(exc: Exception) -> bool:
    """Return True when the exception means the PRIMARY model is the
    problem (credit issue, rate limit, upstream 5xx, network blip,
    or a provider-side 400) and we should retry the same prompt
    against a free model. False when the prompt itself is broken
    (422, other 4xx) — retrying would just burn another model's
    quota for no win."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in _FALLBACK_STATUSES
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError,
                        httpx.ReadError, httpx.RemoteProtocolError)):
        return True
    return False


_ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:?\d{2})?")
_BUDGET_WORDS = ("budget", "spend limit", "spending limit", "daily limit",
                 "limit exceeded", "limit_source")
_AUTH_WORDS = ("invalid api key", "invalid key", "unauthorized",
               "authentication", "auth", "no auth credentials")


def _parse_openrouter_account_block(exc: Exception) -> dict | None:
    """Classify an OpenRouter 401/402/403 as an ACCOUNT-level block.

    Returns {"kind": "budget"|"auth"|"credits", "message": <clear,
    secret-free user-facing reason>, "reset_at": <iso or "">,
    "status": int} — or None when the error is model/prompt-level
    (e.g. a moderation 403), in which case the normal candidate walk
    still applies. Parses limit_source / reset fields wherever they
    sit in the body (error.metadata.*, error.*, top level) and falls
    back to the message text. Never echoes the raw body."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    status = exc.response.status_code
    if status not in (401, 402, 403):
        return None
    try:
        body = exc.response.json()
    except Exception:                                        # noqa: BLE001
        body = {}
    flat: dict = {}

    def _walk(node, depth=0):
        if depth > 4 or not isinstance(node, dict):
            return
        for k, v in node.items():
            if isinstance(v, dict):
                _walk(v, depth + 1)
            elif isinstance(v, (str, int, float)) and k not in flat:
                flat[str(k).lower()] = v

    _walk(body if isinstance(body, dict) else {})
    text = " ".join(str(v) for v in flat.values()).lower()
    if not text:
        try:
            text = (exc.response.text or "")[:500].lower()
        except Exception:                                    # noqa: BLE001
            text = ""
    limit_source = str(flat.get("limit_source") or "")
    reset_at = ""
    for key in ("reset_at", "resets_at", "reset", "reset_time",
                "retry_after", "limit_reset_at"):
        val = flat.get(key)
        if val:
            m = _ISO_TS_RE.search(str(val))
            reset_at = m.group(0) if m else str(val)[:64]
            break
    if not reset_at:
        m = _ISO_TS_RE.search(text)
        if m:
            reset_at = m.group(0)
    is_budget = bool(limit_source) or any(w in text for w in _BUDGET_WORDS)
    is_auth = status == 401 or any(w in text for w in _AUTH_WORDS)
    if status == 402:
        kind = "credits"
        message = "OpenRouter credits are exhausted."
    elif is_budget:
        kind = "budget"
        message = "OpenRouter daily budget is exhausted."
        if reset_at:
            message += f" It resets at {reset_at}."
    elif is_auth:
        kind = "auth"
        message = "OpenRouter rejected the API key (auth error)."
    else:
        return None
    return {"kind": kind, "message": message,
            "reset_at": reset_at, "status": status,
            "limit_source": limit_source[:80]}


def _retryable(exc: Exception) -> tuple[bool, int | None]:
    """Return (should_retry, http_status). Status is None for non-HTTP errors."""
    if isinstance(exc, httpx.HTTPStatusError):
        return (exc.response.status_code in _RETRY_STATUS,
                exc.response.status_code)
    # Network / timeout — transient by default
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError,
                        httpx.ReadError, httpx.RemoteProtocolError)):
        return (True, None)
    return (False, None)


def _retry_delay(attempt: int) -> float:
    """Full-jitter exponential backoff. attempt is 1-indexed."""
    cap = _BASE_DELAY_S * (2 ** (attempt - 1))
    return random.uniform(0, cap)


# ─── Unified entry-point ─────────────────────────────────────────────────

async def call_openrouter_model(
    model: str,
    system: str,
    user: str,
    max_tokens: int = 1000,
    temperature: float = 0.2,
    feature: Optional[str] = None,
    reasoning: Optional[dict] = None,
    provider_prefs: Optional[dict] = None,
) -> str:
    """Iter 165 — generic OpenRouter caller for the agents pipeline.

    Used by services.agents._call for ANY OpenRouter model (Kimi K2,
    Kimi K2.7 Code, Kimi K2.5, Kimi Thinking, Claude via OpenRouter,
    DeepSeek). The legacy `_call_claude` path goes through the
    Emergent LLM key instead — this function is the unified
    OpenRouter-only path so smart_router can pick any provider.

    Iter 212m-47 — Free-model fallback chain. If the requested paid
    model returns 402 (insufficient credits) / 429 / 5xx / network
    error, we transparently retry the same prompt against OpenRouter's
    `:free` tier models. The caller never has to know — they still get
    a usable completion string, with a log line marking which model
    actually answered.

    2026-09-12 — `feature` (e.g. "Loop Planning", "Self-Heal Retry",
    "Vision Describe") tags the OpenRouter dashboard's `X-Title` per
    call-site so background/guard traffic is distinguishable from
    user-facing traffic in openrouter.ai/logs — previously every
    caller shared one generic "AUREM" title. Optional, defaults to
    the generic title for any caller that hasn't been tagged yet.

    2026-02 — `reasoning` (OpenRouter's unified reasoning-tokens
    param, e.g. `{"effort": "high"}`) and `provider_prefs` (OpenRouter's
    `provider` routing-preferences block, e.g. `{"data_collection":
    "deny"}`) are passed straight through into the request payload
    when given. Both default to `None` (omitted from the payload) so
    every existing caller keeps today's exact request shape — only
    call-sites that explicitly opt in (e.g. `_call_glm_review` for
    Maxx review depth + private-repo data handling) are affected.

    Returns "" on any failure; the agents layer handles fallback so we
    keep this function thin and predictable.
    """
    # Session D · D-2a — lazy imports for the provider-specific
    # helpers still living in `services/llm/__init__.py`. Module-level
    # imports here would create a circular dependency (the parent
    # `__init__.py` imports THIS module at load time). Late-binding
    # via function-scope imports is Python's canonical fix.
    from services.llm import (
        _openrouter_key, _deepseek_direct_key, _groq_key,
        _DEEPSEEK_DIRECT_MODEL, _GROQ_MODEL,
        _call_deepseek_direct, _call_groq,
    )
    from ._state import (
        _set_finish_reason, _set_last_provider, _set_last_llm_failure,
        clear_last_llm_failure, get_last_provider,
        get_prompt_cache_context, prompt_caching_enabled,
    )

    api_key = _openrouter_key()
    if not api_key:
        logger.warning("OPENROUTER_API_KEY missing — call_openrouter_model returning empty")
        return ""
    headers = {
        "Authorization": f"Bearer {api_key}",
        # 2026-09-12 — decoupled from the general-purpose APP_URL env
        # var (which correctly tracks this deployment's OAuth-callback
        # domain, currently aurem.dev) — OpenRouter attribution is a
        # fixed branding value, not a per-deployment redirect URL.
        "HTTP-Referer": _OPENROUTER_REFERER,
        "X-Title": f"AUREM - {feature}" if feature else "AUREM",
        "Content-Type": "application/json",
    }
    # 2026-09-22 — Section 16 cost-efficiency fix. Opt-in, flag-gated
    # prompt caching. `LLM_PROMPT_CACHING_ENABLED` defaults ON (since
    # 2026-11-27; `=0` switches it off); even when on, the
    # `cache_control` marker only ever fires for a caller that
    # explicitly wrapped itself in `prompt_cache_context(...)`
    # (see _state.py) — every other caller gets the EXACT same
    # plain-string `system` content and payload shape as before
    # this change.
    #
    # `cache_control` (Anthropic's own mechanism, passed through by
    # OpenRouter) is the only one of the 4 providers in this file that
    # NEEDS an explicit marker — DeepSeek/GLM/LongCat cache
    # automatically server-side (confirmed via provider docs, see
    # SCALING_PLAN addendum / audit notes), so the marker is
    # DELIBERATELY restricted to `anthropic/` model slugs; applying it
    # to a non-Anthropic backend would be a silent no-op at best and
    # an unverified request-shape risk at worst.
    _caching_enabled = prompt_caching_enabled()
    _cache_hint = get_prompt_cache_context() if _caching_enabled else {"session_id": None, "cache_system": False}
    _use_cache_control = bool(_cache_hint.get("cache_system")) and model.startswith("anthropic/")
    _sticky_session_id = _cache_hint.get("session_id")
    system_content = (
        [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if _use_cache_control else system
    )
    base_messages = [
        {"role": "system", "content": system_content},
        {"role": "user",   "content": user},
    ]
    _timeout_s = float(os.getenv("LLM_HTTP_TIMEOUT_S", "25.0"))
    # 2026-09-08 — QA regression report Result 3 (live-reproduced):
    # exact-phrase degeneration loop ("your page" repeated 20+ times
    # in a table cell) on a short/low-entropy generation. Confirmed
    # via code read that NO OpenRouter call anywhere in this codebase
    # passed frequency_penalty/presence_penalty — a well-known lever
    # for exactly this failure mode. A modest, OpenAI-schema-standard
    # value meaningfully suppresses exact-token-sequence repetition
    # without perceptibly changing normal answer quality. Env-
    # overridable for easy tuning without a redeploy.
    _freq_penalty = float(os.getenv("LLM_FREQUENCY_PENALTY", "0.4"))
    # 2026-09-11 — founder re-repro'd the SAME exact-phrase degeneration
    # ("your page" x20+ in one table cell) live in production AFTER the
    # frequency_penalty fix above had already deployed (confirmed via
    # /api/health build_hash match). Root cause of the miss: OpenRouter
    # forwards `frequency_penalty` to the underlying engine (vLLM/SGLang
    # for GLM-5.2 + LongCat-2.0, both used here), but that alone doesn't
    # reliably stop a determined EXACT-token-sequence loop — that's what
    # `repetition_penalty` (a distinct, multiplicative lever, default 1.0
    # = neutral) is specifically for. Using a light 1.1 value (GLM-5.2's
    # own docs recommend ~1.05 to avoid heavier values causing cross-
    # lingual "drift") to stack with frequency_penalty for this failure
    # class without perceptibly changing normal answers.
    _rep_penalty = float(os.getenv("LLM_REPETITION_PENALTY", "1.1"))

    # Try the requested model first, then each free fallback in turn.
    candidates = [model] + [m for m in _free_fallback_models() if m != model]
    # Phase 3 (ORA speed plan) — flag LLM_FALLBACK_DEADLINE, default OFF:
    # `_dl` is None and everything below behaves exactly as before.
    from . import fallback_policy as _fbp
    _dl = _fbp.new_deadline()
    if _dl is not None:
        candidates = _fbp.order_candidates(candidates)
    last_exc: Exception | None = None
    _account_block: dict | None = None

    async def _try_deepseek_direct() -> tuple[str, bool]:
        """One DeepSeek-direct hop. Returns (content, abort_chain).
        401/402/429/5xx walk forward (bad key / balance / vendor);
        only a 422 prompt rejection aborts the whole chain."""
        if not _deepseek_direct_key():
            return "", False
        try:
            logger.warning(
                "call_openrouter_model: primary %r failed, "
                "trying DeepSeek direct (model=%s)…",
                model, _DEEPSEEK_DIRECT_MODEL,
            )
            ds_content = await _call_deepseek_direct(
                messages=[{"role": "user", "content": user}],
                system=system,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            if ds_content:
                logger.warning(
                    "call_openrouter_model: served by DeepSeek-direct model=%s",
                    _DEEPSEEK_DIRECT_MODEL,
                )
                _set_last_provider("deepseek_direct", _DEEPSEEK_DIRECT_MODEL)
                clear_last_llm_failure()
                return ds_content, False
            logger.warning("DeepSeek direct returned empty — walking chain")
        except Exception as dse:
            _status = (dse.response.status_code
                       if isinstance(dse, httpx.HTTPStatusError) else None)
            if _status == 422:
                logger.warning(
                    "DeepSeek direct rejected agent prompt (422) — aborting chain")
                return "", True
            logger.warning(
                "DeepSeek direct failed (status=%s, %r) — walking chain "
                "to next provider", _status, dse)
        return "", False

    for i, candidate in enumerate(candidates):
        if _dl is not None and i > 0 and _dl.expired():
            logger.warning(
                "call_openrouter_model: fallback deadline (%.0fs) reached after "
                "%d candidate(s) — stopping the chain", _fbp.total_budget_s(), i)
            break
        payload = {
            "model": candidate,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "frequency_penalty": _freq_penalty,
            "repetition_penalty": _rep_penalty,
            "messages": base_messages,
        }
        if _sticky_session_id:
            # 2026-09-22 — Section 16 fix. Sticky routing hint so
            # repeat calls in the same session land on the same
            # OpenRouter backend replica — this is what lets
            # DeepSeek/GLM/LongCat's AUTOMATIC server-side caching
            # actually get a hit instead of round-robining onto a
            # cold replica each time. Harmless if the model/provider
            # ignores it.
            payload["session_id"] = _sticky_session_id
        if reasoning:
            # 2026-02 — unified OpenRouter reasoning-tokens param
            # (e.g. {"effort": "high"}). Passed through verbatim only
            # when a caller opts in — see _call_glm_review.
            payload["reasoning"] = reasoning
        if provider_prefs:
            # 2026-02 — OpenRouter provider-routing preferences (e.g.
            # {"data_collection": "deny"} to restrict which upstream
            # hosts may serve the request). Passed through verbatim
            # only when a caller opts in — see _call_glm / _call_glm_review.
            payload["provider"] = provider_prefs
        # 2026-09-27 — OpenRouter's own documented end-user attribution
        # field (see openrouter.ai/docs/cookbook/administration/user-
        # tracking). Only set when a real caller tagged the ambient
        # context via `llm_user_context(...)` — internal guard/health-
        # check calls with no end-user attached simply omit it.
        from services.loop_token_ledger import current_ambient_user_id
        _ambient_user = current_ambient_user_id()
        if _ambient_user:
            payload["user"] = _ambient_user
        _t0 = time.monotonic()
        try:
            # P1/L3 — shared pooled client (was: `async with
            # httpx.AsyncClient(...)` — a fresh TCP/TLS pool per
            # candidate attempt, closed at the end of every call).
            # The shared client is NEVER closed here.
            _client = get_shared_client(_timeout_s)
            _post_kw = {} if _dl is None else {"timeout": _dl.call_timeout(_timeout_s)}
            r = await _client.post(OPENROUTER_URL, headers=headers, json=payload, **_post_kw)
            r.raise_for_status()
            data = r.json()
            _latency_ms = (time.monotonic() - _t0) * 1000
            _msg = data["choices"][0]["message"]
            # 2026-08-25 — defensive guard (see openrouter_providers.py
            # `_call_deepseek` for the customer-facing incident this
            # fixed): a non-dict `message` shape must raise a normal
            # Exception the surrounding try/except already handles,
            # not an uncaught AttributeError.
            if not isinstance(_msg, dict):
                raise TypeError(f"message is {type(_msg).__name__}, expected dict")
            content = (_msg.get("content") or "").strip()
            # Iter 427 — remember whether the model was cut off at the
            # output cap (finish_reason == "length").
            try:
                _set_finish_reason(data["choices"][0].get("finish_reason"))
            except Exception:                                # noqa: BLE001
                _set_finish_reason(None)
            if _caching_enabled:
                # 2026-09-22 — measurement hook. Anthropic/OpenRouter
                # surface cache hit/write token counts inside `usage`
                # (`cache_read_input_tokens` / `cache_creation_input_tokens`,
                # or the OpenAI-normalized `prompt_tokens_details.cached_tokens`
                # depending on provider). Log-only — never changes the
                # return shape — so a live before/after run can be read
                # straight out of the backend log.
                logger.info(
                    "prompt_caching: model=%s cache_system=%s session_id=%s usage=%r",
                    candidate, _use_cache_control, bool(_sticky_session_id),
                    (data or {}).get("usage"),
                )
            # Iter 309 · Pre-Phase-1 — loop-token accounting.
            # No-op unless a loop context is active (see
            # loop_token_ledger.loop_call_context).
            try:
                from services.loop_token_ledger import log_llm_usage
                await log_llm_usage(
                    candidate,
                    (data or {}).get("usage") or {},
                    temperature=temperature,
                )
            except Exception as _e:
                # Same rationale as _call_deepseek:738 — non-fatal
                # fail-open, but log at debug for grep-ability.
                logger.debug(
                    "[silent-catch] llm.py:1104 in call_openrouter_model "
                    "— loop_token_ledger.log_llm_usage failed: %r", _e,
                )
            # 2026-09-27 P0 — REAL per-user cost ledger. Unconditional
            # (unlike log_llm_usage above, which is loop-only): every
            # real OpenRouter call, chat/scan/loop/everything, now
            # writes its REAL provider-reported cost — this is the
            # root-cause fix for the token-meter showing "Used: 0"
            # despite real chat/scan activity.
            try:
                from services.loop_token_ledger import log_real_usage
                await log_real_usage(
                    candidate,
                    (data or {}).get("usage") or {},
                    generation_id=(data or {}).get("id"),
                    feature=feature,
                    latency_ms=_latency_ms,
                    status="ok",
                )
            except Exception as _e:
                logger.debug(
                    "[silent-catch] call_openrouter_model — "
                    "loop_token_ledger.log_real_usage failed: %r", _e,
                )
            if not content:
                # 2027-01-01 — an empty 200 is a failure, not a reply.
                # Returning "" here stopped the chain before the free
                # Nemotron fallback ever ran (longcat empty incident).
                logger.warning(
                    "call_openrouter_model: %r returned empty — "
                    "walking to next fallback", candidate)
                if _dl is not None:
                    _fbp.BREAKER.record_fail(candidate)
                last_exc = RuntimeError(f"{candidate} returned empty content")
                continue
            if _dl is not None:
                _fbp.BREAKER.record_ok(candidate)
            if i > 0:
                logger.warning(
                    "call_openrouter_model: primary %r failed, served by free fallback %r",
                    model, candidate,
                )
                _set_last_provider("openrouter", candidate)
            else:
                _set_last_provider("openrouter", candidate)
            clear_last_llm_failure()
            return content
        except Exception as e:
            last_exc = e
            if _dl is not None:
                (_fbp.BREAKER.record_fail if _is_fallback_worthy(e)
                 else _fbp.BREAKER.release)(candidate)
            if not _is_fallback_worthy(e):
                # Prompt-level bug (422 / other non-fallback 4xx).
                # Don't burn extra free quota — surface the failure.
                logger.warning("call_openrouter_model(%s) non-retryable: %r", candidate, e)
                _st = (e.response.status_code
                       if isinstance(e, httpx.HTTPStatusError) else None)
                _set_last_llm_failure(
                    f"Model provider rejected the request"
                    + (f" (HTTP {_st})" if _st else "") + ".",
                    kind="rejected", status=_st)
                try:
                    from services.loop_token_ledger import log_real_usage
                    await log_real_usage(
                        candidate, {}, feature=feature,
                        latency_ms=(time.monotonic() - _t0) * 1000,
                        status="failed", error_reason=f"{type(e).__name__}: {str(e)[:200]}",
                    )
                except Exception as _e:
                    logger.debug("[silent-catch] call_openrouter_model failed-row log skipped: %r", _e)
                return ""
            logger.warning(
                "call_openrouter_model(%s) fallback-worthy failure (%d/%d): %r",
                candidate, i + 1, len(candidates), e,
            )
            # Account-level block: auth blocks every OpenRouter model;
            # credits/budget only block PAID models, so the free
            # Nemotron chain still walks (2027-01-01).
            _block = _parse_openrouter_account_block(e)
            if _block is not None:
                _account_block = _block
                _set_last_llm_failure(
                    _block["message"], kind=_block["kind"],
                    reset_at=_block.get("reset_at") or "",
                    status=_block.get("status"))
                logger.warning(
                    "call_openrouter_model: OpenRouter %s block (HTTP %s, "
                    "limit_source=%s, reset_at=%s) — %d OR candidate(s) "
                    "remain in chain",
                    _block["kind"], _block.get("status"),
                    _block.get("limit_source") or "-", _block.get("reset_at") or "-",
                    len(candidates) - i - 1)
                if _block["kind"] == "auth":
                    # Bad key blocks every OpenRouter model, free ones
                    # included — go straight to the direct providers.
                    break
                # Credits/budget exhausted on PAID models: the free
                # chain (Nemotron first) costs nothing, so walk it
                # before any paid direct hop.
                continue
    # Free chain exhausted (or auth-blocked): DeepSeek direct, then
    # Groq. Free Nemotron always gets its turn before paid hops.
    ds_content, _abort = await _try_deepseek_direct()
    if ds_content:
        return ds_content
    if _abort:
        return ""
    # Iter 212m-49 — All OpenRouter candidates exhausted. Try the Groq
    # emergency net before giving up. Vendor-independent infra so an
    # OpenRouter-wide outage / global-free-tier 429 storm still gets
    # the user a usable answer.
    if _groq_key():
        try:
            logger.warning(
                "call_openrouter_model: chain exhausted, trying Groq emergency "
                "(model=%s) for primary=%r",
                _GROQ_MODEL, model,
            )
            content = await _call_groq(
                messages=[{"role": "user", "content": user}],
                system=system,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            if content:
                _prov = get_last_provider()
                _served = (_prov.get("model")
                           if _prov.get("provider") == "groq" and _prov.get("model")
                           else _GROQ_MODEL)
                logger.warning(
                    "call_openrouter_model: served by Groq fallback model=%s",
                    _served,
                )
                _set_last_provider("groq", _served)
                clear_last_llm_failure()
                return content
        except Exception as ge:
            logger.error(
                "Groq emergency fallback ALSO failed inside call_openrouter_model: %r",
                ge,
            )
    logger.error(
        "call_openrouter_model: all %d candidates exhausted (primary=%r). Last error: %r",
        len(candidates), model, last_exc,
    )
    if _account_block is None:
        _st = (last_exc.response.status_code
               if isinstance(last_exc, httpx.HTTPStatusError) else None)
        _set_last_llm_failure(
            "All model providers failed"
            + (f" (last error HTTP {_st})" if _st else "")
            + ". Try again shortly.",
            kind="chain_exhausted", status=_st)
    try:
        from services.loop_token_ledger import log_real_usage
        await log_real_usage(
            model, {}, feature=feature, status="failed",
            error_reason=f"chain_exhausted: {type(last_exc).__name__ if last_exc else 'unknown'}: "
                         f"{str(last_exc)[:200] if last_exc else 'no candidates'}",
        )
    except Exception as _e:
        logger.debug("[silent-catch] call_openrouter_model exhausted-row log skipped: %r", _e)
    return ""


# ─── True streaming (P1/L2) ──────────────────────────────────────────

async def stream_openrouter_model(
    model: str,
    system: str,
    user: str,
    max_tokens: int = 1000,
    temperature: float = 0.2,
    feature: Optional[str] = None,
    reasoning: Optional[dict] = None,
    provider_prefs: Optional[dict] = None,
) -> AsyncIterator[str]:
    """True-streaming OpenRouter caller — the primitive the main chat
    path was missing (P1/L2).

    Yields provider-sized text deltas AS THEY ARRIVE over SSE
    (``stream=True``): no fixed re-chunking, no pacing sleep. The
    caller forwards each delta straight to the UI — the exact
    opposite of the old main-path shape (buffer the whole reply,
    then dribble it out 6 chars / 12 ms).

    Same request shape as :func:`call_openrouter_model` (headers,
    penalties, sticky ``session_id``, ``reasoning`` / ``provider``
    passthrough, ``user`` attribution) and the same candidate chain
    (primary + ``:free`` fallbacks, ``_is_fallback_worthy`` gating)
    — but the chain only walks BEFORE the first delta. Once tokens
    flow the model is committed: a mid-stream fallback would splice
    two models' text together, so a mid-stream error raises instead
    (same rule as ``ora_chat_v2.llm_client.stream_chat``).

    Differences from the buffered caller, by design:
      • OpenRouter chain only. The DeepSeek-direct / Groq emergency
        hops are buffered-only transports and stay available through
        :func:`call_openrouter_model` — a streaming caller that needs
        them should fall back to the buffered call on exhaustion.
      • An empty stream (HTTP 200, zero deltas) ends the iteration
        with nothing yielded — mirroring the buffered caller, which
        returns empty content as success rather than walking the
        chain on empty.
      • On exhaustion BEFORE any token, raises the last error (the
        caller decides the fallback) instead of returning ``""``.

    Uses the shared pooled client (L3). Ledger rows are written once
    the stream completes, best-effort, from whatever ``usage`` the
    final SSE chunk carried (often absent — OpenRouter only reports
    usage on streams that request it).
    """
    from services.llm import _openrouter_key
    from ._state import _set_finish_reason, _set_last_provider, get_prompt_cache_context, prompt_caching_enabled

    api_key = _openrouter_key()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY not set")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "HTTP-Referer": _OPENROUTER_REFERER,
        "X-Title": f"AUREM - {feature}" if feature else "AUREM",
        "Content-Type": "application/json",
    }
    _caching_enabled = prompt_caching_enabled()
    _cache_hint = get_prompt_cache_context() if _caching_enabled else {"session_id": None, "cache_system": False}
    _use_cache_control = bool(_cache_hint.get("cache_system")) and model.startswith("anthropic/")
    _sticky_session_id = _cache_hint.get("session_id")
    system_content = (
        [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        if _use_cache_control else system
    )
    base_messages = [
        {"role": "system", "content": system_content},
        {"role": "user",   "content": user},
    ]
    _timeout_s = float(os.getenv("LLM_HTTP_TIMEOUT_S", "25.0"))
    _freq_penalty = float(os.getenv("LLM_FREQUENCY_PENALTY", "0.4"))
    _rep_penalty = float(os.getenv("LLM_REPETITION_PENALTY", "1.1"))

    candidates = [model] + [m for m in _free_fallback_models() if m != model]
    client = get_shared_client(_timeout_s)
    last_exc: Exception | None = None
    for i, candidate in enumerate(candidates):
        payload = {
            "model": candidate,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "frequency_penalty": _freq_penalty,
            "repetition_penalty": _rep_penalty,
            "messages": base_messages,
            "stream": True,
        }
        if _sticky_session_id:
            payload["session_id"] = _sticky_session_id
        if reasoning:
            payload["reasoning"] = reasoning
        if provider_prefs:
            payload["provider"] = provider_prefs
        from services.loop_token_ledger import current_ambient_user_id
        _ambient_user = current_ambient_user_id()
        if _ambient_user:
            payload["user"] = _ambient_user
        _t0 = time.monotonic()
        _saw_first = False
        _usage: dict = {}
        _generation_id = None
        _finish = None  # Iter 430 — why this stream ended
        try:
            async with client.stream(
                "POST", OPENROUTER_URL, headers=headers, json=payload,
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        evt = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(evt, dict):
                        _generation_id = evt.get("id") or _generation_id
                        _usage = evt.get("usage") or _usage
                        choices = evt.get("choices") or []
                        _choice0 = choices[0] if choices else {}
                        delta = ((_choice0.get("delta") or {}).get("content")
                                 if isinstance(_choice0, dict) else None)
                        if isinstance(_choice0, dict) and _choice0.get("finish_reason"):
                            _finish = _choice0.get("finish_reason")
                        if delta:
                            _saw_first = True
                            yield delta
            # Stream ended. Zero deltas = empty success (buffered
            # parity — do not walk the chain on empty).
            _latency_ms = (time.monotonic() - _t0) * 1000
            try:
                from services.loop_token_ledger import (
                    log_llm_usage, log_real_usage,
                )
                await log_llm_usage(candidate, _usage, temperature=temperature)
            except Exception as _e:  # noqa: BLE001 — fail-open ledger
                logger.debug("[silent-catch] stream_openrouter_model log_llm_usage failed: %r", _e)
            try:
                from services.loop_token_ledger import log_real_usage
                await log_real_usage(
                    candidate, _usage, generation_id=_generation_id,
                    feature=feature, latency_ms=_latency_ms, status="ok",
                )
            except Exception as _e:  # noqa: BLE001 — fail-open ledger
                logger.debug("[silent-catch] stream_openrouter_model log_real_usage failed: %r", _e)
            if i > 0:
                logger.warning(
                    "stream_openrouter_model: primary %r failed, served by free fallback %r",
                    model, candidate,
                )
            _set_last_provider("openrouter", candidate)
            # Iter 430 — same contract as the buffered client (iter 427):
            # "length" means the reply was cut at the output-token cap.
            _set_finish_reason(_finish)
            return
        except Exception as e:
            last_exc = e
            if _saw_first:
                # Committed mid-stream: never splice a fallback
                # model's text onto a partial reply.
                logger.warning(
                    "stream_openrouter_model(%s) failed mid-stream after first token: %r",
                    candidate, e,
                )
                raise
            if not _is_fallback_worthy(e):
                logger.warning("stream_openrouter_model(%s) non-retryable: %r", candidate, e)
                raise
            logger.warning(
                "stream_openrouter_model(%s) fallback-worthy failure (%d/%d): %r",
                candidate, i + 1, len(candidates), e,
            )
            # 2026-12-31 — account block (budget/auth): remaining OR
            # candidates hit the same wall; stop and let the caller
            # fall back to the buffered direct-provider chain.
            if isinstance(e, httpx.HTTPStatusError):
                try:
                    await e.response.aread()
                except Exception:                            # noqa: BLE001
                    pass
            _block = _parse_openrouter_account_block(e)
            if _block is not None:
                from ._state import _set_last_llm_failure
                _set_last_llm_failure(
                    _block["message"], kind=_block["kind"],
                    reset_at=_block.get("reset_at") or "",
                    status=_block.get("status"))
                logger.warning(
                    "stream_openrouter_model: OpenRouter %s block — "
                    "skipping remaining OR candidates", _block["kind"])
                raise
            continue
    logger.error(
        "stream_openrouter_model: all %d candidates exhausted (primary=%r). Last error: %r",
        len(candidates), model, last_exc,
    )
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("OpenRouter stream failed: no candidate models returned")
