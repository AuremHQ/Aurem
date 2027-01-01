"""2026-12-30 live SPG-through-Ora blockers.

Planner non-JSON failed with no retry; a code-fix plan with zero files
was labelled read-only; a truncated whole-file rewrite passed EXECUTE
and only died in VERIFY/self-heal repeating the same rewrite.
"""
import asyncio
import sys
import types

import pytest
from services import loop_hunks as h
from services.loop_engine_plan import _generate_plan
from services.loop_intent import detect_read_only_intent


def _stub_sequence(monkeypatch, metas):
    calls = []
    llm = types.ModuleType("services.llm")

    async def call_llm_with_meta(*a, **k):
        calls.append((a, k))
        return metas[min(len(calls) - 1, len(metas) - 1)]

    llm.call_llm_with_meta = call_llm_with_meta
    identity = types.ModuleType("services.identity")
    identity.OR_IDENTITY = "You are ORA."
    monkeypatch.setitem(sys.modules, "services.llm", llm)
    monkeypatch.setitem(sys.modules, "services.identity", identity)
    return calls


GOOD = {"ok": True, "content": '{"title":"Fix PIN","files_to_change":["a.dart"],"bullets":["one"],"estimated_time":"~3 minutes","acceptance_criteria":[{"id":"ac1","text":"a.dart exists","check":{"type":"file_exists","path":"a.dart"}}]}'}


def test_planner_non_json_retries_once_with_repair(monkeypatch):
    calls = _stub_sequence(monkeypatch, [{"ok": True, "content": "sorry"}, GOOD])
    plan = asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))
    assert plan["files_to_change"] == ["a.dart"]
    assert len(calls) == 2
    assert "JSON" in str(calls[1])


def test_planner_action_task_zero_files_retries_not_read_only(monkeypatch):
    empty = {"ok": True, "content": '{"title":"Report","files_to_change":[],"bullets":["look"],"estimated_time":"?","acceptance_criteria":[{"id":"ac1","text":"a.dart exists","check":{"type":"file_exists","path":"a.dart"}}]}'}
    calls = _stub_sequence(monkeypatch, [empty, GOOD])
    plan = asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))
    assert plan["files_to_change"] == ["a.dart"]
    assert len(calls) == 2


def test_planner_still_fails_clearly_after_one_retry(monkeypatch):
    calls = _stub_sequence(monkeypatch, [{"ok": True, "content": "sorry"}])
    with pytest.raises(RuntimeError, match="non-JSON|parse"):
        asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))
    assert len(calls) == 2


def test_hinglish_and_wiring_verbs_are_never_read_only():
    for text in ("SPG fix kro", "pin recovery wire karo?", "session refresh connect karo?", "reset button lagao"):
        assert detect_read_only_intent(text)[0] is False, text


def test_truncated_rewrite_needs_patch_fallback():
    current = "x" * 10000
    assert h.needs_patch_fallback(current, "x" * 1000) is True
    assert h.needs_patch_fallback(current, "x" * 9900) is False
    assert h.needs_patch_fallback("", "new") is False


def test_engine_wires_patch_fallback_on_truncation_and_timeout():
    with open("backend/services/loop_engine.py") as f:
        src = f.read()
    assert "needs_patch_fallback" in src
    assert "_try_hunk_patch(path, current, force=True)" in src
