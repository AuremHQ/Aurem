"""Server-side tool-loop budget for one chat turn (Iter 424).

Before this module the number of tool rounds a turn could use was derived
from `max_tool_iters` in the request body. The UI always sends 2, so the
effective budget was whatever the route's clamp happened to produce, and a
client could also pick it. The budget is a server decision: it is a cost and
latency control, not a user preference.

Only the round count lives here. The wall-clock limit
(`ORCH_PER_TURN_BUDGET_S`) and the per-tool call cap stay in
`services/orchestrator.py`, where the loop enforces them.

The defaults are deliberately modest, and they are NOT measured: a plain
"read this file" turn needs at most search -> read -> answer, a multi-step
fix needs more. Tune them with the env vars below once real turn data
exists. Values are clamped to 1..12, where 12 is the orchestrator's own
hard ceiling (`_PLAN_EXTENSION_MAX_ITERS`).
"""
from __future__ import annotations

import os

_MIN_ITERS = 1
_MAX_ITERS = 12


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        value = int((raw or "").strip())
    except ValueError:
        return default
    return max(_MIN_ITERS, min(_MAX_ITERS, value))


def iteration_budget(tier: str | None) -> int:
    """Tool rounds allowed for a turn of the given intent tier.

    `query` (read-only questions) gets the smaller budget. Every other tier
    — agentic, clarify, and the casual fallback that reaches the full
    pipeline when the cheap path failed — gets the larger one, so an unknown
    or missing tier can never silently get *less* than a real task.
    """
    if tier == "query":
        return _env_int("TURN_ITERS_QUERY", 5)
    return _env_int("TURN_ITERS_AGENTIC", 8)
