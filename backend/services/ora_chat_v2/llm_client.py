"""
services/ora_chat_v2/llm_client.py — Admin ORA Chat rebuild, P2.

Vendor-swappable OpenAI-compatible client. Resolution priority per
role ('chat'/'vision'):
  1. MOCK_LLM=true always wins (deterministic mock, no network).
  2. Env OPENROUTER_API_KEY (Aurem Deploy Environment — one place for
     every key, founder order 2026-12-30). Model/label/params still
     come from the active config when present; only the key is env's.
  3. The admin's active `llm_configs` entry for that role, then env
     fallback: LLM_BASE_URL/LLM_API_KEY/LLM_MODEL, or
     LLM_VISION_BASE_URL/LLM_VISION_API_KEY/LLM_VISION_MODEL.
No vendor name anywhere in code — the vendor lives entirely in #2/#3.
"""
from __future__ import annotations

import logging
import os
import time as _time
from typing import AsyncIterator, Optional

logger = logging.getLogger(__name__)

_TIMEOUT_S = float(os.getenv("LLM_TIMEOUT_S", "45.0"))

# X1 hardening (2026-08-30, overnight-loop-2 P0) — read ONCE at process
# import, not on every call. Before this fix, `is_mock()` re-read
# `os.getenv` on every single request, so an in-place `.env` edit +
# supervisor restart mid-session could silently flip live-serving
# behaviour for real, in-flight users with zero warning. Reading it
# once at import time means the only way to change it is a real
# process restart — a deliberate, logged event (see main.py boot log)
# — never a value that can drift underneath an already-running
# request. NOTE (honest limitation, flagged NEEDS-FOUNDER in
# REPORT-x1-crossproject.md): this pod has exactly ONE running
# backend process serving all traffic — there is no separate
# Preview-vs-Production process to isolate. True environment
# isolation requires a genuinely separate deployment; this fix makes
# a flip immutable-per-process, it does not create a second process.
_MOCK_LLM_AT_BOOT = os.getenv("MOCK_LLM", "false").strip().lower() in ("1", "true", "yes", "on")
logger.warning("llm_client boot: MOCK_LLM=%s (read once, immutable for this process)",
               _MOCK_LLM_AT_BOOT)


def is_mock() -> bool:
    return _MOCK_LLM_AT_BOOT


async def _resolve(db, role: str) -> dict:
    if role == "vision":
        env_base, env_key, env_model = "LLM_VISION_BASE_URL", "LLM_VISION_API_KEY", "LLM_VISION_MODEL"
    else:
        env_base, env_key, env_model = "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"
    if db is not None:
        try:
            from services import llm_config
            active = await llm_config.get_active_config(db, role)
            if active:
                # Env key wins over the DB-stored key: keys live in one
                # place (Aurem Deploy Environment). A stale DB key must
                # never shadow a rotated env key.
                _env_or_key = os.environ.get("OPENROUTER_API_KEY") or ""
                return {"base_url": active["base_url"],
                        "api_key": _env_or_key or active["api_key"],
                        "model": active["model"], "label": active["label"],
                        "source": "env" if _env_or_key else "db",
                        # F3 — sampling params travel with the config;
                        # _resolve used to drop them, so the provider
                        # default (~1.0) applied on every v2 call.
                        "params": active.get("params") or {}}
        except Exception as e:                                    # noqa: BLE001
            logger.warning("llm_client: active-config lookup failed, using env: %r", e)
    return {"base_url": os.environ.get(env_base, "") or (
                "https://openrouter.ai/api/v1" if os.environ.get("OPENROUTER_API_KEY") else ""),
            "api_key": os.environ.get("OPENROUTER_API_KEY") or os.environ.get(env_key) or "",
            "model": os.environ.get(env_model, ""),
            "label": None, "source": "env", "params": {}}


def _sampling_params(resolved: dict) -> tuple:
    """Temperature/top_p for the provider call (F3): from the active
    config's `params` when present, else deterministic defaults
    (temperature 0.2, top_p 1.0). A non-numeric stored value falls
    back to the default rather than breaking the call."""
    params = resolved.get("params") or {}

    def _num(key, default):
        try:
            v = params.get(key)
            return default if v is None else float(v)
        except (TypeError, ValueError):
            return default

    return _num("temperature", 0.2), _num("top_p", 1.0)


async def model_name(db=None, vision: bool = False) -> str:
    resolved = await _resolve(db, "vision" if vision else "chat")
    return resolved["model"]


