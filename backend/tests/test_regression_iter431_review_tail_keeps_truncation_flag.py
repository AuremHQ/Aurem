"""Iter 431 — a cut-off reply must stay flagged "partial" when the review
tail hands the SAME text back.

Root cause: orchestrator cleared the iter-427 truncation flag whenever
`review_tail` returned any non-empty content. Maxx mode (and an
un-reviewed swift/pro pass) returns the original content unchanged, so
a draft cut at the token cap was delivered as a finished answer.
The flag may only be cleared when the reviewer actually rewrote the text.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

CUT = "def handle(x):\n    return compute(x"


def _scripted(content, fr):
    async def fake_llm(*a, **k):
        return {"content": content, "provider": "test", "ok": True,
                "fallback_chain": [], "finish_reason": fr}
    return fake_llm


def _fake_coordinator(monkeypatch, returned):
    from services import agents

    class _Coord:
        def __init__(self, mode="swift"):
            pass

        async def review_tail(self, content, prompt, file_path=""):
            return {"content": returned if returned is not None else content,
                    "was_reviewed": returned is not None,
                    "providers_used": [], "security_findings": []}

    monkeypatch.setattr(agents, "CoordinatorAgent", _Coord)


async def _run(monkeypatch, mode, returned, fr="length"):
    import services.orchestrator as orch

    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted(CUT, fr))
    monkeypatch.setattr(orch, "_is_code_task", lambda *a, **k: True)
    _fake_coordinator(monkeypatch, returned)
    return await orch.chat_with_tools(
        "write a python function", jwt_token="dummy", max_iters=3, mode=mode)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["maxx", "swift", "pro"])
async def test_unchanged_review_keeps_output_truncated(monkeypatch, mode):
    r = await _run(monkeypatch, mode, returned=None)
    assert r["turn_state"] == "partial"
    assert r["failure_mode"] == "output_truncated"
    assert r["continue_available"] is True


@pytest.mark.asyncio
async def test_rewritten_by_reviewer_is_not_flagged(monkeypatch):
    fixed = "def handle(x):\n    return compute(x)\n"
    r = await _run(monkeypatch, "swift", returned=fixed)
    assert r["turn_state"] == "success"
    assert "failure_mode" not in r


@pytest.mark.asyncio
async def test_stop_with_unchanged_review_stays_success(monkeypatch):
    r = await _run(monkeypatch, "maxx", returned=None, fr="stop")
    assert r["turn_state"] == "success"
