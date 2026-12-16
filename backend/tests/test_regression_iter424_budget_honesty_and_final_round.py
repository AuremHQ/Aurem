"""Iter 424 — a turn that ran out of budget must say so, and must still
get one real chance to answer.

Live repro 2026-12-10 (auremcto.com, AuremHQ/Aurem@main), three plain
read-only prompts, none of which completed:

* "Read frontend/package.json and tell me which version of vite is
  listed" — the file was read in full, the model then kept requesting
  other files, the iteration budget ran out, and the UI showed a
  30-line "partial view" labelled "Response delivered".

Root causes (code, not guesses):

1. `_chat_with_tools_finalize_output` (the max-iterations exit) started
   from turn_state "success", so a turn that never produced an answer
   was labelled "Response delivered".
2. The "FINAL ANSWER ROUND" is only an instruction in the system prompt.
   When the model ignores it and emits tool calls anyway, those calls
   are executed and the turn closes on a canned summary — the model
   never gets a round in which it can only answer.
3. The iteration budget was set by the client (`max_tool_iters`, the
   UI sends 2) clamped to 3/4 on the server.

Fix: (1) budget exhaustion is `partial` + failure_mode
"budget_exhausted"; (2) one extra answer-only round whose tool calls are
discarded, never executed; (3) a server-side budget profile that the
client value cannot raise or lower.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

FENCE = '```tool_call\n{{"tool": "search_repo", "args": {{"query": "{q}"}}}}\n```'


def _scripted_llm(script, systems):
    async def fake_llm(*args, **kwargs):
        systems.append(args[0] if args else kwargs.get("system", ""))
        content = script.pop(0) if script else "(script exhausted)"
        return {"content": content, "provider": "test", "ok": True,
                "fallback_chain": []}
    return fake_llm


def _failing_tool(counter):
    # A failing tool = no progress, so the plan-extension (which only
    # grants more rounds to a turn that is succeeding) never applies and
    # the turn really does reach its budget.
    async def tool(name, args, ctx):
        counter.append(name)
        return {"ok": False, "error": "GitHub search failed: 404"}
    return tool


# ── 1. honest end-state ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_budget_exhausted_is_never_marked_success(monkeypatch):
    import services.orchestrator as orch

    calls: list = []
    systems: list = []
    script = [FENCE.format(q="a"), FENCE.format(q="b"), FENCE.format(q="c")]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, systems))
    monkeypatch.setattr(orch, "invoke_local_tool", _failing_tool(calls))

    result = await orch.chat_with_tools(
        "find the config", jwt_token="dummy", max_iters=2,
    )

    assert result["turn_state"] == "partial", result.get("turn_state")
    assert result["continue_available"] is True
    assert result["failure_mode"] == "budget_exhausted"


@pytest.mark.asyncio
async def test_per_turn_clock_budget_also_reports_budget_exhausted(monkeypatch):
    import services.orchestrator as orch

    monkeypatch.setenv("ORCH_PER_TURN_BUDGET_S", "0.001")
    calls: list = []
    systems: list = []
    script = [FENCE.format(q="a"), FENCE.format(q="b")]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, systems))
    monkeypatch.setattr(orch, "invoke_local_tool", _failing_tool(calls))

    result = await orch.chat_with_tools(
        "find the config", jwt_token="dummy", max_iters=6,
    )

    assert result.get("per_turn_budget_hit") is True
    assert result["turn_state"] == "partial"
    assert result["failure_mode"] == "budget_exhausted"


# ── 2. answer-only final round ───────────────────────────────────────

@pytest.mark.asyncio
async def test_final_round_forces_a_real_answer_instead_of_a_canned_summary(monkeypatch):
    import services.orchestrator as orch

    calls: list = []
    systems: list = []
    script = [
        FENCE.format(q="vite"),          # round 1: gathers
        FENCE.format(q="vite version"),  # round 2 = last budgeted: ignores the
                                         #   "answer now" instruction
        "vite is listed as ^5.4.0 in devDependencies.",   # answer-only round
    ]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, systems))
    monkeypatch.setattr(orch, "invoke_local_tool", _failing_tool(calls))

    result = await orch.chat_with_tools(
        "which vite version is listed?", jwt_token="dummy", max_iters=2,
    )

    assert "^5.4.0" in result["content"]
    assert result["turn_state"] == "success"
    assert not result.get("failure_mode")
    assert "FINAL ANSWER ROUND" in systems[-1]


@pytest.mark.asyncio
async def test_answer_only_round_never_executes_tool_calls(monkeypatch):
    import services.orchestrator as orch

    calls: list = []
    systems: list = []
    script = [
        FENCE.format(q="one"),
        FENCE.format(q="two"),
        FENCE.format(q="three"),   # the answer-only round STILL asks for a tool
    ]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, systems))
    monkeypatch.setattr(orch, "invoke_local_tool", _failing_tool(calls))

    result = await orch.chat_with_tools(
        "find the config", jwt_token="dummy", max_iters=2,
    )

    assert calls == ["search_repo", "search_repo"], calls   # 2 budgeted, not 3
    assert result["tool_calls_run"] == 2
    assert result["turn_state"] == "partial"                 # still honest
    assert "```tool_call" not in result["content"]           # no raw fence leaks


@pytest.mark.asyncio
async def test_answer_with_a_trailing_tool_call_does_not_run_the_tool(monkeypatch):
    """The answer-only round returns prose AND a tool fence: the prose is
    the answer, the fence must not be executed (and must not leak)."""
    import services.orchestrator as orch

    calls: list = []
    systems: list = []
    script = [
        FENCE.format(q="one"),
        FENCE.format(q="two"),
        "vite is listed as ^5.4.0.\n" + FENCE.format(q="three"),
    ]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, systems))
    monkeypatch.setattr(orch, "invoke_local_tool", _failing_tool(calls))

    result = await orch.chat_with_tools(
        "which vite version is listed?", jwt_token="dummy", max_iters=2,
    )

    assert calls == ["search_repo", "search_repo"], calls
    assert result["tool_calls_run"] == 2
    assert "^5.4.0" in result["content"]
    assert "```tool_call" not in result["content"]
    assert result["turn_state"] == "success"


@pytest.mark.asyncio
async def test_a_turn_that_answers_in_budget_is_unchanged(monkeypatch):
    import services.orchestrator as orch

    calls: list = []
    systems: list = []
    script = [FENCE.format(q="vite"), "vite is ^5.4.0."]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, systems))
    monkeypatch.setattr(orch, "invoke_local_tool", _failing_tool(calls))

    result = await orch.chat_with_tools(
        "which vite version?", jwt_token="dummy", max_iters=4,
    )

    assert result["turn_state"] == "success"
    assert result["iterations"] == 2
    assert not result.get("failure_mode")


# ── 3. server-side budget profile ────────────────────────────────────

def test_iteration_budget_defaults_per_tier(monkeypatch):
    from services.turn_budget import iteration_budget

    for k in ("TURN_ITERS_QUERY", "TURN_ITERS_AGENTIC"):
        monkeypatch.delenv(k, raising=False)
    assert iteration_budget("query") == 5
    assert iteration_budget("agentic") == 8
    # anything else (clarify, casual-fallback, unknown, None) = full pipeline
    for tier in ("clarify", "casual", "bogus", None, ""):
        assert iteration_budget(tier) == 8


@pytest.mark.parametrize("raw,expected", [
    ("7", 7), ("99", 12), ("0", 1), ("-3", 1), ("abc", 5), ("", 5), (" 6 ", 6),
])
def test_iteration_budget_env_is_clamped_and_garbage_safe(monkeypatch, raw, expected):
    from services.turn_budget import iteration_budget

    monkeypatch.setenv("TURN_ITERS_QUERY", raw)
    assert iteration_budget("query") == expected


# ── 4. wiring: the real /chat/stream route uses the profile ──────────

def _stream_capture(monkeypatch, *, tier, client_iters, result_extra=None, with_body=False):
    import routers.chat as chat_mod
    from tests._stream_golden_harness import (
        TestClient,
        _council_result,
        _empty_str_coro,
        app,
        install_common_mocks,
        make_fake_resolve_pre_llm,
        post_stream,
    )

    install_common_mocks(monkeypatch)
    monkeypatch.setattr(chat_mod.stream, "classify_intent", lambda *a, **k: "A")
    monkeypatch.setattr(chat_mod.worker, "classify_intent", lambda *a, **k: "A")
    monkeypatch.setattr("services.ora_council_retriever.get_council_few_shot",
                        lambda *a, **k: _council_result())
    monkeypatch.setattr(chat_mod.stream, "get_repo_context",
                        lambda *a, **k: _empty_str_coro())
    monkeypatch.setattr("routers.chat_pre_llm.resolve_pre_llm",
                        make_fake_resolve_pre_llm(tier=tier, mode="A"))
    monkeypatch.setattr("services.response_confidence.response_seems_mismatched",
                        lambda *a, **k: False)
    seen: dict = {}

    async def fake_cwt(**kwargs):
        seen.update(kwargs)
        return {"content": "ok", "provider": "t", "tool_calls": [],
                "tool_invocations": [], "tool_calls_run": 0, "messages": [],
                **(result_extra or {})}

    monkeypatch.setattr(chat_mod.worker, "chat_with_tools", fake_cwt)
    body = post_stream(TestClient(app), "explain how the retry queue works",
                       max_tool_iters=client_iters)
    return (seen, body) if with_body else seen


@pytest.mark.parametrize("tier", ["query", "agentic"])
@pytest.mark.parametrize("client_iters", [0, 2, 12])
def test_stream_route_budget_comes_from_the_server_profile(monkeypatch, tier, client_iters):
    from services.turn_budget import iteration_budget

    seen = _stream_capture(monkeypatch, tier=tier, client_iters=client_iters)
    assert seen["max_iters"] == iteration_budget(tier)


# ── 5. the honest end-state must REACH the client (QA finding H1) ────
# INTERACTION_CONTRACT_V1 is OFF by default, so the stream's done frame
# must carry failure_mode itself, not only via the contract envelope.

def _done_frame(body):
    from tests._stream_golden_harness import parse_events
    done = [e for e in parse_events(body) if "turn_state" in e]
    assert done, "no done frame in the SSE body"
    return done[-1]


def test_stream_done_frame_carries_budget_exhausted_without_the_contract_flag(monkeypatch):
    monkeypatch.delenv("INTERACTION_CONTRACT_V1", raising=False)
    _, body = _stream_capture(
        monkeypatch, tier="agentic", client_iters=2, with_body=True,
        result_extra={"turn_state": "partial", "continue_available": True,
                      "failure_mode": "budget_exhausted", "max_iters_hit": True},
    )
    done = _done_frame(body)
    assert done["turn_state"] == "partial"
    assert done["failure_mode"] == "budget_exhausted"


def test_stream_done_frame_has_no_failure_mode_on_a_normal_turn(monkeypatch):
    monkeypatch.delenv("INTERACTION_CONTRACT_V1", raising=False)
    _, body = _stream_capture(monkeypatch, tier="agentic", client_iters=2,
                              with_body=True)
    assert _done_frame(body)["failure_mode"] is None


def test_stream_done_frame_does_not_echo_arbitrary_failure_modes(monkeypatch):
    # Only the known budget tag is forwarded; nothing else is echoed
    # to the client from the orchestrator's result dict.
    monkeypatch.delenv("INTERACTION_CONTRACT_V1", raising=False)
    _, body = _stream_capture(
        monkeypatch, tier="agentic", client_iters=2, with_body=True,
        result_extra={"failure_mode": "internal_secret_detail"},
    )
    assert _done_frame(body)["failure_mode"] is None


# ── 6. forced round that only announces intent is still tagged ───────

@pytest.mark.asyncio
async def test_forced_round_with_intent_only_text_is_tagged_budget_exhausted(monkeypatch):
    import services.orchestrator as orch

    calls: list = []
    systems: list = []
    script = [
        FENCE.format(q="a"),
        FENCE.format(q="b"),
        "Let me look into the repo structure next.",   # intent-only, not an answer
    ]
    monkeypatch.setattr(orch, "call_llm_with_meta", _scripted_llm(script, systems))
    monkeypatch.setattr(orch, "invoke_local_tool", _failing_tool(calls))

    result = await orch.chat_with_tools(
        "which vite version is listed?", jwt_token="dummy", max_iters=2,
    )
    assert result["turn_state"] == "partial"
    assert result.get("failure_mode") == "budget_exhausted"
