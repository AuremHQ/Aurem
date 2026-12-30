"""2026-12-30 live P0: Loop plan card showed '1 step(s) · 0 file(s)'
+ 'Unable to parse plan.' 4x, Approve then changed no files; Prompt
mode said model returned no tools 2x. Root: _generate_plan ignored
meta ok=False / empty content and fabricated a fake 1-bullet 0-file
plan from any non-strict-JSON reply, so Approve executed nothing.
Fix: surface provider errors, extract JSON embedded in prose/fences,
never fabricate an approvable empty plan.
"""
import asyncio
import sys
import types

import pytest

from services.loop_engine_plan import _generate_plan, _parse_plan_content
from services.loop_intent import detect_read_only_intent


def test_parse_strict_json():
    plan = _parse_plan_content(
        '{"title":"Fix PIN","files_to_change":["a.dart"],'
        '"bullets":["one"],"estimated_time":"~3 minutes"}')
    assert plan["files_to_change"] == ["a.dart"]
    assert plan["bullets"] == ["one"]


def test_parse_json_inside_fence_and_prose():
    plan = _parse_plan_content(
        'Here is the plan:\n```json\n{"title":"Fix PIN",'
        '"files_to_change":["a.dart"],"bullets":["one"],'
        '"estimated_time":"~3 minutes"}\n```\nDone.')
    assert plan is not None
    assert plan["files_to_change"] == ["a.dart"]


def test_parse_json_with_prose_prefix_and_suffix():
    plan = _parse_plan_content(
        'Plan follows {"title":"T","files_to_change":[],'
        '"bullets":["x {nested} brace"],"estimated_time":"?"} hope helps')
    assert plan is not None
    assert plan["bullets"] == ["x {nested} brace"]


def test_parse_garbage_returns_none_not_fake_plan():
    assert _parse_plan_content("") is None
    assert _parse_plan_content("sorry, no plan") is None


def _stub_llm(monkeypatch, meta):
    llm = types.ModuleType("services.llm")

    async def call_llm_with_meta(*a, **k):
        return meta

    llm.call_llm_with_meta = call_llm_with_meta
    identity = types.ModuleType("services.identity")
    identity.OR_IDENTITY = "You are ORA."
    monkeypatch.setitem(sys.modules, "services.llm", llm)
    monkeypatch.setitem(sys.modules, "services.identity", identity)


def test_provider_error_surfaces_not_fake_plan(monkeypatch):
    _stub_llm(monkeypatch, {"ok": False, "content": "",
                            "error": "Both glm-5.2 and Claude unavailable"})
    with pytest.raises(RuntimeError, match="unavailable"):
        asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))


def test_empty_content_surfaces_not_fake_plan(monkeypatch):
    _stub_llm(monkeypatch, {"ok": True, "content": "  "})
    with pytest.raises(RuntimeError, match="empty"):
        asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))


def test_non_json_content_surfaces_not_fake_plan(monkeypatch):
    _stub_llm(monkeypatch, {"ok": True, "content": "I cannot plan this."})
    with pytest.raises(RuntimeError, match="non-JSON|parse"):
        asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))


def test_action_prompts_are_never_read_only():
    for text in ("Fix the PIN flow", "Build the reset screen",
                 "Edit api_service.dart error handling"):
        is_ro, _ = detect_read_only_intent(text)
        assert is_ro is False, text
