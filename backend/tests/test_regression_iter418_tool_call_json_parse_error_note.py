"""Iter 418 — Fix 3: a malformed JSON tool_call fence must produce a
corrective system note with the EXACT parse error, not a silent drop.

Retest 2026-11-29 (TJSNDHU/Aurem, test 3): the chat looped apologising
about "the exact JSON fence format required" — `extract_tool_calls`
(tools_bridge.py) silently dropped fenced blocks with invalid JSON
(warning log only), so the model never learned WHAT was wrong and
kept re-emitting broken fences until the turn budget died.

Fix: `extract_tool_calls` accepts an optional `parse_errors` out-param
collecting the exact JSONDecodeError per bad fence; the orchestrator
appends a corrective note to the transcript and lets the model retry.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from services.tools_bridge import extract_tool_calls


def test_bad_fenced_json_reports_exact_parse_error():
    errors: list[str] = []
    calls = extract_tool_calls(
        '```tool_call\n{"tool": "read_repo_file", "args": {"path": "x.py",}}\n```',
        parse_errors=errors,
    )
    assert calls == []
    assert errors, "a bad fence must report its parse error, not vanish"
    # The EXACT error (trailing comma) must be carried, not a generic line.
    assert "Expecting property name" in errors[0]
    assert "read_repo_file" in errors[0]


def test_valid_fenced_json_parses_and_reports_no_error():
    errors: list[str] = []
    calls = extract_tool_calls(
        '```tool_call\n{"tool": "list_repo_files", "args": {"path": "backend"}}\n```',
        parse_errors=errors,
    )
    assert len(calls) == 1
    assert calls[0]["tool"] == "list_repo_files"
    assert calls[0]["args"]["path"] == "backend"
    assert errors == []


def test_parse_errors_param_is_optional_backward_compatible():
    # Old callers pass no out-param: same behaviour as before, no raise.
    calls = extract_tool_calls(
        '```tool_call\n{"tool": "read_repo_file", "args": {"path": "x.py",}}\n```'
    )
    assert calls == []


def test_bad_json_fence_does_not_block_a_good_one():
    errors: list[str] = []
    text = (
        '```tool_call\n{"tool": "read_repo_file", "args": {"path": "x.py",}}\n```\n'
        '```tool_call\n{"tool": "search_repo", "args": {"query": "call_llm"}}\n```'
    )
    calls = extract_tool_calls(text, parse_errors=errors)
    # The good fence must still yield its call; the bad one must still
    # be reported alongside it.
    assert errors, "the malformed fence must still be reported"
    assert len(calls) == 1
    assert calls[0]["tool"] == "search_repo"
    assert calls[0]["args"]["query"] == "call_llm"


@pytest.mark.asyncio
async def test_orchestrator_appends_parse_error_note_and_retries(monkeypatch):
    """End-to-end of the Fix 3 loop: a bad fence on round 1 must reach
    round 2 as a corrective system note carrying the EXACT parse error
    — the model gets a chance to fix the JSON instead of the turn
    dying on a silent drop."""
    import services.orchestrator as orch

    seen_transcripts: list[str] = []
    script = [
        # Round 1: ONLY a malformed fence (trailing comma) — no prose.
        '```tool_call\n{"tool": "read_repo_file", "args": {"path": "x.py",}}\n```',
        # Round 2: plain final answer.
        "The file could not be read as a tool call, so here is a plain answer.",
    ]

    async def fake_llm(*args, **kwargs):
        transcript = args[1] if len(args) > 1 else kwargs.get("transcript", "")
        seen_transcripts.append(transcript)
        content = script.pop(0) if script else "done."
        return {"content": content, "provider": "test", "ok": True,
                "fallback_chain": []}

    monkeypatch.setattr(orch, "call_llm_with_meta", fake_llm)

    result = await orch.chat_with_tools(
        "Read x.py and tell me what it does",
        jwt_token="dummy", max_iters=4,
    )
    assert result["iterations"] >= 2
    # The corrective note must have reached the model on round 2,
    # carrying the exact JSON error — not a generic "fix your fence".
    assert len(seen_transcripts) >= 2
    assert "TOOL-CALL FORMAT CORRECTION" in seen_transcripts[1]
    assert "Expecting property name" in seen_transcripts[1]
    assert "plain answer" in result["content"]
