"""Wrong tool arguments — the "0 dropped" proof (2026-12-31).

#512 made `execute_tool` reject a bad call loudly instead of trimming it.
The numbers asked for:

  * 20 invalid calls  -> 20 rejected, 0 tool runs, rejection in the log,
                         no argument VALUE in the log
  * every schema arg of every tool (all 20) reaches the tool: 0 dropped

Real `execute_tool`; only the tool bodies are replaced by a recorder so we
can see exactly what would have run.
"""
from __future__ import annotations

import logging

import pytest

from services.ora_chat_v2 import tools

SENTINEL = "VALUE-MUST-NOT-BE-LOGGED-7f3a"
_DAYS_TOOLS = {"get_alerts", "get_funnel_stats", "get_recent_loop_failures"}


@pytest.fixture
def ran(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def _mk(name):
        async def _rec(db, **kw):
            calls.append((name, kw))
            return {"ok": True}
        return _rec

    for n in list(tools._DISPATCH):
        monkeypatch.setitem(tools._DISPATCH, n, _mk(n))
    return calls


def _value_for(spec: dict):
    t = spec.get("type")
    if t == "array":
        return [_value_for(spec.get("items") or {})]
    return {"string": "x", "integer": 3, "number": 1.5, "boolean": True,
            "object": {}}.get(t, "x")


def _wrong_value_for(spec: dict):
    t = spec.get("type")
    return {"string": 123, "integer": "three", "number": "n", "boolean": "yes",
            "array": "notalist", "object": "notadict"}.get(t, 123)


def _tools_with_props():
    return [n for n, p in tools._SCHEMA_BY_NAME.items() if p.get("properties")]


def _invalid_calls() -> list[tuple[str, object]]:
    out: list[tuple[str, object]] = []
    for n in tools._KNOWN_TOOLS:
        out.append((n, {"definitely_not_an_arg": SENTINEL}))            # unknown arg
    for n, p in tools._SCHEMA_BY_NAME.items():
        for req in p.get("required", []):
            out.append((n, {}))                                          # missing required
            break
    for n, p in tools._SCHEMA_BY_NAME.items():
        for k, spec in (p.get("properties") or {}).items():
            if (n, k) in tools._SELF_VALIDATED:
                continue
            ok = {r: _value_for(p["properties"][r]) for r in p.get("required", [])}
            out.append((n, {**ok, k: _wrong_value_for(spec)}))
            break
    out.append((next(iter(tools._KNOWN_TOOLS)), SENTINEL))               # args not an object
    out.append((next(iter(tools._KNOWN_TOOLS)), [SENTINEL]))
    return out


def test_there_are_at_least_20_distinct_invalid_calls():
    assert len(_invalid_calls()) >= 20


async def test_invalid_calls_all_rejected_none_run_and_logged(ran, caplog):
    caplog.set_level(logging.WARNING, logger="services.ora_chat_v2.tools")
    rejected = 0
    for name, args in _invalid_calls():
        out = await tools.execute_tool(None, name, args, user_id="u1")
        assert out.get("error") == "invalid_tool_args", (name, args, out)
        assert out["problems"], out
        rejected += 1
    assert rejected >= 20
    assert ran == [], f"tool ran on invalid args: {ran[:3]}"
    logged = [r for r in caplog.records if "invalid_tool_args" in r.getMessage()]
    assert len(logged) == rejected, "every rejection must be in the log"
    assert all(SENTINEL not in r.getMessage() for r in caplog.records), \
        "an argument value leaked into the log"


async def test_rejection_does_not_advance_work(ran):
    """A rejected call returns an error dict the model can read; nothing runs,
    and a corrected retry then runs normally (reject -> fix -> proceed)."""
    bad = await tools.execute_tool(None, "read_source_file", {"pathh": "a.py"}, user_id="u")
    assert bad["error"] == "invalid_tool_args" and ran == []
    good = await tools.execute_tool(None, "read_source_file", {"path": "a.py"}, user_id="u")
    assert good == {"ok": True}
    assert [n for n, _ in ran] == ["read_source_file"]


@pytest.mark.parametrize("name", _tools_with_props())
async def test_every_schema_arg_reaches_the_tool_0_dropped(ran, name):
    props = tools._SCHEMA_BY_NAME[name]["properties"]
    args = {k: _value_for(s) for k, s in props.items()}
    out = await tools.execute_tool(None, name, args, user_id="u1", local_ctx=None)
    assert out == {"ok": True}, out
    assert len(ran) == 1
    got = ran[0][1]
    dropped = sorted(set(args) - set(got))
    assert dropped == [], f"{name}: schema args silently dropped: {dropped}"
    for k, v in args.items():
        assert got[k] == v, (name, k)
