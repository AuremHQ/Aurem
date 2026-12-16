"""Iter 169 — guardrails against 'fix' hallucinations (BEHAVIOURAL).

  1. ~~Short 'fix'/'ship'/'do it' messages with NO prior `aurem-handoff`~~
     ~~fence in the recent history must trigger a clarification reply~~
     REMOVED in Iter 212m-26 along with the entire `_maybe_clarify_short_fix`
     and ship-shortcut auto-trigger path. Short replies now fall into
     the normal orchestrator and get a conversational answer.
  2. The CTO persona must contain Rule 8 — ANALYSIS → SPEC CONTRACT —
     forbidding analysis turns that end without a concrete spec.
     Verified by CALLING build_persona() — the function that composes
     the system prompt the model actually receives — not by grepping
     the source file.
  3. The orchestrator budget-hit message must be USER-FIRST — never
     blame system limits and never push work back onto the user with
     'narrow your ask'. Founder directive Iter 212m-208 explicitly
     reversed the earlier 'I ran out of time' / 'narrow to one file'
     wording. The current contract, enforced below by CALLING
     _synthesise_max_iters_summary() with real invocations:
       - MUST summarise the surfaces already inspected
         (via the invocations' read_repo_file paths + tools).
       - MUST NOT lead with 'I ran out of time'.
       - MUST NOT tell the user to 'narrow the ask'.
       - MUST NOT re-introduce the old '4-pillar sweep' language.
       - MUST NOT offer 'send the same prompt again' — Iter 388k
         removed that template because it caused infinite loops
         (the old source-grep version of this file asserted the
         OPPOSITE via a docstring mention; that assertion was stale).

Rewritten 2026-12-10 (PR #414 fix): the previous version read the
orchestrator source files as text and asserted on string slices —
pure STATIC_GREP. These tests now execute the production functions
and assert on their real output.
"""
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.orchestrator import _synthesise_max_iters_summary
from services.orchestrator_persona import build_persona


# ── Fix 2 ─────────────────────────────────────────────────────────────

def test_persona_has_rule_8_analysis_spec_contract():
    # CORE layer only ("hi" is a greeting — no EXECUTE/REPO layers).
    persona = build_persona("hi")
    assert "ANALYSIS → SPEC CONTRACT" in persona, (
        "Rule 8 (ANALYSIS → SPEC CONTRACT) missing from the composed "
        "CTO persona"
    )
    # Must reference the canonical mechanism — the aurem-handoff fence.
    rule_block = persona[persona.index("ANALYSIS → SPEC CONTRACT"):]
    assert "aurem-handoff" in rule_block[:1200]
    assert "Which file" in rule_block[:1200]
    # Must explicitly forbid speculating about unread files.
    assert "not actually called read_repo_file" in rule_block[:1200] \
        or "speculating about file contents" in persona.lower()[:1200]


def test_rule_8_lives_in_core_layer():
    """Rule 8 sits inside the TOP-OF-MIND HARD RULES block which is
    pinned to L1 core — so it's always loaded, even in execute path."""
    persona = build_persona("hi")
    rules_start = persona.index("TOP-OF-MIND HARD RULES")
    # Next section heading after the rules block in the composed output:
    next_heading = persona.index("# ROLLBACK", rules_start)
    rules_block = persona[rules_start:next_heading]
    assert "ANALYSIS → SPEC CONTRACT" in rules_block, (
        "Rule 8 must be inside the TOP-OF-MIND HARD RULES block (L1 core)"
    )


# ── Fix 3 (post Iter 212m-208 founder directive) ──────────────────────

_READ_INVOCATIONS = [
    {
        "tool": "read_repo_file",
        "args": {"path": "backend/services/auth.py"},
        "result": {"content": "def login():\n    pass\n"},
    },
    {
        "tool": "search_repo",
        "args": {"query": "login"},
        "result": {"summary": "login lives in services/auth.py"},
    },
]


def test_budget_hit_message_is_user_first_not_blame():
    """The synthesised max-iters summary must NEVER blame system limits
    ('I ran out of time') or tell the user to 'narrow the ask' — those
    were the Iter 169 wording that Iter 212m-208 explicitly reversed
    per founder ruling. It must also NOT offer 'send the same prompt
    again' — Iter 388k removed that template (infinite loops).

    Every output branch is exercised: Case 1/2 (real file + web
    content inlined), Case 3 with seen paths (reads happened but no
    content to inline), and Case 3 with no paths at all. A grep of
    the function source cannot prove any of these — only calling it
    with each shape of invocations can."""
    outputs = [
        # Case 1 + 2: file bodies + web summary inlined.
        _synthesise_max_iters_summary(
            "fix the login bug", _READ_INVOCATIONS
        ),
        # Case 3 with seen paths: reads happened, but the results
        # carried no content to inline — the fallback names the paths.
        _synthesise_max_iters_summary(
            "fix the login bug",
            [
                {
                    "tool": "read_repo_file",
                    "args": {"path": "backend/services/auth.py"},
                    "result": {},
                },
            ],
        ),
        # Case 3 with no paths at all.
        _synthesise_max_iters_summary("fix the login bug", []),
    ]
    banned_phrases = [
        "I ran out of time",
        "narrow the ask to one file",
        "narrow your ask",
        "please reformulate",
        "send the same prompt again",
    ]
    for out in outputs:
        # Old vague / dead phrases must NOT be present:
        assert "4-pillar sweep" not in out, (
            "'4-pillar sweep' — dead Iter 169 wording, must stay removed"
        )
        for phrase in banned_phrases:
            assert phrase.lower() not in out.lower(), (
                f"blame-tone phrase {phrase!r} leaked into the user-facing "
                f"summary. Iter 212m-208 / Iter 388k forbids this."
            )
    # Case 3 with seen paths must still name the file that was read.
    assert "backend/services/auth.py" in outputs[1]


def test_budget_hit_summary_uses_real_seen_paths():
    """The user-facing summary MUST cite files the model actually read
    this turn — not a generic prompt example — and must record the
    tools used so the reply is auditable."""
    out = _synthesise_max_iters_summary(
        "show me the auth code",
        [
            {
                "tool": "read_repo_file",
                "args": {"path": "backend/services/auth.py"},
                "result": {"content": "def login():\n    pass\n"},
            },
            {
                "tool": "read_repo_file",
                "args": {"path": "backend/routers/chat.py"},
                "result": {"content": "router = APIRouter()\n"},
            },
            {"tool": "search_repo", "args": {"query": "auth"},
             "result": {}},
        ],
    )
    # Must derive the summary from real invocations, not a canned string.
    assert "backend/services/auth.py" in out, (
        "budget-hit summary must cite the files actually read this turn"
    )
    assert "backend/routers/chat.py" in out
    # Must record tools used so the reply is auditable.
    assert "read_repo_file" in out
    assert "search_repo" in out
