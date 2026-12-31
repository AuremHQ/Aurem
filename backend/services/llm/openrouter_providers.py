"""services/llm/openrouter_providers.py — provider-specific wrappers.

Session D · D-2c (LLM Split Phase 4, 2026-02) — extracted from
`services/llm/__init__.py`. Concern boundary vs. `openrouter_client.py`:

  • `openrouter_client.py`  — TRANSPORT MECHANICS
      (retry/backoff policy, fallback ladder, HTTP call). Provider-
      agnostic — could serve any OpenAI-compatible endpoint.
  • `openrouter_providers.py` (this file) — PROVIDER-SPECIFIC CONFIGS
      (model slugs, per-model default max_tokens/temperature, empty-
      response fallback strategy). Depends on the transport layer.

The 3 helpers here (`_call_claude`, `_call_glm`, `_call_longcat`) are
all thin adapters over `call_openrouter_model` — they set a specific
`model=` slug, apply provider-defensive fallbacks (e.g. empty Claude
response → DeepSeek retry, empty LongCat mid-session → GLM), and
own the provider-specific tuning knobs.

`_openrouter_key()` STAYS in `services/llm/__init__.py` because
`_call_deepseek` (still living there) also uses it — moving it here
would create bi-directional coupling for a one-line env-var read.

Monkeypatch contract (Session D · D-2c):
    Tests that patch `_call_claude` / `_call_glm` / `_call_longcat`
    to force specific fallback branches should target THIS module
    (`services.llm.openrouter_providers`) — patching the re-export
    on `services.llm` still works for lookups routed through the
    module's `__globals__` (Python name resolution walks to the
    parent namespace), but the canonical target is more robust
    against future refactors that inline references.
"""
from __future__ import annotations

import logging
import os
import re as _re
import time
from datetime import datetime, timezone
from typing import Optional


logger = logging.getLogger(__name__)


# ─── Claude — Anthropic sonnet, code tasks ────────────────────────────
# Iter 212g — OpenRouter accepts dotted version IDs
# (`anthropic/claude-sonnet-4.5`) NOT the dash-date Anthropic-native
# format (`claude-sonnet-4-5-20250929`) which we were sending until
# prod logs showed 400 Bad Request from OpenRouter on every Claude
# call. Verified against `GET https://openrouter.ai/api/v1/models`.
_CLAUDE_MODEL = os.getenv(
    "CLAUDE_MODEL", "anthropic/claude-sonnet-4.5"
)


# ─── GLM — Zhipu AI flagship, Swift/Pro/Maxx primary ────────────────
# Iter 212m-18 — GLM-5.2 (Zhipu AI's flagship via OpenRouter) is the
# new primary model for Swift/Pro/Maxx review modes:
#   Swift → GLM only (fastest path)
#   Pro   → GLM, fall back to Claude on empty / error (resilience)
#   Maxx  → GLM first, then GLM-5.3 reviews+improves the GLM output
#           (Iter 212m-2xx — see _GLM_REVIEW_MODEL below)
# Override per-deploy via env so we can pin a specific revision.
_GLM_MODEL = os.getenv("GLM_MODEL", "z-ai/glm-5.2")


# ─── GLM Review — Zhipu AI newer flagship, Maxx REVIEW step ─────────
# 2026-02 cost-optimization — Claude Sonnet's review pass was the
# single biggest per-Maxx-call cost driver ($3/$15 per 1M tokens).
# GLM-5.3 ($1.40/$4.40 per 1M — confirmed live on OpenRouter as
# `z-ai/glm-5.3`) matches/beats Claude Sonnet on agentic coding
# benchmarks (SWE-bench) at ~1/3 the cost, so it replaces Claude as
# the Maxx reviewer. Deliberately a DIFFERENT model generation than
# the drafting `_GLM_MODEL` (still 5.2) so the review pass is a real
# second look, not the same weights grading their own homework.
_GLM_REVIEW_MODEL = os.getenv("GLM_REVIEW_MODEL", "z-ai/glm-5.3")


# ─── GLM privacy — restrict to non-data-collecting providers ────────
# 2026-02 — GLM (z-ai/*) is served on OpenRouter by many independent
# upstream providers, not all of which contractually refuse to
# store/train on request data. ORA reads customers' private repo
# code on every GLM call (draft AND review), so both `_call_glm` and
# `_call_glm_review` pin `data_collection: "deny"` — OpenRouter then
# only routes to providers that don't retain/train on the payload.
_GLM_PROVIDER_PREFS = {"data_collection": "deny"}


# ─── LongCat — Meituan, Council A primary (probe-gated) ─────────────
# Iter 212m-159 — Council A now defaults to LongCat-2.0 when live.
# Env override lets us swap for eval without a code change.
_LONGCAT_MODEL = os.getenv("LONGCAT_MODEL", "anthropic/claude-sonnet-4.5")


# ── Claude path (code tasks) ─────────────────────────────────────────────────

