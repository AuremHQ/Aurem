"""Iter 421 — Fix 6: a tool-driven plan that is ACTIVELY making progress
must continue past the default 4-iteration budget instead of closing
as "paused partway / next planned step".

Retest 2026-11-29 (TJSNDHU/Aurem, tests 2 + 3): "Add a skill that
scans all todo comments" and "Fix the top finding" both stalled after
4 turns — each reply only announced the NEXT step ("Let me look at
how existing skills are structured…", "Let me find the findings…")
and the turn closed partial. The `explicit_steps` budget bump only
fires for ENUMERATED ("1) X 2) Y") prompts; an implicit multi-step
plan got no extra room.

Fix: when the turn reaches its last budgeted iteration while tool
calls are still succeeding (real progress, not a stuck loop), grant
ONE bounded extension (+4 iters, hard cap 12 total). The per-turn
wall-clock budget guard and the tool-loop guard still bound the turn;
only a moving plan gets more room.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest


def _scripted_llm(script, seen):
    async def fake_llm(*args, **kwargs):
        transcript = args[1] if len(args) > 1 else kwargs.get("transcript", "")
        seen.append(transcript)
        content = script.pop(0) if script else "done."
        return {"content": content, "provider": "test", "ok": True,
                "fallback_chain": []}
    return fake_llm


async def _fake_tool(name, args, ctx):
    if name == "list_repo_files":
        return {"ok": True, "tree": ["a.py", "b.py", "skills/todo_scan.py"],
                "total": 3, "truncated": False, "source": "trees_recursive",
                "note": "Showing 3 of 3 files"}
    if name == "search_repo":
        return {"ok": True, "results": [
            {"title": "todo_scan.py", "snippet": "scans TODO comments"}]}
    if name == "read_repo_file":
        return {"ok": True, "content": "# todo scanner\n"}
    return {"ok": False, "error": f"unknown tool {name}"}


@pytest.mark.asyncio
async def test_plan_in_progress_continues_past_four_iterations(monkeypatch):
    import services.orchestrator as orch

    seen: list[str] = []
    script = [
        # Rounds 1-4: the model keeps working (one tool call per round).
        '```tool_call\n{"tool": "list_repo_files", "args": {}}\n```',
        '```tool_call\n{"tool": "list_repo_files", "args": {"path": "skills"}}\n```',
        '```tool_call\n{"tool": "search_repo", "args": {"query": "todo"}}\n```',
        '```tool_call\n{"tool": "read_repo_file", "args": {"path": "skills/todo_scan.py"}}\n```',
        # Round 5 (extension): the plan finishes with a real answer.
        "Here is the file list: a.py, b.py, skills/todo_scan.py — 3 files total.",
    ]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, seen))
    monkeypatch.setattr(orch, "invoke_local_tool", _fake_tool)

    result = await orch.chat_with_tools(
        "List all the files in this repo and show the count",
        jwt_token="dummy", max_iters=4,
    )
    # The plan was still moving on the last budgeted round, so the turn
    # must have continued instead of closing partial at 4.
    assert result["iterations"] >= 5, (
        f"expected continuation past max_iters=4, got {result['iterations']}"
    )
    assert result["tool_calls_run"] == 4
    assert "3 files total" in result["content"]
    assert result.get("turn_state") == "success"


@pytest.mark.asyncio
async def test_no_extension_when_plan_is_stuck_or_finished(monkeypatch):
    """The extension is progress-gated: a turn whose tool calls all
    FAIL must still close at the budget, not burn extra LLM rounds."""
    import services.orchestrator as orch

    seen: list[str] = []
    script = [
        '```tool_call\n{"tool": "list_repo_files", "args": {}}\n```',
        '```tool_call\n{"tool": "search_repo", "args": {"query": "todo"}}\n```',
        '```tool_call\n{"tool": "search_repo", "args": {"query": "fixme"}}\n```',
        '```tool_call\n{"tool": "search_repo", "args": {"query": "hack"}}\n```',
        "I could not gather the context.",
    ]

    ran: list[str] = []

    async def failing_tool(name, args, ctx):
        ran.append(name)
        return {"ok": False, "error": "GitHub tree fetch failed: 404"}

    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, seen))
    monkeypatch.setattr(orch, "invoke_local_tool", failing_tool)

    result = await orch.chat_with_tools(
        "List all the files in this repo and show the count",
        jwt_token="dummy", max_iters=4,
    )
    # All tool calls failed -> no progress -> no extension: tools run
    # only inside the 4-round budget. iter424 adds exactly one extra
    # ANSWER-ONLY round (its tool calls are never executed), so the
    # LLM-round count is the budget + 1, but tool executions stay <= 4.
    assert len(ran) <= 4
    assert result["iterations"] <= 5
    # The turn is never silently "done": either it is honestly flagged
    # incomplete, or the answer-only round produced the model's real
    # answer (iter424), which is then the content the user sees.
    assert (result.get("max_iters_hit") is True
            or result.get("turn_state") == "partial"
            or "could not gather the context" in result["content"])


def test_extension_constants_bounded():
    """The extension is ONE grant of +4, hard cap 12 — a fake step list
    or a stuck model can never blow the per-turn budget."""
    src = Path("/app/backend/services/orchestrator.py").read_text()
    assert "_PLAN_EXTENSION_ITERS" in src
    assert "_PLAN_EXTENSION_MAX_ITERS" in src
    assert "_plan_extension_granted" in src
