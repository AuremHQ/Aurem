"""services/llm_perf.py - TTFT, context cap, throughput numbers (2026-12-31).

Pure helpers over the one LLM ledger (`real_llm_usage`) and over a prompt.
No I/O. Numbers only; nothing here echoes prompt text or user ids.

Defaults below are ANDAZA (not measured on real traffic yet):
  DEFAULT_MAX_PROMPT_TOKENS = 60_000   (same ceiling task_brief uses)
  DEFAULT_SLOW_TTFT_MS      = 8_000
Both are env-overridable: ORA_MAX_PROMPT_TOKENS, LLM_SLOW_TTFT_MS.
"""
from __future__ import annotations

import math
import os

DEFAULT_MAX_PROMPT_TOKENS = 60_000
DEFAULT_SLOW_TTFT_MS = 8_000
_CHARS_PER_TOKEN = 4          # same chars/4 estimate the cap check already uses
_MAX_ROWS = 50_000


def _env_positive_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) and v > 0 else default


def max_prompt_tokens() -> int:
    return int(_env_positive_float("ORA_MAX_PROMPT_TOKENS", DEFAULT_MAX_PROMPT_TOKENS))


def slow_ttft_ms() -> float:
    return _env_positive_float("LLM_SLOW_TTFT_MS", DEFAULT_SLOW_TTFT_MS)


# ------------------------------------------------------------ context cap
def estimate_tokens(obj) -> int:
    if obj is None:
        return 0
    return len(str(obj)) // _CHARS_PER_TOKEN


def check_prompt(obj, limit: int | None = None) -> dict | None:
    """None when the prompt fits; else {"estimated_tokens", "limit"}."""
    lim = int(limit) if isinstance(limit, (int, float)) and limit > 0 else max_prompt_tokens()
    est = estimate_tokens(obj)
    if est > lim:
        return {"estimated_tokens": est, "limit": lim}
    return None


def refusal_text(info: dict) -> str:
    return (f"Ye prompt bahut bada hai (lagbhag {info['estimated_tokens']:,} tokens, "
            f"hadd {info['limit']:,}). Isliye kuch chalaya nahi aur kharcha nahi hua. "
            "Chhota karke ya hisson mein bhejo.")


# ------------------------------------------------------------------ TTFT
def _good_ms(v) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v) and v >= 0)


def _pct(sorted_vals: list, p: float):
    if not sorted_vals:
        return None
    k = max(0, min(len(sorted_vals) - 1, math.ceil(p * len(sorted_vals)) - 1))
    return sorted_vals[k]


def _stat(vals: list, slow_ms: float) -> dict:
    s = sorted(vals)
    return {"n": len(s), "p50_ms": _pct(s, 0.50), "p95_ms": _pct(s, 0.95),
            "slow": sum(1 for v in s if v > slow_ms)}


def _num(v) -> float | None:
    """A finite real number (not bool) as float, else None."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return float(v)
    return None


def _slow_bar(slow_ms) -> float:
    v = _num(slow_ms)
    return v if v is not None and v > 0 else slow_ttft_ms()


def _model_of(r: dict) -> str:
    m = r.get("model")
    return m if isinstance(m, str) and m else "unknown"


def summarize_ttft(rows, slow_ms: float | None = None) -> dict:
    slow = _slow_bar(slow_ms)
    by_model: dict[str, list] = {}
    allv: list = []
    for r in (rows or [])[:_MAX_ROWS]:
        if not isinstance(r, dict) or not _good_ms(r.get("ttft_ms")):
            continue
        v = float(r["ttft_ms"])
        by_model.setdefault(_model_of(r), []).append(v)
        allv.append(v)
    return {"slow_ms": slow, "overall": _stat(allv, slow),
            "by_model": {m: _stat(v, slow) for m, v in by_model.items()}}


# ------------------------------------------------------------- throughput
def _interval(r) -> tuple[float, float, str, int] | None:
    """(start_s, end_s, user, tokens) of one usable ledger row, else None."""
    if not isinstance(r, dict) or not _good_ms(r.get("latency_ms")):
        return None
    ts = _num(r.get("ts"))
    if ts is None:
        return None
    uid = r.get("user_id")
    user = uid if isinstance(uid, str) and uid else "_anon"
    tok = _num(r.get("total_tokens"))
    n_tok = int(tok) if tok is not None and tok > 0 else 0
    return ts - float(r["latency_ms"]) / 1000.0, ts, user, n_tok


def _peaks(iv: list) -> tuple[int, int]:
    """Sweep-line: (peak concurrent calls, peak concurrent distinct users)."""
    events: list[tuple[float, int, str]] = []
    for s, e, u, _t in iv:
        events.append((s, 1, u))
        events.append((e, -1, u))
    events.sort(key=lambda x: (x[0], x[1]))     # ends before starts at equal time
    live: dict[str, int] = {}
    n = peak_calls = peak_users = 0
    for _t, d, u in events:
        n += d
        live[u] = live.get(u, 0) + d
        if live[u] == 0:
            del live[u]
        peak_calls = max(peak_calls, n)
        peak_users = max(peak_users, len(live))
    return peak_calls, peak_users


def throughput(rows) -> dict:
    """Peak concurrent calls / users and tokens per second from ledger rows.
    A row is the interval [ts - latency, ts]; unusable rows are skipped."""
    iv = [x for x in (_interval(r) for r in (rows or [])[:_MAX_ROWS]) if x]
    if not iv:
        return {"calls": 0, "peak_concurrent_calls": 0, "peak_concurrent_users": 0,
                "tokens_total": 0, "tokens_per_sec_avg": None, "window_s": 0.0}
    tokens = sum(x[3] for x in iv)
    peak_calls, peak_users = _peaks(iv)
    span = max(x[1] for x in iv) - min(x[0] for x in iv)
    return {"calls": len(iv), "peak_concurrent_calls": peak_calls,
            "peak_concurrent_users": peak_users, "tokens_total": tokens,
            "tokens_per_sec_avg": round(tokens / span, 2) if span > 0 else None,
            "window_s": round(span, 1)}