async def _call_claude(system: str, user: str,
                       max_tokens: int = 3500,
                       temperature: float = 0.0,
                       feature: Optional[str] = None) -> str:
    """Call Claude Sonnet 4.5 via OpenRouter for code tasks.

    Iter 166 — Migrated from Emergent SDK to OpenRouter. Single key
    (OPENROUTER_API_KEY) now serves DeepSeek + Claude + all agents.
    Falls back to DeepSeek if Claude call returns empty (network /
    upstream failure) so code tasks never hard-fail.

    2026-09-12 — `feature` tags the OpenRouter X-Title (see
    call_openrouter_model's docstring) and is threaded into the
    DeepSeek fallback below so a caller's dashboard tag survives a
    provider failover.
    """
    # Session D · D-2c — lazy imports for helpers that stay in
    # `services/llm/__init__.py` (`_openrouter_key`, `_call_deepseek`).
    # Module-level imports would create a circular chain because
    # `__init__.py` imports THIS module at load time.
    from services.llm import _openrouter_key, _call_deepseek
    from .openrouter_client import call_openrouter_model

    if not _openrouter_key():
        logger.info("OPENROUTER_API_KEY not set — falling back to DeepSeek for code task")
        return await _call_deepseek(
            messages=[{"role": "user", "content": user}],
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            feature=feature,
        )

    content = await call_openrouter_model(
        model=_CLAUDE_MODEL,
        system=system,
        user=user,
        max_tokens=max_tokens,
        temperature=temperature,
        feature=feature,
    )
    if content:
        return content

    # Empty content → fall back to DeepSeek so we never silently 500 a code task.
    logger.warning("Claude (OpenRouter) returned empty — falling back to DeepSeek")
    return await _call_deepseek(
        messages=[{"role": "user", "content": user}],
        system=system,
        max_tokens=max_tokens,
        temperature=temperature,
        feature=feature,
    )


# ── GLM path (Swift/Pro/Maxx primary — z-ai/glm-5.2) ───────────────────────

async def _call_glm(system: str, user: str,
                    max_tokens: int = 3500,
                    temperature: float = 0.0,
                    feature: Optional[str] = None) -> str:
    """Iter 212m-18 — Call GLM-5.2 (`z-ai/glm-5.2`) via OpenRouter.

    Mirrors `_call_claude`'s shape so the orchestrator and review-mode
    router can swap models without code branching downstream. Returns
    the assistant content string (may be empty on upstream failure —
    callers in pro/maxx mode use that as the trigger to fall back to
    Claude).
    """
    from services.llm import _openrouter_key, _call_deepseek
    from .openrouter_client import call_openrouter_model

    if not _openrouter_key():
        logger.info(
            "OPENROUTER_API_KEY not set — GLM call falling back to DeepSeek"
        )
        return await _call_deepseek(
            messages=[{"role": "user", "content": user}],
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            feature=feature,
        )
    content = await call_openrouter_model(
        model=_GLM_MODEL,
        system=system,
        user=user,
        max_tokens=max_tokens,
        temperature=temperature,
        feature=feature,
        provider_prefs=_GLM_PROVIDER_PREFS,
    )
    return content or ""


# ── GLM Review path (Maxx review step — z-ai/glm-5.3) ──────────────────────

async def _call_glm_review(system: str, user: str,
                           max_tokens: int = 3500,
                           temperature: float = 0.0,
                           feature: Optional[str] = None) -> str:
    """Call GLM-5.3 (`z-ai/glm-5.3`) via OpenRouter — Maxx mode's review
    step (replaces Claude Sonnet, 2026-02 cost-optimization — see
    `_GLM_REVIEW_MODEL` comment above).

    Mirrors `_call_glm`'s shape exactly, plus two review-specific
    OpenRouter params:
      • `reasoning={"effort": "high"}` — "Maxx" is NOT a separate
        model, it's this same GLM-5.3 call at high reasoning effort.
        Explicitly pinning "high" (rather than trusting whatever the
        provider defaults to) keeps review depth consistent — the
        whole point of swapping in a cheaper model is not losing
        review quality.
      • `provider_prefs=_GLM_PROVIDER_PREFS` — same data-collection-
        deny restriction as `_call_glm` (see that constant's comment).

    Returns "" on upstream failure/empty content — the Maxx review
    branch in `_meta.py` treats that as "review unavailable" and
    ships the primary draft unreviewed rather than falling through to
    the costly Claude path.
    """
    from services.llm import _openrouter_key, _call_deepseek
    from .openrouter_client import call_openrouter_model

    if not _openrouter_key():
        logger.info(
            "OPENROUTER_API_KEY not set — GLM review call falling back to DeepSeek"
        )
        return await _call_deepseek(
            messages=[{"role": "user", "content": user}],
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            feature=feature,
        )
    content = await call_openrouter_model(
        model=_GLM_REVIEW_MODEL,
        system=system,
        user=user,
        max_tokens=max_tokens,
        temperature=temperature,
        feature=feature,
        reasoning={"effort": "high"},
        provider_prefs=_GLM_PROVIDER_PREFS,
    )
    return content or ""


