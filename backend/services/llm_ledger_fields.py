"""services/llm_ledger_fields.py — extra fields for llm_cost_ledger rows.

Roadmap P0 (call ledger): lets cost be split by layer, by Council vs
single-model, and by ok / error / capped, so "51% of calls failed" and
"Council = 73% of cost" are measured from the ledger, not guessed.

Pure helpers, no I/O. Only short codes are kept — never the raw error
text or any prompt — so a provider message containing a secret cannot
reach the ledger.
"""
from __future__ import annotations

_MAX = 64


def _s(value) -> str | None:
    """Short plain string or None. Dicts/lists/numbers are stringified so
    a Mongo operator object can never become a stored sub-document."""
    if value is None:
        return None
    return str(value)[:_MAX]


def classify_outcome(result) -> str:
    """ok | capped | error."""
    if not isinstance(result, dict):
        return "error"
    if result.get("ok"):
        return "ok"
    code = str(result.get("error_code") or "").upper()
    return "capped" if code.startswith("COST_CAP") else "error"


def is_council(provider) -> bool:
    return "council" in str(provider or "").lower()


def build_fields(result, *, phase_tag=None, mode=None, review_mode=None,
                 feature=None) -> dict:
    res = result if isinstance(result, dict) else {}
    return {
        "layer": _s(phase_tag) or _s(feature),
        "outcome": classify_outcome(result),
        "council": is_council(res.get("provider")),
        "mode": _s(mode),
        "review_mode": _s(review_mode),
        "error_code": _s(res.get("error_code")),
    }
