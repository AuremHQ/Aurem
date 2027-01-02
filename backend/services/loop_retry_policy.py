"""Retry policy for per-file generation (ORA spend incident 2027-01-01).

A retry used to escalate to the full Council (3 members + CEO) whatever
the first failure was. More models cannot fix an empty balance, a
rate limit or a timeout, so those no longer escalate:

  blocked    balance / cost cap / key rejected -> no retry (user must act)
  transient  timeout / 429 / 5xx / network     -> retry, single model
  capability anything else (bad output ...)    -> retry, Council (as before)

Unknown or empty reasons are "capability": the old behaviour is the
safe default. Pure functions, no I/O.
"""
from __future__ import annotations

import asyncio
import re

_TRANSIENT = re.compile(
    r"timed? ?out|timeout|\b429\b|rate.?limit|too many requests|"
    r"\b50[234]\b|5xx|service unavailable|bad gateway|"
    r"connection.*(reset|refused|closed)|network|unreachable", re.IGNORECASE)


def classify_failure(reason) -> str:
    if isinstance(reason, (TimeoutError, asyncio.TimeoutError)):
        return "transient"
    text = str(reason or "").strip()
    if not text:
        return "capability"
    from services.loop_auto_replan import classify_blocker
    if classify_blocker("execute", text) in (
            "hard_gate:cost_cap", "hard_gate:auth"):
        return "blocked"
    if _TRANSIENT.search(text):
        return "transient"
    return "capability"


def retry_decision(kind: str, attempt: int = 1) -> dict:
    if kind == "blocked":
        return {"retry": False, "council": False}
    if kind == "transient":
        return {"retry": True, "council": False}
    return {"retry": True, "council": True}
