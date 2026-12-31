"""Broken tool-call JSON: repair what is losslessly repairable, never run a
tool on guessed arguments, and let the model fix its own output.

2026-12-31 code read: ora_chat_v2/llm_client.py turned any tool-call JSON
that failed to parse into `{}` and the engine then EXECUTED the tool with
empty arguments (no repair, no message to the model, no retry).

Rules pinned here:
  * lossless repairs only (fences, prose around, trailing commas, python
    repr, a missing closing brace after a complete value);
  * nothing is ever invented inside a string (a cut-off file body is not
    "repaired" into a shorter file);
  * unrepairable -> the tool is NOT executed, the model gets a plain
    "send valid JSON again" tool result, the user never sees a raw error;
  * bounded: a model that never sends valid JSON still ends the turn.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from services.llm_json_repair import parse_tool_arguments
from services.ora_chat_v2 import engine, llm_client


# ── 1. the repair helper ───────────────────────────────────────────
@pytest.mark.parametrize("raw,expected", [
    ('{"url": "https://a.b"}', {"url": "https://a.b"}),
    ("", {}),
    ("   ", {}),
    ('```json\n{"path": "a.py"}\n```', {"path": "a.py"}),
    ('Sure! Here you go: {"path": "a.py"} done.', {"path": "a.py"}),
    ('{"path": "a.py", "lines": [1, 2,],}', {"path": "a.py", "lines": [1, 2]}),
    ("{'url': 'https://a.b', 'max': 3}", {"url": "https://a.b", "max": 3}),
    ('{"path": "a.py", "max": 3', {"path": "a.py", "max": 3}),
    ('{"q": "caf\u00e9 \u2603"}', {"q": "caf\u00e9 \u2603"}),
])
def test_repairable_inputs_become_the_intended_dict(raw, expected):
    args, err, _repaired = parse_tool_arguments(raw)
    assert err is None
    assert args == expected


def test_valid_json_is_reported_as_not_repaired():
    assert parse_tool_arguments('{"a": 1}') == ({"a": 1}, None, False)


def test_repaired_flag_is_true_when_something_was_fixed():
    assert parse_tool_arguments('{"a": 1,}')[2] is True


@pytest.mark.parametrize("raw", [
    '{"path": "a.py", "content": "def f():\\n    return',   # cut inside a string
    '{"path": "a.py", "content": "x',                       # cut inside a string
    "[1, 2, 3]",                                            # not an object
    '"just a string"',
    "not json at all",
    '{"a": }',
    "{'a': __import__('os').system('id')}",                 # code, not data
    None,
    123,
])
def test_unrepairable_inputs_report_an_error_and_never_guess(raw):
    args, err, _ = parse_tool_arguments(raw)
    assert args == {}
    assert isinstance(err, str) and err


def test_a_cut_off_string_is_never_closed_for_the_model():
    args, err, _ = parse_tool_arguments('{"path": "a.py", "content": "line1\\nline2')
    assert err and "content" not in args


def test_operator_style_keys_pass_through_unchanged_and_nothing_is_added():
    args, err, _ = parse_tool_arguments('{"name": {"$ne": null},}')
    assert err is None and args == {"name": {"$ne": None}}


def test_huge_input_is_linear_not_quadratic():
    raw = '{"content": "' + ("x" * 2_000_000)      # unterminated, 2 MB
    t0 = time.monotonic()
    _args, err, _ = parse_tool_arguments(raw)
    assert err and time.monotonic() - t0 < 2.0


def test_oversized_but_valid_json_is_refused_not_parsed():
    raw = '{"content": "' + ("x" * 2_100_000) + '"}'
    args, err, _ = parse_tool_arguments(raw)
    assert args == {} and err and "too large" in err


def test_error_text_never_contains_a_traceback_or_exception_class():
    _, err, _ = parse_tool_arguments("{'a': }")
    assert "Traceback" not in err and "JSONDecodeError" not in err


# ── 2. the stream finaliser (llm_client) ───────────────────────────
def test_finalize_marks_unrepairable_call_and_keeps_good_ones():
    accum = {
        0: {"id": "c1", "name": "web_inspect", "arguments": '{"url": "https://a.b",}'},
        1: {"id": "c2", "name": "read_file", "arguments": '{"path": "a.py", "content": "cut'},
    }
    calls = llm_client.finalize_tool_calls(accum)
    assert calls[0]["arguments"] == {"url": "https://a.b"}
    assert not calls[0].get("arguments_error")
    assert calls[1]["arguments"] == {} and calls[1]["arguments_error"]


# ── 3. the engine: no tool runs on broken arguments ────────────────
class _FakeDB:
    def __getattr__(self, name):
        return self

    def find_one(self, *a, **kw):
        async def _inner():
            return None
        return _inner()

    def __call__(self, *a, **kw):
        return self

    async def count_documents(self, *a, **kw):
        return 0

    async def insert_one(self, *a, **kw):
        return None

    async def update_one(self, *a, **kw):
        return None


def _run(coro_fn, *args, **kwargs):
    async def _drain():
        return [e async for e in coro_fn(*args, **kwargs)]
    return asyncio.new_event_loop().run_until_complete(_drain())


def _setup(monkeypatch, rounds):
    async def _ok(db, admin_id):
        return True
    monkeypatch.setattr(engine, "_rate_limit_ok", _ok)
    monkeypatch.setattr(engine, "_daily_cap_ok", _ok)

    async def _noop(*a, **kw):
        return None
    monkeypatch.setattr(engine, "_log_usage", _noop)
    seen = {"calls": [], "executed": []}

    async def _fake_stream_chat(*, messages, tools=None, reasoning=False,
                                db=None, user_id=None, max_tokens=2000):
        n = len(seen["calls"])
        seen["calls"].append({"messages": json.loads(json.dumps(messages, default=str)),
                              "tools": tools})
        yield {"type": "resolved", "model": "m", "label": "m", "source": "env"}
        step = rounds[min(n, len(rounds) - 1)]
        if step.get("calls"):
            yield {"type": "tool_calls", "calls": step["calls"]}
        else:
            yield {"type": "delta", "content": step["text"]}
        yield {"type": "usage", "input_tokens": 10, "output_tokens": 5}

    async def _fake_execute(db, name, args, **kw):
        seen["executed"].append((name, args))
        return {"ok": True, "echo": args}
    monkeypatch.setattr(engine.llm_client, "stream_chat", _fake_stream_chat)
    monkeypatch.setattr(engine.tools_mod, "execute_tool", _fake_execute)
    return seen


def _turn():
    return _run(engine.run_turn, _FakeDB(), admin_id="u",
                session={"session_id": "s", "messages": []},
                user_message="look at the page", advise_only=False)


def test_unrepairable_call_is_not_executed_and_model_is_told_to_resend(monkeypatch):
    bad = {"id": "c1", "name": "web_inspect", "arguments": {},
           "arguments_error": "the JSON was cut off inside a string"}
    seen = _setup(monkeypatch, [{"calls": [bad]}, {"text": "Done, here is the answer."}])
    events = _turn()
    assert seen["executed"] == [], "a tool must never run on guessed arguments"
    tool_msgs = [m for m in seen["calls"][1]["messages"] if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[0]["tool_call_id"] == "c1"
    body = json.loads(tool_msgs[0]["content"])
    assert body["error"] == "invalid_arguments"
    assert "valid JSON" in body["detail"]
    types = [e["type"] for e in events]
    assert "error" not in types and "final" in types


def test_user_never_sees_raw_parser_text(monkeypatch):
    bad = {"id": "c1", "name": "web_inspect", "arguments": {},
           "arguments_error": "the JSON was cut off inside a string"}
    _setup(monkeypatch, [{"calls": [bad]}, {"text": "ok"}])
    shown = json.dumps(_turn(), default=str)
    for leak in ("JSONDecodeError", "Traceback", "Expecting", "line 1 column"):
        assert leak not in shown


def test_repaired_call_runs_with_the_repaired_arguments(monkeypatch):
    good = {"id": "c1", "name": "web_inspect", "arguments": {"url": "https://a.b"}}
    seen = _setup(monkeypatch, [{"calls": [good]}, {"text": "fine"}])
    _turn()
    assert seen["executed"] == [("web_inspect", {"url": "https://a.b"})]


def test_model_that_never_sends_valid_json_still_ends_the_turn(monkeypatch):
    bad = {"id": "c1", "name": "web_inspect", "arguments": {},
           "arguments_error": "not valid JSON"}
    seen = _setup(monkeypatch, [{"calls": [bad]}])       # every round is broken
    events = _turn()
    assert seen["executed"] == []
    assert len(seen["calls"]) <= engine.MAX_TOOL_ROUNDS + 2
    assert events and events[-1]["type"] in ("final", "error")


def test_two_broken_rounds_in_a_row_switch_tools_off_and_get_a_written_answer(monkeypatch):
    bad = {"id": "c1", "name": "web_inspect", "arguments": {},
           "arguments_error": "not valid JSON"}
    seen = _setup(monkeypatch, [{"calls": [bad]}, {"calls": [bad]},
                                {"text": "I could not read that page, here is what I know."}])
    events = _turn()
    assert len(seen["calls"]) == 3, "no more rounds than needed (was: burn all 6)"
    assert seen["calls"][2]["tools"] is None
    finals = [e for e in events if e["type"] == "final"]
    assert finals and "could not read" in finals[0]["content"]
    assert "error" not in [e["type"] for e in events]


def test_a_good_round_resets_the_broken_round_counter(monkeypatch):
    bad = {"id": "c1", "name": "web_inspect", "arguments": {},
           "arguments_error": "not valid JSON"}
    good = {"id": "c2", "name": "web_inspect", "arguments": {"url": "https://a.b"}}
    seen = _setup(monkeypatch, [{"calls": [bad]}, {"calls": [good]},
                                {"calls": [bad]}, {"text": "done"}])
    _turn()
    assert all(c["tools"] is not None for c in seen["calls"]), "tools must stay on"


def test_mixed_round_runs_only_the_valid_call(monkeypatch):
    bad = {"id": "c1", "name": "web_inspect", "arguments": {},
           "arguments_error": "not valid JSON"}
    good = {"id": "c2", "name": "web_inspect", "arguments": {"url": "https://ok.io"}}
    seen = _setup(monkeypatch, [{"calls": [bad, good]}, {"text": "done"}])
    _turn()
    assert seen["executed"] == [("web_inspect", {"url": "https://ok.io"})]
    ids = [m["tool_call_id"] for m in seen["calls"][1]["messages"] if m.get("role") == "tool"]
    assert ids == ["c1", "c2"], "every tool_call needs its tool reply, in order"


# ── 4. the provider path (native tool_calls -> fenced text) ────────
def test_provider_path_repairs_and_never_runs_a_call_on_empty_args():
    from services.llm.openrouter_providers import native_tool_calls_to_fences
    out = native_tool_calls_to_fences([
        {"function": {"name": "web_inspect", "arguments": '{"url": "https://a.b",}'}},
        {"function": {"name": "read_file", "arguments": '{"path": "a.py", "content": "cut'}},
    ])
    assert out.count("```tool_call") == 1
    assert json.loads(out.split("\n")[1]) == {"tool": "web_inspect", "args": {"url": "https://a.b"}}
    assert "read_file" not in out


def test_provider_path_returns_empty_text_when_nothing_is_readable():
    from services.llm.openrouter_providers import native_tool_calls_to_fences
    assert native_tool_calls_to_fences(
        [{"function": {"name": "web_inspect", "arguments": "nope"}}]) == ""
    assert native_tool_calls_to_fences(None) == ""
    assert native_tool_calls_to_fences([None, {"function": {}}]) == ""