# ── Helper: strip tool-call XML + return remaining prose length ─────
# 2026-02-18 — Mirror of frontend `sanitizeForDisplay` used to detect
# LongCat responses that are ENTIRELY tool-call XML (no prose). Not a
# full sanitizer — just enough to answer "would the frontend collapse
# this to empty?". Same regex shape as `RenderedMessage.jsx` line 71.
_INTERNAL_TAG_RE_LONGCAT = (
    r"(?:tool_call|tool_calls|tool_use|tool_result|tool_results|"
    r"tool_response|function_call|function_result|function_response|"
    r"thinking|chain_of_thought|scratchpad|internal|system|"
    r"system_prompt|orchestrator|"
    r"[a-z0-9]+_tool_call|[a-z0-9]+_tool_calls|[a-z0-9]+_tool_use|"
    r"[a-z0-9]+_tool_result|[a-z0-9]+_tool_results|"
    r"[a-z0-9]+_tool_response|[a-z0-9]+_function_call|"
    r"[a-z0-9]+_function_result|[a-z0-9]+_function_response|"
    r"[a-z0-9]+_thinking|[a-z0-9]+_chain_of_thought)"
)
_TAG_PAIR_RE = _re.compile(
    r"<\s*(" + _INTERNAL_TAG_RE_LONGCAT + r")\b[^>]*>[\s\S]*?<\s*/\s*\1\s*>",
    _re.IGNORECASE,
)
_TAG_ORPHAN_RE = _re.compile(
    r"<\s*(" + _INTERNAL_TAG_RE_LONGCAT + r")\b[^>]*>[\s\S]*$",
    _re.IGNORECASE,
)


def _strip_tool_call_xml_len(raw: str) -> int:
    """Return the length of `raw` after stripping tool-call XML tags.
    Used to detect LongCat replies that collapse to empty on the client."""
    if not raw:
        return 0
    out = _TAG_PAIR_RE.sub("", raw)
    out = _TAG_ORPHAN_RE.sub("", out)
    return len(out.strip())

# 2026-11-19 — bracket-marker variant of the same leak. LongCat (and
# occasionally the GLM fallback path) can emit the plain-text marker
# "[ILLEGAL FUNCTION CALL]" when it attempts a function call the
# deployment cannot execute. It is NOT an XML tag, so
# `_strip_tool_call_xml_len` cannot see it and the raw marker used to
# reach the bubble as a "successful" reply ("Response delivered").
# Treat any detected marker exactly like a leaked tag.
_ILLEGAL_FUNCTION_CALL_RE = _re.compile(r"\[\s*ILLEGAL\s+FUNCTION\s+CALL\s*\]", _re.IGNORECASE)


def _has_illegal_function_call_marker(text: str) -> bool:
    """True iff `text` contains the provider's plain-text
    '[ILLEGAL FUNCTION CALL]' marker — a function call the model
    attempted but the pipeline never ran."""
    if not text:
        return False
    return bool(_ILLEGAL_FUNCTION_CALL_RE.search(text))


# ── LongCat-2.0 path (Iter 212m-159 — Council A primary) ─────

async def _record_longcat_tool_call_fallback(*, mixed_with_prose: bool, feature: Optional[str]) -> None:
    """2026-10 — C2 instrumentation. Persists one row per LongCat
    tool-call-tag leak so the real frequency can be queried (founder
    asked "how often does this happen", not a log line they'd have to
    grep). Root cause (confirmed against services/tools_bridge.py):
    LongCat emits its OWN native tag name `<longcat_tool_call>` with a
    `tool_name {json_args}` body — a shape `extract_tool_calls()` has
    never recognized (it only parses `<tool_call>/<function_call>/
    <tool>/<function>` tags containing a `{"name"/"tool": ...}`
    envelope, or bare/fenced JSON, or DeepSeek's Python-call mimic).
    So this isn't "sometimes fails to execute" — it's a tag name +
    body shape the extractor was never built to parse, for every
    single occurrence. Never raises — a failed metric write must not
    break the chat turn."""
    try:
        from cto_services.db import get_db
        db = get_db()
        await db.llm_fallback_events.insert_one({
            "created_at":      datetime.now(timezone.utc).isoformat(),
            "event":           "longcat_tool_call_tag_leaked",
            "mixed_with_prose": mixed_with_prose,
            "feature":         feature,
            "fallback_model":  _GLM_MODEL,
        })
    except Exception as e:                                       # noqa: BLE001
        logger.warning("_record_longcat_tool_call_fallback: write failed: %r", e)


