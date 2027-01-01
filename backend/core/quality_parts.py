"""core/quality_parts.py — Reliability / Adoption / Trust as three separate
parts (Gap 4, F5 + A10, 2026-12-31).

The old quality screen showed one blended average. One number cannot say
whether the problem is that turns fail (reliability), that nobody is using
it (adoption) or that answers cannot be trusted (trust). Each part here has
its own counts; nothing in this module computes an average across turns or
across parts.

Rows are ``quality_scores`` documents written by ``QualityMonitor``; only
``flags``, ``session_id`` and ``tenant_id`` are read. A part with no turns
reports ``None`` ("NOT MEASURED"), never a perfect 100.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

PARTS = ("reliability", "trust")

RELIABILITY_FLAGS = frozenset({
    "empty_response", "high_repetition", "empty_code_block",
    "agentic_too_short", "unexpected_refusal",
})
TRUST_FLAGS = frozenset({"off_topic_no_overlap", "low_topical_overlap"})
TRUST_PREFIXES = ("hallucination_signal:",)

_BY_FLAG_CAP = 20


def flag_part(flag: Any) -> str | None:
    """Which part a flag belongs to; None for style/unknown flags."""
    if not isinstance(flag, str):
        return None
    if flag in RELIABILITY_FLAGS:
        return "reliability"
    if flag in TRUST_FLAGS or flag.startswith(TRUST_PREFIXES):
        return "trust"
    return None


def _flags(row: Any) -> list[str]:
    raw = row.get("flags") if isinstance(row, dict) else None
    if not isinstance(raw, list):
        return []
    return [f for f in raw if isinstance(f, str)]


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _pct(ok: int, total: int) -> float | None:
    return round(100.0 * ok / total, 1) if total else None


def _count_capped(counts: dict[str, int], key: str) -> None:
    if key in counts or len(counts) < _BY_FLAG_CAP:
        counts[key] = counts.get(key, 0) + 1


def summarize(rows: Iterable[Any]) -> dict:
    """Three parts from a window of quality_scores rows."""
    turns = failed = flagged = 0
    sessions: set[str] = set()
    tenants: set[str] = set()
    by_flag: dict[str, int] = {}
    unclassified: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        turns += 1
        if _is_id(row.get("session_id")):
            sessions.add(row["session_id"])
        if _is_id(row.get("tenant_id")):
            tenants.add(row["tenant_id"])
        parts_hit = set()
        for flag in _flags(row):
            part = flag_part(flag)
            if part == "trust":
                _count_capped(by_flag, flag)
            elif part is None:
                _count_capped(unclassified, flag)
            if part:
                parts_hit.add(part)
        failed += "reliability" in parts_hit
        flagged += "trust" in parts_hit
    return {
        "reliability": {"turns": turns, "failed": failed,
                        "ok_pct": _pct(turns - failed, turns)},
        "adoption": {"turns": turns, "sessions": len(sessions),
                     "tenants": len(tenants)},
        "trust": {"turns": turns, "flagged": flagged,
                  "clean_pct": _pct(turns - flagged, turns),
                  "by_flag": by_flag},
        "unclassified_flags": unclassified,
    }


def part_rate(rows: list[Any], part: str) -> float | None:
    """Share of turns (0..1) with no flag of ``part``; None if no turns.
    Used by drift detection, one part at a time."""
    if part not in PARTS:
        raise ValueError(f"unknown part: {part}")
    valid = [r for r in rows if isinstance(r, dict)]
    if not valid:
        return None
    bad = sum(1 for r in valid
              if any(flag_part(f) == part for f in _flags(r)))
    return (len(valid) - bad) / len(valid)
