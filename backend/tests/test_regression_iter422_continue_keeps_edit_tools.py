"""Iter 422 — the Continue button / "yes" must keep the EDIT tools.

Live repro 2026-12-05 (auremcto.com, AuremHQ/Aurem@main): after "fix what
you found" / "yes fix" ORA only showed "partial view" file dumps and closed
with "I paused partway through ... Incomplete". The turn's tool log listed
only read_repo_file / search_repo / read_repo_files — never a write/patch tool.

Root cause: routers/chat_pre_llm.py promotes a confirmed offer (Continue
button, bare "yes") to the "agentic" tier, but services/orchestrator.py
re-derived the tier from the RAW prompt. "Please continue from where you
left off." / "yes" classify as casual there, which core/tool_router maps to
the read-only "query" group, so the model could read but never edit.

Fix: the caller's already-resolved tier is passed to chat_with_tools as
`intent_tier` and can only UPGRADE the tool catalog, never downgrade it.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

EDIT_TOOLS = {"write_repo_file", "patch_repo_file"}
CONTINUE_PROMPT = "Please continue from where you left off."


def _names(tools):
    return {t.get("name") for t in tools}


async def _catalog(prompt, *, is_founder=False, **kw):
    import services.orchestrator as orch

    tools, text = await orch._chat_with_tools_setup_tools_catalog(
        [], is_founder, prompt, **kw
    )
    return _names(tools), text


# ── unit: the tier handed in by the caller reaches the tool catalog ──────────

@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [
    CONTINUE_PROMPT, "yes", "do it", "go ahead", "all", "yes fix",
])
async def test_confirmed_offer_turn_gets_edit_tools(prompt):
    names, _ = await _catalog(prompt, intent_tier="agentic")
    assert EDIT_TOOLS <= names, f"{prompt!r} lost edit tools: {sorted(names)}"


@pytest.mark.asyncio
async def test_clarify_tier_from_caller_also_gets_edit_tools():
    names, _ = await _catalog(CONTINUE_PROMPT, intent_tier="clarify")
    assert EDIT_TOOLS <= names


# ── no regression: without a caller tier, behaviour is unchanged ─────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [CONTINUE_PROMPT, "yes", "do it"])
async def test_no_caller_tier_keeps_previous_read_only_behaviour(prompt):
    names, _ = await _catalog(prompt)
    assert not (EDIT_TOOLS & names)
    assert "read_repo_file" in names


@pytest.mark.asyncio
async def test_clear_edit_request_still_gets_edit_tools_without_caller_tier():
    names, _ = await _catalog("fix the login bug in checkout.js")
    assert EDIT_TOOLS <= names


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["query", "casual"])
async def test_caller_tier_never_downgrades_or_upgrades_unasked(tier):
    """A caller saying query/casual must not add edit tools to a read-only ask."""
    names, _ = await _catalog("what does this repo do?", intent_tier=tier)
    assert not (EDIT_TOOLS & names)


@pytest.mark.asyncio
async def test_caller_tier_never_downgrades_a_clear_edit_request():
    names, _ = await _catalog("fix the login bug in checkout.js", intent_tier="query")
    assert EDIT_TOOLS <= names


# ── security / abuse cases ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_non_founder_never_gets_admin_tools_even_when_agentic():
    names, text = await _catalog(CONTINUE_PROMPT, intent_tier="agentic",
                                 is_founder=False)
    assert "execute_bash" not in names
    assert not any(n.startswith("vercel_") for n in names)
    assert "execute_bash" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    None, "", "AGENTIC", "agentic; drop", {"$ne": None}, ["agentic"], 7,
    "x" * 10_000, "\u202eagentic", "agentic\n",
])
async def test_malformed_caller_tier_is_ignored_and_never_escalates(bad):
    names, _ = await _catalog(CONTINUE_PROMPT, intent_tier=bad)
    assert not (EDIT_TOOLS & names)


@pytest.mark.asyncio
async def test_unicode_and_empty_prompts_do_not_crash():
    for prompt in ["", " ", "योजना जारी रखो", "继续", "💥" * 50, None]:
        names, _ = await _catalog(prompt, intent_tier="agentic")
        assert isinstance(names, set)


@pytest.mark.asyncio
async def test_catalog_is_idempotent_for_repeated_calls():
    a, _ = await _catalog(CONTINUE_PROMPT, intent_tier="agentic")
    b, _ = await _catalog(CONTINUE_PROMPT, intent_tier="agentic")
    assert a == b


# ── integration: the real chat_with_tools loop forwards the tier ─────────────

def test_chat_with_tools_accepts_intent_tier_parameter():
    import services.orchestrator as orch

    params = inspect.signature(orch.chat_with_tools).parameters
    assert "intent_tier" in params
    assert params["intent_tier"].default is None


@pytest.mark.asyncio
async def test_chat_with_tools_forwards_intent_tier_into_tool_catalog(monkeypatch):
    import services.orchestrator as orch

    seen = {}
    real = orch._chat_with_tools_setup_tools_catalog

    async def spy(tools, is_founder, prompt, **kw):
        out = await real(tools, is_founder, prompt, **kw)
        seen["names"] = _names(out[0])
        seen["kw"] = kw
        return out

    async def fake_llm(*a, **k):
        return {"content": "Done — the change is applied.", "provider": "test",
                "ok": True, "fallback_chain": []}

    monkeypatch.setattr(orch, "_chat_with_tools_setup_tools_catalog", spy)
    monkeypatch.setattr(orch, "call_llm_with_meta", fake_llm)

    await orch.chat_with_tools(CONTINUE_PROMPT, jwt_token="dummy", max_iters=2,
                               intent_tier="agentic")
    assert seen["kw"].get("intent_tier") == "agentic"
    assert EDIT_TOOLS <= seen["names"]


@pytest.mark.asyncio
async def test_chat_with_tools_without_tier_stays_read_only_for_continue(monkeypatch):
    import services.orchestrator as orch

    seen = {}
    real = orch._chat_with_tools_setup_tools_catalog

    async def spy(tools, is_founder, prompt, **kw):
        out = await real(tools, is_founder, prompt, **kw)
        seen["names"] = _names(out[0])
        return out

    async def fake_llm(*a, **k):
        return {"content": "ok", "provider": "test", "ok": True,
                "fallback_chain": []}

    monkeypatch.setattr(orch, "_chat_with_tools_setup_tools_catalog", spy)
    monkeypatch.setattr(orch, "call_llm_with_meta", fake_llm)

    await orch.chat_with_tools(CONTINUE_PROMPT, jwt_token="dummy", max_iters=2)
    assert not (EDIT_TOOLS & seen["names"])