async def _call_longcat(system: str, user: str,
                        max_tokens: int = 3500,
                        temperature: float = 0.0,
                        feature: Optional[str] = None) -> str:
    """Call LongCat-2.0 (`meituan/longcat-2.0`) via OpenRouter.

    Only invoked when `LONGCAT_ENABLED=true` and the caller routes via
    Council A (`mode="code"` + Swift/Pro/Maxx).  Mirrors `_call_glm`'s
    shape so the routing block can swap models with a single conditional.

    Iter 212m-160 — fast-path: if the boot-time probe already marked
    LongCat unavailable (`LONGCAT_LIVE=False`), skip the wasted
    OpenRouter round-trip and go straight to GLM-5.2. Saves ~200 ms
    + an OR rate-limit slot per Council A call until LongCat is live.

    Session 5 · Phase 2 — `LONGCAT_LIVE` now lives in
    `services/_llm_probes.py`. Read directly from there so we always
    see the latest value even if a background probe just flipped it,
    and write via `set_longcat_live()` so the mutation is
    single-sourced.
    """
    from services.llm import _openrouter_key, _call_deepseek
    from .openrouter_client import call_openrouter_model
    from . import _probes as _p

    if not _p.LONGCAT_LIVE:
        # Boot probe already detected LongCat is dead — straight to GLM.
        return await _call_glm(
            system=system, user=user,
            max_tokens=max_tokens, temperature=temperature,
            feature=feature,
        )
    if not _openrouter_key():
        logger.info(
            "OPENROUTER_API_KEY not set — LongCat call falling back to DeepSeek"
        )
        return await _call_deepseek(
            messages=[{"role": "user", "content": user}],
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            feature=feature,
        )
    content = await call_openrouter_model(
        model=_LONGCAT_MODEL,
        system=system,
        user=user,
        max_tokens=max_tokens,
        temperature=temperature,
        feature=feature,
    )
    # 2026-02-18 — Detect the "content is ONLY tool-call XML with no
    # prose" case. LongCat-2.0 occasionally responds with a bare
    # `<longcat_tool_call>{…}</longcat_tool_call>` block and zero
    # user-facing text. Our chat pipeline doesn't consume LongCat's
    # inline XML tool-call protocol (we only route real OpenAI-format
    # `tool_calls` responses), so those replies leak into the bubble
    # and the frontend sanitizer collapses them to empty → the ugly
    # "no visible reply" placeholder the founder saw on prod.
    #
    # 2026-10 — C2 fix. The ABOVE comment is only half the bug. When
    # LongCat emits a MIXED reply — real prose PLUS a tool-call tag
    # (e.g. "Let me check that file.\n<longcat_tool_call>read_repo_file
    # {...}</longcat_tool_call>") — `_stripped_len` is > 0 (the prose
    # survives), so this branch never fired and `return content` below
    # sent the RAW, UNSTRIPPED tag straight into the user-facing reply:
    # the collapsed header showed the truncated tag text
    # ("<longcat_tool_c...") and the pipeline never executed it either
    # way (same "we only route real OpenAI-format tool_calls" limit
    # applies to mixed replies too) — yet the turn still closed as a
    # normal, successful reply. A promised-and-never-run action must
    # never read as delivered, so ANY detected tag now falls back to
    # GLM-5.2 for a complete, properly-tool-executing answer — not
    # just the no-prose-left case.
    _raw_len = len((content or "").strip())
    _stripped_len = _strip_tool_call_xml_len(content or "")
    _marker_present = _has_illegal_function_call_marker(content or "")
    # Prose left after removing BOTH the XML tags and the bracket
    # marker — drives the "mixed with prose" log flag and the
    # LONGCAT_LIVE flip, so a marker-only reply counts as "no prose".
    _prose_len = _strip_tool_call_xml_len(_ILLEGAL_FUNCTION_CALL_RE.sub("", content or ""))
    if _raw_len and (_stripped_len < _raw_len or _marker_present):
        if _p.LONGCAT_LIVE and _prose_len == 0:
            # Only flip the live flag off for the pure-tool-call-only
            # shape — that one means LongCat gave up on prose entirely
            # for this turn. A mixed reply still had real prose; one
            # leaked tag alongside it isn't proof the model is down.
            _p.set_longcat_live(False)
        logger.warning(
            "_call_longcat: %s returned a tool-call tag or marker the pipeline "
            "can't execute (len_raw=%d, len_after_strip=%d, "
            "mixed_with_prose=%s) — falling back to GLM-5.2 so the "
            "turn resolves with a real answer instead of a leaked tag or marker.",
            _LONGCAT_MODEL, len(content or ""), _prose_len,
            _prose_len > 0,
        )
        await _record_longcat_tool_call_fallback(
            mixed_with_prose=_prose_len > 0, feature=feature,
        )
        try:
            return await _call_glm(
                system=system, user=user,
                max_tokens=max_tokens, temperature=temperature,
                feature=feature,
            )
        except Exception as e:
            logger.error("_call_longcat: GLM-5.2 fallback also failed: %r", e)
            return ""
    if not (content or "").strip():
        # LongCat suddenly unreachable mid-flight (probe said it was
        # live, but this call returned empty). Update the live flag
        # so subsequent calls take the fast-path, then fall back to GLM.
        # Session D · D-2c — pre-existing latent-bug fix: original
        # code referenced `_probes.LONGCAT_LIVE` (unbound name in the
        # old `__init__.py` scope; would have raised `NameError` if
        # this path were exercised). Now uses the local `_p` alias
        # consistently.
        if _p.LONGCAT_LIVE:
            _p.set_longcat_live(False)
            logger.warning(
                "_call_longcat: %s returned empty mid-session — "
                "flipping LONGCAT_LIVE=False, Council A on GLM-5.2 "
                "until next restart.",
                _LONGCAT_MODEL,
            )
        try:
            return await _call_glm(
                system=system, user=user,
                max_tokens=max_tokens, temperature=temperature,
                feature=feature,
            )
        except Exception as e:
            logger.error("_call_longcat: GLM-5.2 fallback also failed: %r", e)
            return ""
    return content


# ═══════════════════════════════════════════════════════════════════
# Session D · D-2d — DeepSeek (primary OpenRouter route + direct fallback)
# ═══════════════════════════════════════════════════════════════════
# Founder direction (Feb 2026): DeepSeek's PRIMARY path is also OpenRouter,
# so `_call_deepseek` belongs in this file alongside Claude/GLM/LongCat.
# `_call_deepseek_direct` is a fallback-only bypass — co-located because
# `_call_deepseek`'s ladder invokes it as an inner hop.

import asyncio
import json
import httpx

