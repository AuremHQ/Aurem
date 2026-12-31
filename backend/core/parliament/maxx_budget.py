"""ORA speed plan, Phase 4: Maxx call budget (flag LOOP_MAXX_BUDGET, default OFF).

Problem: a Maxx code edit runs the full 3-member Council for every file
(3 votes, then a CEO judge when no vote clears the floor, then a DeepSeek
rescue when the judge stalls): 3 to 5 calls even for a one-line fix.

Fix (flag ON, Maxx + code_fix + first attempt only):
  * ONE draft call.
  * The review (2 more drafts + CEO judge) runs only when the draft fails
    the EXISTING quality gate (empty, syntax-invalid, below the CEO score
    floor) or the file is high-risk.
  * Hard cap of MAX_CALLS (4) LLM calls per file. The CEO rescue is the 5th
    call, so it is switched off inside the budget.

The quality gates (syntax verify, score floor, integrity/scope guards in the
loop engine) are not changed here. OFF = zero behaviour change.
"""
from __future__ import annotations

import os
import re

from .scoring import _syntax_valid

MAX_CALLS = 4
SCORE_FLOOR = 0.55  # same value as CEO.SCORE_FLOOR (kept in sync by a test)

# Path parts that make a file high-risk: money, auth/secrets, CI/deploy,
# schema migrations. Matched on whole path segments or file-name stems so
# "author_bio.py" does not match "auth".
_HIGH_RISK_RE = re.compile(
    r"(?:^|[/_.\-])(?:auth|oauth|jwt|session|permissions?|secrets?|"
    r"stripe|billing|payments?|checkout|webhooks?|migrations?|"
    r"workflows?|dockerfile|caddyfile|\.env[\w.]*|credentials?)"
    r"(?:$|[/_.\-])",
    re.IGNORECASE,
)


def is_enabled() -> bool:
    return os.environ.get("LOOP_MAXX_BUDGET", "").strip().lower() in ("1", "true")


def should_use_maxx_budget(*, mode: str | None, task_type: str | None,
                           attempt: int = 1) -> bool:
    """Pure gate: flag ON, Maxx, code_fix, first attempt."""
    if not is_enabled() or attempt != 1:
        return False
    if (mode or "").strip().lower() != "maxx":
        return False
    return (task_type or "").lower() == "code_fix"


def is_high_risk_path(path: str | None) -> bool:
    if not path or not isinstance(path, str):
        return False
    norm = path.replace("\\", "/").strip()
    return bool(_HIGH_RISK_RE.search(norm))


def review_reason(output: str | None, *, file_path: str | None,
                  score: float | None) -> str | None:
    """Why the draft needs a review, or None when it can ship as is."""
    if not output or not output.strip():
        return "empty"
    if not _syntax_valid(output, file_path=file_path):
        return "syntax_invalid"
    if (score or 0.0) < SCORE_FLOOR:
        return "below_floor"
    if is_high_risk_path(file_path):
        return "high_risk"
    return None
