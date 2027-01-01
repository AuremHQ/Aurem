"""TTFT, context cap, throughput number (2026-12-31).

1. TTFT: time to the FIRST delta is measured on the real stream path and
   written to the `real_llm_usage` ledger row (`ttft_ms`); a slow one logs
   its number. `summarize_ttft` gives per-model p50/p95/slow counts.
2. Context cap: an over-size assembled prompt is refused BEFORE the
   provider is called (0 spend), with a plain message, at the one door
   `ora_chat_v2.llm_client.stream_chat`.
3. Throughput: peak concurrent calls / users and tokens per second, from
   the ledger rows, via `GET /admin/llm-perf`.

`stream_chat` and the admin router are driven for real; only the provider
client and Mongo are faked.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import time
from types import SimpleNamespace

import pytest

from tests import test_phase2c_admin_analytics_router as _harness

AUTH = _harness.AUTH


def _p():
    return importlib.import_module("services.llm_perf")


# ─────────────────────────────── unit: context ───────────────────────────────
class TestContextCap:
    def test_small_prompt_passes(self):
        assert _p().check_prompt([{"role": "user", "content": "hi"}]) is None

    def test_over_limit_returns_numbers(self):
        out = _p().check_prompt("x" * 4_000, limit=500)
        assert out["limit"] == 500 and out["estimated_tokens"] >= 1000

    def test_exactly_at_limit_passes_one_over_fails(self):
        assert _p().check_prompt("x" * 400, limit=100) is None
        assert _p().check_prompt("x" * 404, limit=100) is not None

    @pytest.mark.parametrize("env", ["", "abc", "-5", "0", "nan", "1e99999"])
    def test_bad_env_falls_back_to_default(self, env, monkeypatch):
        monkeypatch.setenv("ORA_MAX_PROMPT_TOKENS", env)
        assert _p().max_prompt_tokens() == _p().DEFAULT_MAX_PROMPT_TOKENS

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("ORA_MAX_PROMPT_TOKENS", "1234")
        assert _p().max_prompt_tokens() == 1234

    @pytest.mark.parametrize("obj", [None, "", [], {}, 0])
    def test_empty_inputs_pass(self, obj):
        assert _p().check_prompt(obj) is None

    def test_unicode_and_huge_do_not_crash(self):
        assert _p().check_prompt("ਸਾਈਨਅਪ" * 10, limit=10**6) is None
        assert _p().check_prompt("y" * 2_000_000, limit=10) is not None

    def test_refusal_text_is_plain_with_numbers(self):
        t = _p().refusal_text({"estimated_tokens": 90_000, "limit": 60_000})
        assert "90,000" in t and "60,000" in t
        for leak in ("Traceback", "{", "context_too_large"):
            assert leak not in t


# ─────────────────────────────── unit: TTFT ──────────────────────────────────
class TestTtftSummary:
    def test_empty_is_none_not_zero(self):
        s = _p().summarize_ttft([])
        assert s["overall"] == {"n": 0, "p50_ms": None, "p95_ms": None, "slow": 0}
        assert s["by_model"] == {}

    def test_percentiles_and_slow_count(self):
        rows = [{"model": "m1", "ttft_ms": v} for v in (100, 200, 300, 400, 9000)]
        s = _p().summarize_ttft(rows, slow_ms=5000)
        assert s["by_model"]["m1"]["n"] == 5
        assert s["by_model"]["m1"]["p50_ms"] == 300
        assert s["by_model"]["m1"]["p95_ms"] == 9000
        assert s["by_model"]["m1"]["slow"] == 1
        assert s["overall"]["slow"] == 1

    @pytest.mark.parametrize("bad", [None, "x", -1, float("nan"), float("inf"), True])
    def test_bad_values_are_ignored_not_counted(self, bad):
        s = _p().summarize_ttft([{"model": "m", "ttft_ms": bad},
                                 {"model": "m", "ttft_ms": 50}])
        assert s["by_model"]["m"]["n"] == 1

    def test_rows_without_ttft_are_not_in_n(self):
        s = _p().summarize_ttft([{"model": "m", "latency_ms": 900}])
        assert s["overall"]["n"] == 0

    def test_non_dict_rows_and_missing_model(self):
        s = _p().summarize_ttft([None, 5, {"ttft_ms": 10}])
        assert s["overall"]["n"] == 1 and "unknown" in s["by_model"]


# ───────────────────────────── unit: throughput ──────────────────────────────
def _call(start, dur, user, toks=100):
    return {"ts": start + dur, "latency_ms": dur * 1000.0, "user_id": user,
            "total_tokens": toks, "status": "ok"}


class TestThroughput:
    def test_empty(self):
        t = _p().throughput([])
        assert t["calls"] == 0 and t["peak_concurrent_calls"] == 0
        assert t["tokens_per_sec_avg"] is None

    def test_three_overlapping_calls_peak_three_two_users(self):
        rows = [_call(0, 10, "a"), _call(2, 10, "b"), _call(4, 10, "a")]
        t = _p().throughput(rows)
        assert t["peak_concurrent_calls"] == 3
        assert t["peak_concurrent_users"] == 2

    def test_sequential_calls_peak_one(self):
        rows = [_call(0, 1, "a"), _call(5, 1, "b"), _call(10, 1, "c")]
        t = _p().throughput(rows)
        assert t["peak_concurrent_calls"] == 1 and t["peak_concurrent_users"] == 1

    def test_tokens_per_second(self):
        rows = [_call(0, 10, "a", 600), _call(0, 10, "b", 400)]
        t = _p().throughput(rows)
        assert t["tokens_total"] == 1000
        assert t["tokens_per_sec_avg"] == pytest.approx(100.0)

    @pytest.mark.parametrize("bad", [
        {"ts": None, "latency_ms": 5}, {"ts": 5, "latency_ms": None},
        {"ts": 5, "latency_ms": -3}, {"ts": float("nan"), "latency_ms": 1},
        {"ts": 5, "latency_ms": float("inf")}, "x", None, 5])
    def test_bad_rows_skipped(self, bad):
        t = _p().throughput([bad, _call(0, 2, "a")])
        assert t["calls"] == 1

    def test_anonymous_and_missing_users_count_as_one_bucket(self):
        rows = [_call(0, 5, None), _call(1, 5, "")]
        assert _p().throughput(rows)["peak_concurrent_users"] == 1

    def test_duplicates_count_each_call(self):
        r = _call(0, 5, "a")
        assert _p().throughput([r, dict(r)])["peak_concurrent_calls"] == 2

    def test_huge_input_is_bounded(self):
        rows = [_call(i, 1, f"u{i % 50}") for i in range(20_000)]
        assert _p().throughput(rows)["calls"] == 20_000


# ─────────────── integration: real stream_chat, fake provider ────────────────
class _Chunk:
    def __init__(self, content=None, usage=None, finish=None):
        delta = SimpleNamespace(content=content, tool_calls=None)
        self.choices = [SimpleNamespace(delta=delta, finish_reason=finish)]
        self.usage = usage


class _Usage:
    prompt_tokens, completion_tokens = 11, 7
    prompt_tokens_details = None


def _provider(first_delay: float, calls: list):
    async def _create(**kw):
        calls.append(kw)

        async def _gen():
            await asyncio.sleep(first_delay)
            yield _Chunk("Hel")
            yield _Chunk("lo")
            yield _Chunk(None, usage=_Usage(), finish="stop")
        return _gen()
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))


@pytest.fixture
def stream_env(monkeypatch):
    from services.ora_chat_v2 import llm_client as lc
    calls: list = []
    ledger: list = []
    state = {"delay": 0.0}

    async def _resolve(db, role):
        return {"model": "test/model", "label": "t", "source": "test",
                "base_url": "https://x.test/v1", "api_key": "k"}

    async def _log_real_usage(model, usage, **kw):
        ledger.append({"model": model, "usage": usage, **kw})

    monkeypatch.setattr(lc, "is_mock", lambda: False)
    monkeypatch.setattr(lc, "_resolve", _resolve)
    monkeypatch.setattr(lc, "get_shared_openai_client", lambda **k: _provider(state["delay"], calls), raising=False)
    import services.llm._http as http
    monkeypatch.setattr(http, "get_shared_openai_client", lambda **k: _provider(state["delay"], calls))
    import services.loop_token_ledger as led
    monkeypatch.setattr(led, "log_real_usage", _log_real_usage)
    return SimpleNamespace(lc=lc, calls=calls, ledger=ledger, state=state)


async def _drain(lc, messages):
    return [e async for e in lc.stream_chat(messages=messages)]


class TestTtftOnRealStream:
    async def test_ttft_is_recorded_and_less_than_total_latency(self, stream_env):
        stream_env.state["delay"] = 0.08
        evts = await _drain(stream_env.lc, [{"role": "user", "content": "hi"}])
        assert evts[-1]["type"] == "done"
        row = stream_env.ledger[-1]
        assert row["ttft_ms"] is not None and row["ttft_ms"] >= 70
        assert row["ttft_ms"] <= row["latency_ms"]

    async def test_slow_ttft_logs_its_number(self, stream_env, monkeypatch, caplog):
        monkeypatch.setenv("LLM_SLOW_TTFT_MS", "10")
        stream_env.state["delay"] = 0.05
        caplog.set_level(logging.WARNING)
        await _drain(stream_env.lc, [{"role": "user", "content": "hi"}])
        msgs = [r.getMessage() for r in caplog.records if "slow_ttft" in r.getMessage()]
        assert msgs and "ttft_ms=" in msgs[0] and "test/model" in msgs[0]

    async def test_fast_ttft_does_not_warn(self, stream_env, monkeypatch, caplog):
        monkeypatch.setenv("LLM_SLOW_TTFT_MS", "60000")
        caplog.set_level(logging.WARNING)
        await _drain(stream_env.lc, [{"role": "user", "content": "hi"}])
        assert not [r for r in caplog.records if "slow_ttft" in r.getMessage()]

    async def test_ttft_is_not_invented_when_no_delta(self, stream_env):
        async def _create(**kw):
            async def _gen():
                yield _Chunk(None, usage=_Usage(), finish="stop")
            return _gen()
        stream_env.lc  # noqa: B018
        import services.llm._http as http
        http_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_create)))
        import pytest as _pt
        mp = _pt.MonkeyPatch()
        mp.setattr(http, "get_shared_openai_client", lambda **k: http_client)
        try:
            await _drain(stream_env.lc, [{"role": "user", "content": "hi"}])
        finally:
            mp.undo()
        assert stream_env.ledger[-1]["ttft_ms"] is None


class TestContextCapOnRealStream:
    async def test_giant_prompt_is_refused_before_the_provider(self, stream_env):
        big = [{"role": "user", "content": "word " * 200_000}]      # ~250k tokens
        evts = await _drain(stream_env.lc, big)
        assert stream_env.calls == [], "provider was called"
        assert stream_env.ledger == [], "a ledger/spend row was written"
        errs = [e for e in evts if e["type"] == "error"]
        assert len(errs) == 1 and errs[0]["error"] == "context_too_large"
        assert "Traceback" not in errs[0]["detail"] and "{" not in errs[0]["detail"]
        assert errs[0]["estimated_tokens"] > errs[0]["limit"]
        assert not any(e["type"] in ("delta", "done") for e in evts)

    async def test_normal_prompt_still_runs(self, stream_env):
        evts = await _drain(stream_env.lc, [{"role": "user", "content": "hi"}])
        assert len(stream_env.calls) == 1 and evts[-1]["type"] == "done"

    async def test_limit_env_is_honoured(self, stream_env, monkeypatch):
        monkeypatch.setenv("ORA_MAX_PROMPT_TOKENS", "10")
        evts = await _drain(stream_env.lc, [{"role": "user", "content": "x" * 400}])
        assert stream_env.calls == []
        assert evts[-1]["type"] == "error"

    async def test_20_oversize_prompts_all_rejected_0_reach_provider(self, stream_env):
        rejected = 0
        for i in range(20):
            evts = await _drain(stream_env.lc,
                                [{"role": "user", "content": f"{i} " + "z" * 300_000}])
            rejected += any(e.get("error") == "context_too_large" for e in evts)
        assert rejected == 20 and stream_env.calls == []


# ─────────────────────── integration: /admin/llm-perf ────────────────────────
@pytest.fixture
def fake_db():
    return _harness._FakeDB()


@pytest.fixture
def client(fake_db):
    yield from _harness.client.__wrapped__(fake_db)


def _ledger_row(start, dur, user, ttft, toks=100, model="m1"):
    return {"ts": start + dur, "created_at": start + dur, "latency_ms": dur * 1000.0,
            "user_id": user, "total_tokens": toks, "model": model,
            "ttft_ms": ttft, "status": "ok"}


class TestLlmPerfEndpoint:
    URL = "/api/aurem-dev/admin/llm-perf"

    def test_requires_auth(self, client):
        assert client.get(self.URL).status_code in (401, 403)

    def test_empty_ledger_is_not_measured(self, client):
        r = client.get(self.URL, headers=AUTH)
        assert r.status_code == 200
        b = r.json()
        assert b["ttft"]["overall"]["p50_ms"] is None
        assert b["throughput"]["peak_concurrent_calls"] == 0

    def test_numbers_from_ledger_rows(self, client, fake_db):
        now = time.time() - 60
        for i, u in enumerate(("a", "b", "c")):
            fake_db.real_llm_usage.rows.append(_ledger_row(now + i, 10, u, 200 + i * 100))
        r = client.get(self.URL, headers=AUTH)
        b = r.json()
        assert b["throughput"]["peak_concurrent_calls"] == 3
        assert b["throughput"]["peak_concurrent_users"] == 3
        assert b["ttft"]["by_model"]["m1"]["n"] == 3
        assert b["window_hours"] == 24

    def test_no_prompt_text_or_user_ids_leak(self, client, fake_db):
        fake_db.real_llm_usage.rows.append(_ledger_row(time.time() - 30, 5, "secret-user-42", 100))
        assert "secret-user-42" not in client.get(self.URL, headers=AUTH).text

    @pytest.mark.parametrize("hours", ["abc", "-1", "0", "999999"])
    def test_bad_hours_is_clamped_not_500(self, client, hours):
        r = client.get(self.URL, headers=AUTH, params={"hours": hours})
        assert r.status_code in (200, 422)


def test_regression_iter2026_llm_perf_cc_under_bloat_limit():
    """#522 merged with throughput CC=22 / summarize_ttft CC=12 and the
    new-file bloat guard (limit 10) failed. Measure with the same radon the
    CI guard uses, so the limit cannot silently creep back."""
    from pathlib import Path

    from radon.complexity import cc_visit

    from services import llm_perf

    blocks = cc_visit(Path(llm_perf.__file__).read_text(encoding="utf-8"))
    assert blocks, "radon found no functions; the check would be vacuous"
    worst = max(blocks, key=lambda b: b.complexity)
    assert worst.complexity <= 10, f"{worst.name} CC={worst.complexity}"