# P1/L3 — shared pooled HTTP clients (see services/llm/_http.py).
# Imported here, next to this file's other mid-file imports, so the
# lazy-import convention inside _call_deepseek is untouched.
from ._http import get_shared_client

# ─── DeepSeek direct API config ──────────────────────────────────────
# Iter 212m-51 — DeepSeek direct API as second-hop fallback.
# Independent vendor (api.deepseek.com, separate billing account from
# OpenRouter) — covers the case where the user's OpenRouter credits
# are exhausted but they still want PAID quality before dropping to
# the free tier.
_DEEPSEEK_DIRECT_URL   = "https://api.deepseek.com/chat/completions"
_DEEPSEEK_DIRECT_MODEL = os.getenv("DEEPSEEK_DIRECT_MODEL", "deepseek-v4-flash")


def native_tool_calls_to_fences(tool_calls: list) -> str:
    """Serialise native tool_calls into the markdown fences that
    tools_bridge.extract_tool_calls reads. Arguments that are almost-JSON
    are repaired losslessly; a call whose arguments cannot be read is
    DROPPED (it used to become `{}` and run the tool on empty arguments).
    Returns "" when nothing readable is left, so the caller's existing
    empty-reply handling asks the model again."""
    from services.llm_json_repair import parse_tool_arguments
    parts = []
    for tc in tool_calls or []:
        fn = (tc or {}).get("function", {}) if isinstance(tc, dict) else {}
        name = fn.get("name", "")
        args, err, _repaired = parse_tool_arguments(fn.get("arguments") or "")
        if err or not name:
            logger.warning("native tool call %r dropped: %s", name, err or "no name")
            continue
        parts.append("```tool_call\n" + json.dumps({"tool": name, "args": args}) + "\n```")
    return "\n".join(parts)


def _deepseek_direct_key() -> str:
    return os.environ.get("DEEPSEEK_API_KEY", "")


async def _call_deepseek_direct(
    messages: list,
    system: str = "",
    max_tokens: int = 1500,
    temperature: float = 0.7,
    feature: Optional[str] = None,
) -> str:
    """Call DeepSeek's own API directly (NOT via OpenRouter).

    Used as the second hop in the fallback chain. Raises on any error
    so the caller (`_call_deepseek` / `call_openrouter_model`) can
    decide whether to walk forward to the next hop. Returns "" only
    if the API responds 200 with empty content (treat as soft fail
    so we walk forward).
    """
    key = _deepseek_direct_key()
    if not key:
        raise RuntimeError("DEEPSEEK_API_KEY not set — direct fallback unavailable")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    msgs = ([{"role": "system", "content": system}] + messages) if system else messages
    payload = {
        "model": _DEEPSEEK_DIRECT_MODEL,
        "messages": msgs,
        "max_tokens": max_tokens,
        "temperature": temperature,
        # 2026-09-08 — see call_openrouter_model's matching comment.
        "frequency_penalty": float(os.getenv("LLM_FREQUENCY_PENALTY", "0.4")),
    }
    # Playbook-prescribed timeout (30s standard; 120s only for reasoning).
    timeout_s = float(os.getenv("DEEPSEEK_DIRECT_TIMEOUT_S", "30.0"))
    _t0 = time.monotonic()
    # P1/L3 — shared pooled client (was: fresh AsyncClient per call).
    # Never closed here.
    _client = get_shared_client(timeout_s)
    r = await _client.post(_DEEPSEEK_DIRECT_URL, headers=headers, json=payload)
    r.raise_for_status()
    data = r.json()
    _latency_ms = (time.monotonic() - _t0) * 1000
    msg = data["choices"][0]["message"]
    # 2026-08-25 — same defensive guard as `_call_deepseek` below: a
    # non-dict `message` must raise a clean, expected error type (the
    # caller's `except Exception` already handles this broadly), not
    # an uncaught AttributeError.
    if not isinstance(msg, dict):
        raise TypeError(f"DeepSeek-direct malformed response: message is {type(msg).__name__}, not dict")
    from ._state import _set_finish_reason
    try:
        _set_finish_reason(data["choices"][0].get("finish_reason"))  # Iter 427
    except Exception:                                              # noqa: BLE001
        _set_finish_reason(None)
    # 2026-09-27 MASTER TASK Part A — this path bypasses OpenRouter
    # entirely (own vendor API), so it's the ONE non-OpenRouter leaf
    # transport that must self-log — no outer caller sees `data` to
    # log it for us. Real tokens (not estimated) from DeepSeek's own
    # `usage` object.
    try:
        from services.loop_token_ledger import log_real_usage
        await log_real_usage(
            _DEEPSEEK_DIRECT_MODEL,
            (data or {}).get("usage") or {},
            provider="deepseek_direct", feature=feature,
            latency_ms=_latency_ms, status="ok",
        )
    except Exception as _e:                                    # noqa: BLE001
        logger.debug("[silent-catch] _call_deepseek_direct — log_real_usage failed: %r", _e)
    return (msg.get("content") or "").strip()



