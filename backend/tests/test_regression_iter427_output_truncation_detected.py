"""Iter 427 — a reply the model cut off at the output-token cap must be
reported as incomplete, not delivered as a finished answer.

Root cause (code-verified 2026-12-11): the chat path asks the model for
at most LLM_CHAT_MAX_TOKENS (4000) / LLM_CODE_MAX_TOKENS (3500) tokens.
When the model hits that cap the provider says so with
`finish_reason == "length"`, but no LLM client read that field, so the
orchestrator closed the turn as "success" and the user saw a reply that
simply stops mid-sentence with no hint and no Continue button.

Fix: every client records the provider's finish_reason in the per-request
provenance slot; `call_llm_with_meta` returns it; the orchestrator maps
"length" on a final answer to turn_state "partial" +
failure_mode "output_truncated" + continue_available, and the chat
router forwards that tag.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

FENCE = '```tool_call\n{"tool": "search_repo", "args": {"query": "x"}}\n```'


def _scripted(script):
    async def fake_llm(*args, **kwargs):
        item = script.pop(0) if script else ("(exhausted)", "stop")
        content, fr = item
        return {"content": content, "provider": "test", "ok": True,
                "fallback_chain": [], "finish_reason": fr}
    return fake_llm


# ── 1. state helpers ─────────────────────────────────────────────────

def test_state_normalises_and_resets_finish_reason():
    from services.llm import _state

    _state.reset_last_provider()
    assert _state.get_last_provider().get("finish_reason") is None
    _state._set_finish_reason("length")
    assert _state.get_last_provider()["finish_reason"] == "length"
    _state._set_finish_reason("MAX_TOKENS")  # Anthropic-style spelling
    assert _state.get_last_provider()["finish_reason"] == "length"
    _state._set_finish_reason("stop")
    assert _state.get_last_provider()["finish_reason"] == "stop"
    _state._set_finish_reason(None)  # missing field must not crash
    assert _state.get_last_provider()["finish_reason"] is None
    _state._set_finish_reason({"$ne": 1})  # junk type must not crash
    assert _state.get_last_provider()["finish_reason"] is None
    _state.reset_last_provider()
    assert _state.get_last_provider().get("finish_reason") is None


# ── 2. client parses the provider field ──────────────────────────────

class _Resp:
    def __init__(self, finish):
        self._finish = finish

    def raise_for_status(self):
        return None

    def json(self):
        ch = {"message": {"role": "assistant", "content": "partial text"}}
        if self._finish is not Ellipsis:
            ch["finish_reason"] = self._finish
        return {"choices": [ch], "usage": {}, "id": "g1"}


class _Client:
    def __init__(self, finish):
        self._finish = finish

    async def post(self, *a, **k):
        return _Resp(self._finish)


@pytest.mark.asyncio
@pytest.mark.parametrize("finish,expected", [
    ("length", "length"), ("stop", "stop"), (None, None), (Ellipsis, None),
])
async def test_openrouter_client_records_finish_reason(monkeypatch, finish, expected):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    import services.llm.openrouter_client as oc
    from services.llm import _state

    monkeypatch.setattr(oc, "get_shared_client", lambda *a, **k: _Client(finish))
    _state.reset_last_provider()
    out = await oc.call_openrouter_model(
        "deepseek/deepseek-chat", "sys", "hi", max_tokens=50)
    assert out == "partial text"
    assert _state.get_last_provider().get("finish_reason") == expected


# ── 3. the wrapper returns it, and never leaks a stale one ───────────

@pytest.mark.asyncio
async def test_call_llm_with_meta_returns_finish_reason(monkeypatch):
    import services.llm._meta as meta
    from services.llm import _state

    async def impl(system, user, **kw):
        _state._set_finish_reason("length")
        return {"ok": True, "content": "abc", "provider": "p"}

    monkeypatch.setattr(meta, "_call_llm_with_meta_impl", impl)
    out = await meta.call_llm_with_meta("s", "u")
    assert out["finish_reason"] == "length"


@pytest.mark.asyncio
async def test_stale_finish_reason_does_not_leak_into_next_call(monkeypatch):
    import services.llm._meta as meta
    from services.llm import _state

    _state._set_finish_reason("length")  # left over from an earlier call

    async def impl(system, user, **kw):  # this call never sets one
        return {"ok": True, "content": "abc", "provider": "p"}

    monkeypatch.setattr(meta, "_call_llm_with_meta_impl", impl)
    out = await meta.call_llm_with_meta("s", "u")
    assert out.get("finish_reason") is None


# ── 4. orchestrator mapping ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_length_on_final_answer_is_partial_output_truncated(monkeypatch):
    import services.orchestrator as orch

    monkeypatch.setattr(orch, "call_llm_with_meta",
                        _scripted([("The answer starts here and then", "length")]))
    r = await orch.chat_with_tools("explain x", jwt_token="dummy", max_iters=3)
    assert r["turn_state"] == "partial"
    assert r["continue_available"] is True
    assert r["failure_mode"] == "output_truncated"
    assert "The answer starts here" in r["content"]


@pytest.mark.asyncio
async def test_stop_is_still_success_without_failure_mode(monkeypatch):
    import services.orchestrator as orch

    monkeypatch.setattr(orch, "call_llm_with_meta",
                        _scripted([("A complete answer.", "stop")]))
    r = await orch.chat_with_tools("explain x", jwt_token="dummy", max_iters=3)
    assert r["turn_state"] == "success"
    assert "failure_mode" not in r


@pytest.mark.asyncio
async def test_missing_finish_reason_stays_success(monkeypatch):
    import services.orchestrator as orch

    async def fake(*a, **k):
        return {"content": "Done.", "provider": "t", "ok": True,
                "fallback_chain": []}

    monkeypatch.setattr(orch, "call_llm_with_meta", fake)
    r = await orch.chat_with_tools("explain x", jwt_token="dummy", max_iters=3)
    assert r["turn_state"] == "success"
    assert "failure_mode" not in r


@pytest.mark.asyncio
async def test_length_on_tool_round_does_not_taint_later_complete_answer(monkeypatch):
    import services.orchestrator as orch

    async def tool(name, args, ctx):
        return {"ok": True, "result": "found"}

    monkeypatch.setattr(orch, "invoke_local_tool", tool)
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted([
        (FENCE, "length"),  # cut after a (valid) tool call: next round runs
        ("Final complete answer.", "stop"),
    ]))
    r = await orch.chat_with_tools("find x", jwt_token="dummy", max_iters=4)
    assert r["turn_state"] == "success"
    assert "failure_mode" not in r


# ── 5. router forwards the tag without the contract flag ─────────────

def test_forward_allowlist_helper_is_tag_exact():
    from routers.chat.stream import _forwardable_failure_mode

    assert _forwardable_failure_mode({"failure_mode": "output_truncated"}) == "output_truncated"
    assert _forwardable_failure_mode({"failure_mode": "budget_exhausted"}) == "budget_exhausted"
    assert _forwardable_failure_mode({"failure_mode": "<script>"}) is None
    assert _forwardable_failure_mode({"failure_mode": {"$ne": 1}}) is None
    assert _forwardable_failure_mode({}) is None


# ── 6. QA round: shape, precedence, replaced content ─────────────────

def test_default_provenance_shape_is_unchanged():
    from services.llm import _state

    _state.reset_last_provider()
    assert _state.get_last_provider() == {
        "provider": "openrouter", "model": "", "is_emergency": False,
    }


@pytest.mark.asyncio
async def test_truncated_final_round_reports_output_truncated_not_budget(monkeypatch):
    import services.orchestrator as orch

    async def tool(name, args, ctx):
        return {"ok": False, "error": "404"}

    monkeypatch.setattr(orch, "invoke_local_tool", tool)
    fence = lambda q: '```tool_call\n{"tool": "search_repo", "args": {"query": "%s"}}\n```' % q
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted([
        (fence("a"), "stop"), (fence("b"), "stop"),
        ("Here is the answer that gets cut", "length"),
    ]))
    r = await orch.chat_with_tools("find x", jwt_token="dummy", max_iters=2)
    assert r["turn_state"] == "partial"
    assert r["failure_mode"] == "output_truncated"


def test_partial_state_fields_without_contract_flag():
    from routers.chat.misc import _partial_state_fields

    r = {"failure_mode": "output_truncated", "turn_state": "partial"}
    assert _partial_state_fields(r, None) == {
        "turn_state": "partial", "continue_available": True}
    assert _partial_state_fields(r, {"turn_state": "partial"}) == {}  # flag on: envelope wins
    assert _partial_state_fields({"turn_state": "partial"}, None) == {}  # no tag
    assert _partial_state_fields({"failure_mode": "x", "turn_state": "partial"}, None) == {}
    assert _partial_state_fields({"failure_mode": "output_truncated", "turn_state": "success"}, None) == {}
