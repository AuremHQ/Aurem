"""ORA speed plan, Phase 3: total fallback deadline + per-model breaker.

Flag LLM_FALLBACK_DEADLINE (default OFF). OFF = the old serial chain,
untouched. ON = a total time budget for the whole chain, models that keep
failing are skipped (kept as standby), never more than the budget."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from services.llm import fallback_policy as fp


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def run(c):
    return asyncio.run(c)


# ── flag + config ───────────────────────────────────────────────────
def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("LLM_FALLBACK_DEADLINE", raising=False)
    assert fp.is_enabled() is False


@pytest.mark.parametrize("v,exp", [("1", True), ("true", True), ("0", False), ("", False), ("x", False)])
def test_flag_parsing(monkeypatch, v, exp):
    monkeypatch.setenv("LLM_FALLBACK_DEADLINE", v)
    assert fp.is_enabled() is exp


@pytest.mark.parametrize("raw,exp", [(None, 40.0), ("25", 25.0), ("abc", 40.0), ("-5", 40.0),
                                     ("0", 40.0), ("99999", 120.0), ("nan", 40.0)])
def test_total_budget_parsing_is_bounded(monkeypatch, raw, exp):
    if raw is None:
        monkeypatch.delenv("LLM_FALLBACK_TOTAL_S", raising=False)
    else:
        monkeypatch.setenv("LLM_FALLBACK_TOTAL_S", raw)
    assert fp.total_budget_s() == exp


# ── deadline ────────────────────────────────────────────────────────
def test_deadline_counts_down_and_expires():
    c = Clock()
    d = fp.Deadline(40, clock=c)
    assert d.remaining() == 40 and not d.expired()
    c.t += 39.9
    assert not d.expired()
    c.t += 0.2
    assert d.expired() and d.remaining() == 0


def test_call_timeout_is_min_of_default_and_remaining_with_floor():
    c = Clock()
    d = fp.Deadline(40, clock=c)
    assert d.call_timeout(25) == 25
    c.t += 30
    assert d.call_timeout(25) == 10
    c.t += 9
    assert d.call_timeout(25) == fp.MIN_CALL_TIMEOUT_S      # never a useless 1s call
    c.t += 5
    assert d.call_timeout(25) == fp.MIN_CALL_TIMEOUT_S


# ── breaker ─────────────────────────────────────────────────────────
def test_breaker_opens_after_threshold_consecutive_failures():
    c = Clock()
    b = fp.ModelBreaker(threshold=3, cooldown_s=60, clock=c)
    for _ in range(2):
        b.record_fail("m")
    assert b.allow("m")
    b.record_fail("m")
    assert not b.allow("m") and b.state("m") == "open"


def test_success_resets_the_failure_streak():
    b = fp.ModelBreaker(threshold=3, cooldown_s=60, clock=Clock())
    b.record_fail("m"); b.record_fail("m"); b.record_ok("m"); b.record_fail("m"); b.record_fail("m")
    assert b.allow("m")


def test_half_open_allows_exactly_one_probe_then_decides():
    c = Clock()
    b = fp.ModelBreaker(threshold=1, cooldown_s=60, clock=c)
    b.record_fail("m")
    assert not b.allow("m")
    c.t += 61
    assert b.allow("m") is True            # the probe
    assert b.allow("m") is False           # nobody else while it is in flight
    b.record_fail("m")
    assert b.state("m") == "open" and not b.allow("m")
    c.t += 61
    assert b.allow("m")
    b.record_ok("m")
    assert b.state("m") == "closed" and b.allow("m")


def test_models_are_independent_and_unknown_is_closed():
    b = fp.ModelBreaker(threshold=1, cooldown_s=60, clock=Clock())
    b.record_fail("a")
    assert not b.allow("a") and b.allow("b") and b.state("zzz") == "closed"


def test_breaker_memory_is_bounded():
    b = fp.ModelBreaker(threshold=1, cooldown_s=60, clock=Clock())
    for i in range(5000):
        b.record_fail(f"m{i}")
    assert len(b._m) <= fp.MAX_TRACKED_MODELS


def test_unhashable_or_empty_model_names_are_ignored():
    b = fp.ModelBreaker(threshold=1, cooldown_s=60, clock=Clock())
    b.record_fail("")
    b.record_fail(None)  # type: ignore[arg-type]
    assert b.allow("") and b.allow(None)  # type: ignore[arg-type]


# ── ordering: open models become standby, never dropped ─────────────
def test_order_moves_open_models_to_the_back_but_keeps_them():
    b = fp.ModelBreaker(threshold=1, cooldown_s=60, clock=Clock())
    b.record_fail("p")
    assert fp.order_candidates(["p", "f1", "f2"], b) == ["f1", "f2", "p"]


def test_order_unchanged_when_all_healthy_or_all_open():
    b = fp.ModelBreaker(threshold=1, cooldown_s=60, clock=Clock())
    assert fp.order_candidates(["p", "f1"], b) == ["p", "f1"]
    b.record_fail("p"); b.record_fail("f1")
    assert fp.order_candidates(["p", "f1"], b) == ["p", "f1"]


def test_order_does_not_consume_the_half_open_probe():
    c = Clock()
    b = fp.ModelBreaker(threshold=1, cooldown_s=60, clock=c)
    b.record_fail("p")
    c.t += 61
    fp.order_candidates(["p", "f1"], b)
    assert b.allow("p") is True            # probe still available


# ── integration: call_openrouter_model through the real chain ───────
class _Resp:
    def __init__(self, status, text="ok"):
        self.status_code, self._text = status, text

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("boom", request=req,
                                        response=httpx.Response(self.status_code, request=req))

    def json(self):
        return {"choices": [{"message": {"content": self._text}, "finish_reason": "stop"}],
                "usage": {}}


class _Client:
    """Scripted HTTP edge: status per model; `cost_s` advances the fake clock."""
    def __init__(self, script, clock, cost_s=0.0):
        self.script, self.clock, self.cost_s = script, clock, cost_s
        self.calls, self.timeouts = [], []

    async def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(json["model"])
        self.timeouts.append(timeout)
        self.clock.t += self.cost_s
        return _Resp(self.script.get(json["model"], 200))


@pytest.fixture
def chain(monkeypatch):
    from services import llm as llm_pkg
    from services.llm import openrouter_client as oc
    c = Clock()
    monkeypatch.setattr(fp, "_clock", c)
    monkeypatch.setattr(fp, "BREAKER", fp.ModelBreaker(threshold=2, cooldown_s=60, clock=c))
    monkeypatch.setenv("OPENROUTER_API_KEY", "k-test")
    monkeypatch.setenv("OPENROUTER_FREE_MODELS", "f1,f2,f3,f4,f5")
    monkeypatch.setattr(llm_pkg, "_openrouter_key", lambda: "k-test")
    monkeypatch.setattr(llm_pkg, "_deepseek_direct_key", lambda: "")
    monkeypatch.setattr(llm_pkg, "_groq_key", lambda: "")

    def install(script, cost_s=0.0):
        cl = _Client(script, c, cost_s)
        monkeypatch.setattr(oc, "get_shared_client", lambda *_a, **_k: cl)
        return cl
    return oc, c, install


ALL_DOWN = {m: 503 for m in ["p", "f1", "f2", "f3", "f4", "f5"]}


def test_flag_off_walks_the_whole_chain_exactly_as_before(chain, monkeypatch):
    oc, _c, install = chain
    monkeypatch.delenv("LLM_FALLBACK_DEADLINE", raising=False)
    cl = install(ALL_DOWN, cost_s=25)
    assert run(oc.call_openrouter_model("p", "s", "u")) == ""
    assert cl.calls == ["p", "f1", "f2", "f3", "f4", "f5"]     # 150s of waiting
    assert all(t is None for t in cl.timeouts)                  # no per-call override


def test_flag_on_stops_at_the_total_deadline(chain, monkeypatch):
    oc, c, install = chain
    monkeypatch.setenv("LLM_FALLBACK_DEADLINE", "1")
    monkeypatch.setenv("LLM_FALLBACK_TOTAL_S", "40")
    cl = install(ALL_DOWN, cost_s=25)
    assert run(oc.call_openrouter_model("p", "s", "u")) == ""
    assert cl.calls == ["p", "f1"]                              # 50s, then stop
    assert c.t - 1000.0 <= 40 + 25                              # bounded
    assert cl.timeouts[1] == 15                                 # 2nd call only gets what is left


def test_flag_on_still_succeeds_on_a_later_candidate_inside_budget(chain, monkeypatch):
    oc, _c, install = chain
    monkeypatch.setenv("LLM_FALLBACK_DEADLINE", "1")
    cl = install({"p": 503, "f1": 429, "f2": 200}, cost_s=5)
    assert run(oc.call_openrouter_model("p", "s", "u")) == "ok"
    assert cl.calls == ["p", "f1", "f2"]


def test_flag_on_breaker_skips_a_dead_primary_next_time_but_keeps_standby(chain, monkeypatch):
    oc, c, install = chain
    monkeypatch.setenv("LLM_FALLBACK_DEADLINE", "1")
    cl = install({"p": 503, "f1": 200})
    run(oc.call_openrouter_model("p", "s", "u"))
    run(oc.call_openrouter_model("p", "s", "u"))               # p now has 2 failures -> open
    cl.calls.clear()
    assert run(oc.call_openrouter_model("p", "s", "u")) == "ok"
    assert cl.calls == ["f1"]                                   # p not even tried
    c.t += 61                                                   # cooldown over: probe it again
    cl.calls.clear()
    run(oc.call_openrouter_model("p", "s", "u"))
    assert cl.calls[0] == "p"


def test_flag_on_422_still_aborts_without_burning_more_models(chain, monkeypatch):
    oc, _c, install = chain
    monkeypatch.setenv("LLM_FALLBACK_DEADLINE", "1")
    cl = install({"p": 422})
    assert run(oc.call_openrouter_model("p", "s", "u")) == ""
    assert cl.calls == ["p"]
    assert fp.BREAKER.state("p") == "closed"                    # a bad prompt is not a sick model


def test_flag_on_success_closes_the_breaker(chain, monkeypatch):
    oc, _c, install = chain
    monkeypatch.setenv("LLM_FALLBACK_DEADLINE", "1")
    install({"p": 503})
    run(oc.call_openrouter_model("p", "s", "u"))
    install({})
    run(oc.call_openrouter_model("p", "s", "u"))
    assert fp.BREAKER.state("p") == "closed"
