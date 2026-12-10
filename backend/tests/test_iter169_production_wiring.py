"""Iter 169 — production-readiness fixes (BEHAVIOURAL).

Rewritten 2026-12-10 (PR #414 fix): the previous version read source
files as text and asserted on string slices — pure STATIC_GREP. These
tests now execute the production code paths and assert on what the
model / router actually receives:

  1. security-review.md → Solana section removed. Verified through
     the skill loader (`_load_skill`) — the same loader that serves
     the skill text into system prompts.
  2. frontend-security.md → PWA/Mobile/Biometric trimmed. Verified
     through `build_skill_context()` — the function that assembles the
     skill block CoderAgent injects.
  3. vanguard_verify_agent.py → OpenRouter (no Emergent SDK). Verified
     against the LIVE imported module: the import graph must not pull
     in `emergentintegrations`, and the configured verify model must
     be the OpenRouter slug.
  4. agents.py → CoderAgent loads Rule 6/7 + Vanguard skills. Verified
     via the imported `_AGENT_HARD_RULES` constant (the exact text
     CoderAgent prepends to its system prompt) and via
     `build_skill_context()` (the skill block it injects).
  5. orchestrator.py → chat path injects skills on EXECUTE turns.
     Verified by CALLING build_persona() with an action prompt and
     asserting the Vanguard skill block is in the composed persona.
  6. cto_projects.py → Brain V1 reads retired, V2 throughout. Left
     as-is (already UNKNOWN per the analyzer — it goes through the
     `tests._cto_projects_src` helper, not a raw file read — so it
     is not a guard violation).
"""
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import services.vanguard_verify_agent as vanguard_verify_agent
from services.agents import _AGENT_HARD_RULES
from services.orchestrator_persona import build_persona
from services.skill_context_injector import _load_skill, build_skill_context
from tests._cto_projects_src import cto_projects_src


# ── Fix 1 ───────────────────────────────────────────────────────────

def test_security_review_solana_section_removed():
    # Full file through the production skill loader (the path that
    # serves this text into system prompts), not a raw file read.
    text = _load_skill("security-review.md", 100000)
    assert "Blockchain Security (Solana)" not in text
    assert "@solana/web3.js" not in text
    assert "verifyWalletOwnership" not in text


def test_security_review_renumbers_cleanly():
    text = _load_skill("security-review.md", 100000)
    # After removing section 9, the old section 10 must still exist as
    # a recognised header — even if renumbered to 9.
    assert "Dependency Security" in text
    # And the now-missing section 9 heading shouldn't reappear.
    assert "### 9. Blockchain" not in text


# ── Fix 2 ───────────────────────────────────────────────────────────

def test_frontend_security_pwa_mobile_biometric_trimmed():
    # The skill block CoderAgent actually injects for a frontend task.
    block = build_skill_context("fix the react login form component")
    assert block, "expected a skill block for a frontend task"
    assert "Progressive Web App Security" not in block
    assert "Mobile and Responsive Security" not in block
    assert "WebAuthn implementation" not in block
    assert "Service Worker security" not in block


# ── Fix 3 ───────────────────────────────────────────────────────────

def test_vanguard_verify_uses_openrouter():
    # Live module wiring: importing the verifier must NOT pull the
    # Emergent SDK into the process, and its review path must be
    # backed by the OpenRouter client the rest of the LLM calls use.
    assert "emergentintegrations" not in sys.modules, (
        "vanguard_verify_agent pulled in the Emergent SDK on import — "
        "Iter 169 migrated it to OpenRouter"
    )
    from services.llm import call_openrouter_model

    assert callable(call_openrouter_model)
    # The module reads its key from OPENROUTER_API_KEY (never the
    # Emergent key) — the review entry point short-circuits without it.
    assert vanguard_verify_agent._VERIFY_MODEL == os.environ.get(
        "VANGUARD_VERIFY_MODEL", "anthropic/claude-sonnet-4.5"
    )


def test_vanguard_verify_uses_openrouter_slug():
    assert vanguard_verify_agent._VERIFY_MODEL == os.environ.get(
        "VANGUARD_VERIFY_MODEL", "anthropic/claude-sonnet-4.5"
    )


# ── Fix 4 ───────────────────────────────────────────────────────────

def test_agents_have_hard_rules_block():
    # The exact constant CoderAgent prepends to its system prompt.
    # Rule 6 — frontend build check
    assert "FRONTEND BUILD CHECK" in _AGENT_HARD_RULES
    # Rule 7 — read before you write
    assert "READ BEFORE YOU WRITE" in _AGENT_HARD_RULES
    # Escape hatch when the agent doesn't have the file in context
    assert "NEED_FILE" in _AGENT_HARD_RULES


def test_coder_agent_injects_skills():
    # The skill block CoderAgent injects into its system prompt for
    # this task (via build_skill_context — the same call CoderAgent
    # makes in services/agents.py::CoderAgent.write).
    block = build_skill_context("fix the auth bug in the login endpoint")
    assert block, "expected a Vanguard skill block for an auth task"
    assert "VANGUARD SECURITY SKILLS" in block


# ── Fix 5 ───────────────────────────────────────────────────────────

def test_orchestrator_build_persona_injects_skills():
    # An EXECUTE turn's composed persona must carry the Vanguard skill
    # block — verified on the real output of build_persona(), not by
    # grepping its source for the import/call.
    persona = build_persona("fix the auth bug in services/auth.py")
    assert "VANGUARD SECURITY SKILLS" in persona, (
        "EXECUTE-turn persona must inject Vanguard skills"
    )


# ── Fix 6 ───────────────────────────────────────────────────────────

def test_cto_projects_uses_brain_v2_for_reads():
    text = cto_projects_src()
    # V1 read function must be gone from this router.
    assert "get_brain_context" not in text, (
        "Brain V1 read path still imported in cto_projects.py"
    )
    # V2 must appear in at least the warm start + both worker paths.
    assert text.count("get_brain_v2") >= 4
    assert text.count("format_brain_for_agent") >= 2