async def _mock_stream(messages: list, tools: Optional[list]) -> AsyncIterator[dict]:
    """Deterministic mock responder — no network call. Echoes the last
    user turn + confirms tool/action visibility, so the full pipeline
    (tool loop, action-proposal parsing, streaming UI) is exercisable
    end-to-end before the real key lands. Flip MOCK_LLM=false + set an
    active config (or LLM_API_KEY) to go live — no other code change
    needed."""
    last_user = ""
    for m in reversed(messages):
        if m.get("role") == "user":
            last_user = m.get("content") or ""
            break
    reply = (
        f"[MOCK_LLM \u2014 no active model yet] Saw your message: "
        f"\u201c{last_user[:200]}\u201d. {len(tools or [])} tool(s) visible "
        f"this turn. This is a deterministic mock reply so the pipeline "
        f"can be tested end-to-end before a real model is wired up. "
        f"Next actions: (1) add a provider in Settings -> Models & LLM, "
        f"(2) flip MOCK_LLM=false and smoke-test with a real call."
    )
    for i in range(0, len(reply), 24):
        yield {"type": "delta", "content": reply[i:i + 24]}
    yield {"type": "usage", "input_tokens": max(1, len(str(messages)) // 4),
           "output_tokens": max(1, len(reply) // 4)}
    yield {"type": "done"}


def finalize_tool_calls(tool_accum: dict) -> list:
    """Turn the streamed tool-call slots into calls. Arguments the model
    wrote as almost-JSON are repaired losslessly; arguments that cannot be
    read are NOT turned into `{}` (that used to run the tool on empty
    arguments) but flagged with `arguments_error` so the engine skips the
    tool and asks the model to send them again."""
    from services.llm_json_repair import parse_tool_arguments
    calls = []
    for slot in tool_accum.values():
        args, err, _repaired = parse_tool_arguments(slot.get("arguments") or "")
        call = {"id": slot["id"], "name": slot["name"], "arguments": args}
        if err:
            call["arguments_error"] = err
        calls.append(call)
    return calls


async def stream_chat(*, messages: list, tools: Optional[list] = None,
                       reasoning: bool = False, vision: bool = False,
                       max_tokens: int = 2000, db=None,
                       user_id: Optional[str] = None) -> AsyncIterator[dict]:
    """Yields {"type": "resolved"|"delta"|"tool_calls"|"usage"|"done"|"error", ...}.

    `resolved` is always the first event (model/label/source that will
    service this call) so the caller can log which config serviced
    each turn's cost, before any token spend happens.

    Tool-call deltas arrive from the provider in index-addressed
    fragments; they're accumulated internally and only surfaced once
    complete, as one `{"type": "tool_calls", "calls": [...]}` event
    right before `done`.

    `user_id` (R6, 2026-08-28): when provided (and MOCK_LLM is off),
    a real per-plan USD cap is checked HERE, right after resolution
    and BEFORE the provider is ever called — zero tokens are spent
    past the cap. Founder/admin accounts are unlimited (matches every
    other cap in this codebase). Real spend is logged after a
    successful call regardless, so the cap stays accurate turn over
    turn. See services/llm_usd_cap.py.
    """
    role = "vision" if vision else "chat"

    if is_mock():
        # X1 hardening — every live mock resolution is now a durable,
        # queryable fact (not just a chat-bubble string a user has to
        # notice and interpret). Fire-and-forget; never blocks the reply.
        logger.warning("MOCK_DETECTED_IN_LIVE: chat_stream resolved to mock (user_id=%s)",
                        user_id)
        if db is not None:
            try:
                from services.trust_surface_events import log_trust_event
                await log_trust_event(db, "mock_detected_in_live",
                                       user_id=user_id or "unknown", path="chat_stream")
            except Exception as e:                                   # noqa: BLE001
                logger.debug("mock_detected_in_live log skipped: %r", e)
        yield {"type": "resolved", "model": "mock", "label": "MOCK_LLM", "source": "mock"}
        async for evt in _mock_stream(messages, tools):
            yield evt
        return

    # Context cap: refuse an over-size assembled prompt BEFORE any
    # resolution, cap lookup or provider call: zero tokens spent.
    from services.llm_perf import check_prompt, refusal_text
    _over = check_prompt([messages, tools])
    if _over:
        logger.warning("ora_chat_v2 context_too_large est_tokens=%d limit=%d",
                       _over["estimated_tokens"], _over["limit"])
        yield {"type": "error", "error": "context_too_large",
               "detail": refusal_text(_over), **_over}
        return

    resolved = await _resolve(db, role)
    if not resolved["api_key"]:
        yield {"type": "error", "error": "llm_api_key_missing"}
        return
    yield {"type": "resolved", "model": resolved["model"],
           "label": resolved["label"] or resolved["model"], "source": resolved["source"]}

    rates = None
    if user_id and db is not None:
        from services.llm_rate_table import get_rate_table, cost_usd as _cost_usd
        from services.llm_usd_cap import assert_within_usd_cap, LLMUsdCapExceeded
        rates = await get_rate_table(db)
        est_input_tokens = max(1, len(str(messages)) // 4)
        est_cost = _cost_usd(rates, resolved["model"], est_input_tokens, max_tokens)
        try:
            await assert_within_usd_cap(db, user_id=user_id, est_cost_usd=est_cost)
        except LLMUsdCapExceeded as e:
            yield {"type": "error", "error": "monthly_limit_reached", "detail": e.message}
            return

    # 2026-09-27 — P0-1(e)/P1-7 root cause: this was the one LLM call
    # site in the codebase with NO HTTP-Referer/X-Title headers and no
    # `user` field, confirmed by grep against every other call site
    # (services/llm/openrouter_client.py, openrouter_providers.py,
    # services/ora_chat/providers.py, advisor_vision.py, etc., which
    # all set these). That's why the founder's OpenRouter dashboard
    # rows for /ora (gpt-oss-20b) showed app "Unknown" and no Client
    # User ID — those rows all came from here.
    default_headers = {
        "HTTP-Referer": os.getenv("OPENROUTER_REFERER", "https://auremcto.com"),
        "X-Title": "AUREM - ORA Founder Chat",
    }
    # P1/L3 — shared pooled AsyncOpenAI client (was: constructed
    # fresh inside EVERY stream_chat call). Keyed by (base_url,
    # api_key, timeout, headers) in services.llm._http; NEVER closed
    # here — the pool lives for the process lifetime.
    from services.llm._http import get_shared_openai_client
    client = get_shared_openai_client(
        base_url=resolved["base_url"], api_key=resolved["api_key"],
        timeout=_TIMEOUT_S, default_headers=default_headers,
    )
    extra_body: dict = {}
    if reasoning:
        extra_body[os.getenv("LLM_REASONING_PARAM", "enable_thinking")] = True
    # 2026-11-27 — sticky session_id for the provider's server-side
    # cache: the chat turn's session (set by engine.run_turn via
    # prompt_cache_context) rides along the same way the raw
    # transports already send it, so repeat turns route to the same
    # warm replica. OpenRouter-only: this client is vendor-swappable,
    # and a strict non-OpenRouter endpoint could 400 on an unknown
    # top-level field. No cache_control marker here on purpose — see
    # engine.run_turn for why the chat path never stamps one.
    from services.llm._state import get_prompt_cache_context
    _sid = get_prompt_cache_context().get("session_id")
    if _sid and "openrouter" in (resolved["base_url"] or "").lower():
        extra_body["session_id"] = _sid

    tool_accum: dict[int, dict] = {}
    _saw_content = False
    usage: dict = {}
    # F4 — finish_reason "length" means the provider stopped at the
    # token cap: the reply is cut off mid-sentence, not complete.
    truncated = False
    _t0 = _time.monotonic()
    _ttft_ms = None            # time to the FIRST output delta, None if none came
    try:
        temperature, top_p = _sampling_params(resolved)
        stream = await client.chat.completions.create(
            model=resolved["model"],
            messages=messages,
            tools=tools or None,
            tool_choice="auto" if tools else None,
            stream=True,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            # `user` is OpenRouter's documented end-user attribution
            # field (distinct from HTTP-Referer/X-Title, which just
            # tag the *app*) — this is what populates "Client User ID"
            # in the OpenRouter dashboard logs the founder was reading.
            user=user_id or None,
            extra_body=extra_body or None,
        )
        async for chunk in stream:
            choice = (chunk.choices or [None])[0]
            if choice is None:
                continue
            # F4 — read finish_reason on every chunk; "length" is the
            # provider telling us the reply was truncated at the cap.
            if getattr(choice, "finish_reason", None) == "length":
                truncated = True
            delta = choice.delta
            if _ttft_ms is None and (getattr(delta, "content", None)
                                     or getattr(delta, "tool_calls", None)):
                _ttft_ms = (_time.monotonic() - _t0) * 1000
            if getattr(delta, "content", None):
                _saw_content = True
                yield {"type": "delta", "content": delta.content}
            for tc in (getattr(delta, "tool_calls", None) or []):
                slot = tool_accum.setdefault(
                    tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function and tc.function.name:
                    slot["name"] = tc.function.name
                if tc.function and tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
            u = getattr(chunk, "usage", None)
            if u:
                usage = {"input_tokens": u.prompt_tokens or 0,
                          "output_tokens": u.completion_tokens or 0}
                # 2026-11-27 — keep the provider-reported cached-token
                # count: log_real_usage already records it into
                # real_llm_usage (the cache-stats endpoint reads it
                # from there), but only when the usage dict carries
                # it — without this the chat path always logged 0.
                # isinstance guard: test fakes yield Mock-ish usage
                # objects whose attributes are not real ints.
                try:
                    _cached = getattr(getattr(u, "prompt_tokens_details", None),
                                      "cached_tokens", None)
                    if isinstance(_cached, int) and _cached > 0:
                        usage["cached_tokens"] = _cached
                except Exception as e:                              # noqa: BLE001
                    logger.debug("cached_tokens read skipped: %r", e)
    except Exception as e:  # noqa: BLE001
        logger.warning("ora_chat_v2 llm_client stream error: %r", e)
        try:
            from services.loop_token_ledger import log_real_usage
            await log_real_usage(
                resolved["model"], {}, status="failed",
                error_reason=f"{type(e).__name__}: {str(e)[:200]}",
                latency_ms=(_time.monotonic() - _t0) * 1000,
                ttft_ms=_ttft_ms, mode=role,
            )
        except Exception as _e:                                # noqa: BLE001
            logger.debug("[silent-catch] llm_client stream-error row log skipped: %r", _e)
        yield {"type": "error", "error": type(e).__name__, "detail": str(e)[:200]}
        return

    if tools and not _saw_content and not tool_accum:
        # Empty prompt-mode reply: retry once forcing a tool call.
        try:
            temperature, top_p = _sampling_params(resolved)
            stream = await client.chat.completions.create(
                model=resolved["model"], messages=messages, tools=tools,
                tool_choice="required", stream=True, max_tokens=max_tokens,
                temperature=temperature, top_p=top_p, user=user_id or None,
                extra_body=extra_body or None)
            async for chunk in stream:
                choice = (chunk.choices or [None])[0]
                if choice is None:
                    continue
                delta = choice.delta
                if getattr(delta, "content", None):
                    yield {"type": "delta", "content": delta.content}
                for tc in (getattr(delta, "tool_calls", None) or []):
                    slot = tool_accum.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                    if tc.id: slot["id"] = tc.id
                    if tc.function and tc.function.name: slot["name"] = tc.function.name
                    if tc.function and tc.function.arguments: slot["arguments"] += tc.function.arguments
        except Exception as e:  # noqa: BLE001
            logger.warning("empty-reply force-tools retry failed: %r", e)
    if tool_accum:
        yield {"type": "tool_calls", "calls": finalize_tool_calls(tool_accum)}
    if truncated:
        # F4 — explicit truncation signal so the engine (and the
        # founder) never mistakes a cut-off reply for a complete one.
        yield {"type": "truncated", "finish_reason": "length"}
    if usage:
        if user_id and db is not None:
            from services.llm_rate_table import get_rate_table, cost_usd as _cost_usd
            from services.llm_usd_cap import record_usd_spend
            try:
                if rates is None:
                    rates = await get_rate_table(db)
                real_cost = _cost_usd(rates, resolved["model"],
                                       usage["input_tokens"], usage["output_tokens"])
                await record_usd_spend(
                    db, user_id=user_id, model=resolved["model"],
                    input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                    cost_usd=real_cost)
            except Exception as e:                              # noqa: BLE001
                logger.warning("llm_usd_cap: record_usd_spend failed: %r", e)
        # 2026-09-27 MASTER TASK Part A — the ONE canonical ledger row
        # for this turn's LLM call, in addition to the cap-tracking
        # write above (kept as-is — different concern, don't break
        # it). `real_llm_usage` is what /tokens, admin user detail,
        # /admin/agent-tokens, /admin/token-pnl and /analytics all
        # read from now.
        try:
            from services.loop_token_ledger import log_real_usage
            await log_real_usage(
                resolved["model"], usage, status="ok",
                latency_ms=(_time.monotonic() - _t0) * 1000,
                ttft_ms=_ttft_ms, mode=role,
            )
        except Exception as e:                                  # noqa: BLE001
            logger.debug("[silent-catch] llm_client usage-row log skipped: %r", e)
        yield {"type": "usage", **usage}
    if _ttft_ms is not None:
        from services.llm_perf import slow_ttft_ms
        if _ttft_ms > slow_ttft_ms():
            logger.warning("slow_ttft model=%s ttft_ms=%.0f threshold_ms=%.0f",
                           resolved["model"], _ttft_ms, slow_ttft_ms())
    yield {"type": "done"}