async def _call_deepseek(messages: list, system: str = "",
                         max_tokens: int = 1500,
                         temperature: float = 0.7,
                         feature: Optional[str] = None) -> str:
    # Session D · D-2d — lazy imports for sibling-module symbols.
    # Module-level imports here would create a circular chain because
    # the parent `services/llm/__init__.py` imports THIS module at
    # load time (see the D-2d re-export block there).
    from services.llm import _openrouter_key
    from ._state import (
        _set_last_provider, _set_last_llm_failure, clear_last_llm_failure,
        get_last_provider, get_prompt_cache_context, prompt_caching_enabled,
    )
    from ._probes import _deepseek_model
    from ._routing import _DEEPSEEK_HOSTS
    from .openrouter_client import (
        OPENROUTER_URL, _MAX_RETRIES, _OPENROUTER_REFERER,
        _free_fallback_models, _retryable, _retry_delay, _is_fallback_worthy,
        _parse_openrouter_account_block,
    )
    from .groq_client import _call_groq, _groq_key, _GROQ_MODEL
    from services.loop_token_ledger import current_ambient_user_id

    api_key = _openrouter_key()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY not set")

    headers = {
        "Authorization": f"Bearer {api_key}",
        # 2026-09-12 — see call_openrouter_model's matching comment;
        # decoupled from APP_URL (that env var tracks the OAuth-
        # callback domain, an unrelated concern).
        "HTTP-Referer": _OPENROUTER_REFERER,
        "X-Title": f"AUREM - {feature}" if feature else "AUREM",
        # 2026-11-27 — the `X-No-Cache: "true"` header that used to sit
        # here told OpenRouter/DeepSeek to skip its server-side cache
        # on every call, which is the opposite of what the prompt-cache
        # fix wants. Deleted, not moved: DeepSeek caches automatically
        # server-side, so removing the header is the whole fix here.
    }
    msgs = ([{"role": "system", "content": system}] + messages) if system else messages

    def _build_payload(model: str, with_provider_block: bool) -> dict:
        # 2026-09-08 — see matching comment in openrouter_client.py's
        # call_openrouter_model (QA regression Result 3 — exact-phrase
        # degeneration loop, live-reproduced, root cause: no
        # frequency_penalty configured anywhere in the LLM call stack).
        p: dict = {
            "model": model,
            "messages": msgs,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "frequency_penalty": float(os.getenv("LLM_FREQUENCY_PENALTY", "0.4")),
            # 2026-09-11 — see matching comment in openrouter_client.py's
            # call_openrouter_model (repetition_penalty is the effective
            # lever for exact-token-sequence loops; frequency_penalty
            # alone wasn't enough per the founder's fresh prod repro).
            "repetition_penalty": float(os.getenv("LLM_REPETITION_PENALTY", "1.1")),
        }
        # 2026-09-22 — Section 16 cost-efficiency fix. DeepSeek caches
        # its context automatically server-side (no cache_control
        # marker exists for it) — the ONLY lever available here is a
        # sticky-routing hint so repeat calls land on the same backend
        # replica that already holds the warm cache. Flag-gated + only
        # present when a caller opted in via prompt_cache_context();
        # every other call keeps today's exact payload shape.
        if prompt_caching_enabled():
            _sid = get_prompt_cache_context().get("session_id")
            if _sid:
                p["session_id"] = _sid
        if with_provider_block:
            # The host-routing block is OpenRouter-paid-tier specific; the
            # `:free` models live on different infra and 400-out on unknown
            # provider hosts. Only attach it for the primary call.
            p["provider"] = {
                "data_collection": "deny",
                "order": _DEEPSEEK_HOSTS,
                "allow_fallbacks": False,
            }
        # 2026-09-27 — see matching comment in call_openrouter_model.
        # Real per-user cost attribution; only set when a caller tagged
        # the ambient context (llm_user_context) — internal/no-user
        # callers simply omit it.
        _amb_u = current_ambient_user_id()
        if _amb_u:
            p["user"] = _amb_u
        return p

    _LLM_TIMEOUT_S = float(os.getenv("LLM_HTTP_TIMEOUT_S", "25.0"))

    # Iter 212m-47 — Try primary DeepSeek model first; if that fails on
    # 402/429/5xx/network, walk the free-model chain. Returns content
    # from whichever model succeeded.
    candidates: list[tuple[str, bool]] = [(_deepseek_model(), True)]
    for fm in _free_fallback_models():
        candidates.append((fm, False))

    # Iter 360 · Guard 17 — central breaker for the OpenRouter chain.
    # When OPEN we skip the whole candidates walk (no hammering) and
    # drop straight into the vendor-independent fallbacks below.
    from services.retry_guard import get_breaker as _rg_breaker
    _or_br = _rg_breaker("openrouter")
    _or_attempted = _or_br.allow()
    if not _or_attempted:
        logger.warning(
            "[G17] openrouter breaker OPEN (retry in ~%.0fs) — skipping "
            "OpenRouter chain, going straight to fallbacks",
            _or_br.retry_after_s(),
        )
        candidates = []

    last_exc: Exception | None = None
    _account_block: dict | None = None
    _ds_tried = False
    data: dict | None = None
    served_by: str | None = None
    for ci, (cand_model, with_provider) in enumerate(candidates):
        payload = _build_payload(cand_model, with_provider)
        _t0 = time.monotonic()
        try:
            # P1/L3 — shared pooled client (was: fresh AsyncClient per
            # candidate attempt). The retry loop reuses the same
            # client; it is NEVER closed here.
            _client = get_shared_client(_LLM_TIMEOUT_S)
            # Per-model: 1 retry on transient errors (unchanged
            # legacy behaviour for the primary).
            for attempt in range(1, _MAX_RETRIES + 2):
                try:
                    r = await _client.post(OPENROUTER_URL, headers=headers, json=payload)
                    r.raise_for_status()
                    data = r.json()
                    served_by = cand_model
                    _latency_ms = (time.monotonic() - _t0) * 1000
                    # Iter 309 · Pre-Phase-1 — loop-token accounting.
                    # If this call is happening inside a loop (see
                    # loop_engine._with_budget's contextvars scope),
                    # tag the token usage against loop_id + phase.
                    # No-op for regular chat/scaffold callers.
                    try:
                        from services.loop_token_ledger import log_llm_usage
                        await log_llm_usage(
                            cand_model,
                            (data or {}).get("usage") or {},
                            temperature=temperature,
                        )
                    except Exception as _e:
                        # Ledger failure is non-fatal for chat/scaffold
                        # (fail-open), but should surface at debug so
                        # ops can diagnose a broken loop-token track.
                        logger.debug(
                            "[silent-catch] llm.py:738 in _call_deepseek "
                            "— loop_token_ledger.log_llm_usage failed: %r",
                            _e,
                        )
                    # 2026-09-27 P0 — REAL per-user cost ledger.
                    # Unconditional (unlike log_llm_usage above,
                    # which is loop-only) — this is the actual fix
                    # for "casual"/"advisor" quick-reply chat turns
                    # (this exact code path) burning real tokens
                    # that never showed up on the token meter.
                    try:
                        from services.loop_token_ledger import log_real_usage
                        await log_real_usage(
                            cand_model,
                            (data or {}).get("usage") or {},
                            generation_id=(data or {}).get("id"),
                            feature=feature,
                            latency_ms=_latency_ms,
                            status="ok",
                        )
                    except Exception as _e:
                        logger.debug(
                            "[silent-catch] _call_deepseek — "
                            "loop_token_ledger.log_real_usage failed: %r", _e,
                        )
                    break
                except Exception as e:
                    retryable, status = _retryable(e)
                    if not retryable or attempt > _MAX_RETRIES:
                        raise
                    delay = _retry_delay(attempt)
                    logger.warning(
                        "OpenRouter transient failure on %s (status=%s, attempt %d/%d) — "
                        "retrying in %.2fs: %r",
                        cand_model, status, attempt, _MAX_RETRIES + 1, delay, e,
                    )
                    await asyncio.sleep(delay)
            # Success — stop walking the fallback chain.
            if ci > 0:
                logger.warning(
                    "DeepSeek primary %r failed, served by free fallback %r",
                    _deepseek_model(), cand_model,
                )
            break
        except Exception as e:
            last_exc = e
            if not _is_fallback_worthy(e):
                logger.error(
                    "OpenRouter call (%s) failed non-retryably: %r", cand_model, e,
                )
                try:
                    from services.loop_token_ledger import log_real_usage
                    await log_real_usage(
                        cand_model, {}, feature=feature,
                        latency_ms=(time.monotonic() - _t0) * 1000,
                        status="failed", error_reason=f"{type(e).__name__}: {str(e)[:200]}",
                    )
                except Exception as _e:
                    logger.debug("[silent-catch] _call_deepseek non-retryable-row log skipped: %r", _e)
                raise
            logger.warning(
                "OpenRouter %s failed (fallback-worthy, %d/%d): %r — walking chain",
                cand_model, ci + 1, len(candidates), e,
            )
            # 2026-12-31 — account-level block (budget/auth/credits):
            # remaining OR candidates hit the same wall. Record the
            # clear reason, try DeepSeek-direct once, then break
            # straight to Groq instead of hammering OpenRouter.
            _block = _parse_openrouter_account_block(e)
            if _block is not None:
                _account_block = _block
                _set_last_llm_failure(
                    _block["message"], kind=_block["kind"],
                    reset_at=_block.get("reset_at") or "",
                    status=_block.get("status"))
                logger.warning(
                    "OpenRouter %s block (HTTP %s, limit_source=%s, "
                    "reset_at=%s) — skipping remaining OR candidates",
                    _block["kind"], _block.get("status"),
                    _block.get("limit_source") or "-",
                    _block.get("reset_at") or "-")
            # Iter 212m-51 — after the PRIMARY OpenRouter model fails
            # (and before we walk the OpenRouter free chain), try the
            # DeepSeek direct API. Independent vendor / billing →
            # bypasses OpenRouter credit exhaustion entirely while
            # still delivering paid-tier quality. Only attempted once
            # per call; if it ALSO fails we silently continue down
            # the free chain.
            if (ci == 0 or _account_block is not None) and not _ds_tried and _deepseek_direct_key():
                _ds_tried = True
                try:
                    logger.warning(
                        "OpenRouter primary failed, trying DeepSeek direct (model=%s)…",
                        _DEEPSEEK_DIRECT_MODEL,
                    )
                    ds_content = await _call_deepseek_direct(
                        messages=messages,
                        system=system,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        feature=feature,
                    )
                    if ds_content:
                        logger.warning(
                            "DeepSeek call served by DeepSeek-direct model=%s",
                            _DEEPSEEK_DIRECT_MODEL,
                        )
                        _set_last_provider("deepseek_direct", _DEEPSEEK_DIRECT_MODEL)
                        clear_last_llm_failure()
                        return ds_content
                    logger.warning(
                        "DeepSeek direct returned empty content — walking chain"
                    )
                except Exception as dse:
                    _ds_status = (dse.response.status_code
                                  if isinstance(dse, httpx.HTTPStatusError)
                                  else None)
                    if _ds_status in (400, 422) and _account_block is None:
                        # GENUINE prompt-level error from DeepSeek
                        # (request shape / parameters bad). Burning
                        # the free chain on the same broken prompt
                        # is pointless — abort. (On an OR account
                        # block Groq still gets its chance below.)
                        logger.warning(
                            "DeepSeek direct rejected request (%d) — aborting chain",
                            _ds_status,
                        )
                        raise
                    # 401 = bad key (config drift), 402 = balance,
                    # 429 = throttle, 5xx = vendor issue. None of
                    # these are the user's fault — keep walking so
                    # they still get a response.
                    logger.warning(
                        "DeepSeek direct failed (status=%s, %r) — walking chain",
                        _ds_status, dse,
                    )
            if _account_block is not None:
                break
            continue

    if data is None:
        # Iter 360 · Guard 17 — whole OpenRouter chain exhausted.
        if _or_attempted:
            _or_br.record_failure(repr(last_exc))
        # Breaker-open path never walked OR, so DeepSeek-direct has
        # not had its hop yet — give it one before Groq.
        if not _ds_tried and _deepseek_direct_key():
            _ds_tried = True
            try:
                ds_content = await _call_deepseek_direct(
                    messages=messages, system=system,
                    max_tokens=max_tokens, temperature=temperature,
                    feature=feature,
                )
                if ds_content:
                    _set_last_provider("deepseek_direct", _DEEPSEEK_DIRECT_MODEL)
                    clear_last_llm_failure()
                    return ds_content
            except Exception as dse:
                _ds_status = (dse.response.status_code
                              if isinstance(dse, httpx.HTTPStatusError) else None)
                logger.warning(
                    "DeepSeek direct failed (status=%s, %r) — trying Groq",
                    _ds_status, dse)
        # All OpenRouter candidates exhausted — try the Groq emergency
        # net as the absolute final link. This is the vendor-
        # independent safety hop (different infra, different account).
        if _groq_key():
            try:
                logger.warning(
                    "OpenRouter chain exhausted (%d candidates). "
                    "Trying Groq emergency fallback (model=%s)…",
                    len(candidates), _GROQ_MODEL,
                )
                content = await _call_groq(
                    messages=msgs,
                    system="",  # already prepended above
                    max_tokens=max_tokens,
                    temperature=temperature,
                    feature=feature,
                )
                if content:
                    _prov = get_last_provider()
                    _served = (_prov.get("model")
                               if _prov.get("provider") == "groq" and _prov.get("model")
                               else _GROQ_MODEL)
                    logger.warning(
                        "DeepSeek call served by Groq fallback model=%s",
                        _served,
                    )
                    _set_last_provider("groq", _served)
                    clear_last_llm_failure()
                    return content
            except Exception as ge:
                logger.error(
                    "Groq emergency fallback ALSO failed: %r — chain is "
                    "now fully exhausted",
                    ge,
                )
        logger.error(
            "OpenRouter exhausted all %d candidates. Last error: %r",
            len(candidates), last_exc,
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
                _deepseek_model(), {}, feature=feature, status="failed",
                error_reason=f"chain_exhausted: {type(last_exc).__name__ if last_exc else 'unknown'}: "
                             f"{str(last_exc)[:200] if last_exc else 'no candidates'}",
            )
        except Exception as _e:
            logger.debug("[silent-catch] _call_deepseek exhausted-row log skipped: %r", _e)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("OpenRouter call failed: no candidate models returned")
    # Stash the served-by model in a logger context line; the data dict
    # itself is returned through legacy code paths so we don't change
    # the call contract — provenance is in the logs.
    if _or_attempted:
        _or_br.record_success()
    if served_by:
        logger.info("DeepSeek call served by model=%s", served_by)
        _set_last_provider("openrouter", served_by)
    try:
        msg = data["choices"][0]["message"]
        # 2026-08-25 — root-cause fix (customer-reported "'str' object
        # has no attribute 'get'" surfaced raw in chat). Some OpenRouter
        # free/fallback backends return a non-standard shape where
        # `message` is a bare string instead of {role, content}. Turn
        # that into the SAME controlled TypeError the except clause
        # below already handles, instead of letting `.get()` raise an
        # uncaught AttributeError that leaks Python internals into the
        # task-failure text shown live in the chat bubble.
        if not isinstance(msg, dict):
            raise TypeError(f"message is {type(msg).__name__}, expected dict")
        from ._state import _set_finish_reason
        _set_finish_reason(data["choices"][0].get("finish_reason"))  # Iter 427
        # If DeepSeek returned native tool_calls, serialize them back to
        # markdown fence so extract_tool_calls() in tools_bridge.py can
        # parse them with its existing Shape-1/2/3 logic.
        tool_calls = msg.get("tool_calls") or []
        if tool_calls and not msg.get("content"):
            return native_tool_calls_to_fences(tool_calls)
        return msg.get("content") or ""
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"OpenRouter malformed response: {e}: {data!r}")
