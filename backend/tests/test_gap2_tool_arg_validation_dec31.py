"""Gap 2 — galat tool argument: loud reject, never silent strip (2026-12-31).

Before: ``ora_chat_v2.tools.execute_tool`` filtered model-supplied args
through a big allowlist and silently DROPPED everything else, passed
wrong-typed values straight into the tool, and never checked ``required``.
A hallucinated ``{"limit": 5}`` ran "successfully" with the argument
ignored, so the model believed its filter was applied.

After: ``validate_tool_args`` checks the call against the tool's own
``TOOL_SCHEMAS`` entry. Any problem -> the tool is NOT run, the model gets
a structured ``invalid_tool_args`` result naming the problems, and a
warning is logged (key names only, never values).

These tests drive the real ``execute_tool``. Only the tool bodies are
replaced by spies, because the point is "the work did not advance".
"""
from __future__ import annotations

import asyncio
import importlib
import logging

import pytest

from services.ora_chat_v2 import tools


class _Db:
    def __getattr__(self, name):
        raise AssertionError(f"validation must not touch db.{name}")


@pytest.fixture
def db():
    return _Db()


def _v(name, args):
    return tools.validate_tool_args(name, args)


@pytest.fixture
def spy(monkeypatch):
    calls = []

    def _install(tool_name):
        async def _fn(_db, **kwargs):
            calls.append((tool_name, kwargs))
            return {"ok": True, "echo": kwargs}
        monkeypatch.setitem(tools._DISPATCH, tool_name, _fn)
        return calls

    _install.calls = calls
    return _install


# ───────────────────────── unit: validate_tool_args ─────────────────────
class TestValidateUnit:
    def test_valid_required_only(self):
        assert _v("read_source_file", {"path": "a.py"}) == []

    def test_valid_no_arg_tool_with_none_or_empty(self):
        assert _v("get_backlog", None) == []
        assert _v("get_backlog", {}) == []

    def test_unknown_arg_is_a_problem_not_stripped(self):
        p = _v("read_source_file", {"path": "a.py", "junk": 1})
        assert p == ["unknown_arg:junk"]

    def test_unknown_arg_on_no_arg_tool(self):
        assert _v("get_backlog", {"limit": 5}) == ["unknown_arg:limit"]

    def test_missing_required(self):
        assert _v("read_source_file", {}) == ["missing_required:path"]
        assert _v("web_inspect", {"url": "https://x.io"}) == [
            "missing_required:question"]

    @pytest.mark.parametrize("empty", [None, "", "   "])
    def test_empty_required_string_counts_as_missing(self, empty):
        assert _v("read_source_file", {"path": empty}) == [
            "missing_required:path"]

    @pytest.mark.parametrize("bad", [123, 1.5, True, ["a"], {"$ne": None}])
    def test_wrong_type_string(self, bad):
        assert _v("read_source_file", {"path": bad}) == ["wrong_type:path"]

    def test_wrong_type_array_and_items(self):
        assert _v("github_read_files", {"paths": "a.py"}) == [
            "wrong_type:paths"]
        assert _v("github_read_files", {"paths": ["a.py", 3]}) == [
            "wrong_type:paths"]
        assert _v("github_read_file", {"path": "a.py", "lines": [1, "2"]}) == [
            "wrong_type:lines"]
        assert _v("github_read_file", {"path": "a.py", "lines": [True, 2]}) == [
            "wrong_type:lines"]

    @pytest.mark.parametrize("bad", ["5", 5.5, True, [5]])
    def test_wrong_type_integer_property(self, bad):
        assert _v("github_list_files", {"max": bad}) == ["wrong_type:max"]

    def test_null_on_optional_arg_counts_as_omitted(self):
        assert _v("github_list_files", {"max": None, "path": None}) == []

    def test_hostile_key_cannot_forge_log_lines_or_blow_up_size(self):
        evil = "a\nWARNING forged " + "x" * 500
        p = _v("get_backlog", {evil: 1})
        assert len(p) == 1 and "\n" not in p[0]
        assert len(p[0]) <= len("unknown_arg:") + 64

    def test_integer_accepts_zero_negative_huge(self):
        for ok in (0, -1, 10 ** 30):
            assert _v("github_list_files", {"max": ok}) == []

    @pytest.mark.parametrize("bad_args", [[], "path=a.py", 5, ("a",), True])
    def test_args_must_be_an_object(self, bad_args):
        assert _v("read_source_file", bad_args) == ["args_not_object"]

    def test_all_problems_reported_together_sorted(self):
        p = _v("github_search", {"path": 5, "zzz": 1, "aaa": 2})
        assert p == ["missing_required:pattern", "unknown_arg:aaa",
                     "unknown_arg:zzz", "wrong_type:path"]

    def test_days_is_left_to_the_tool_own_validator(self):
        # get_alerts/_validated_days already rejects loudly with its own
        # `invalid_days`; the schema check must not pre-empt it.
        assert _v("get_alerts", {"days": "abc"}) == []
        assert _v("get_alerts", {"days": 10 ** 30}) == []

    def test_unicode_keys_and_values(self):
        assert _v("read_source_file", {"path": "ਫਾਈਲ.py"}) == []
        assert _v("read_source_file", {"path": "a", "ਕੁੰਜੀ": 1}) == [
            "unknown_arg:ਕੁੰਜੀ"]

    def test_does_not_mutate_input(self):
        args = {"path": "a.py", "junk": {"x": 1}}
        before = repr(args)
        _v("read_source_file", args)
        assert repr(args) == before

    def test_unknown_tool_has_no_schema_problems_here(self):
        # undefined tools are rejected earlier by execute_tool
        assert _v("not_a_tool", {"a": 1}) == ["unknown_tool"]

    def test_every_schema_tool_accepts_its_own_documented_args(self):
        for s in tools.TOOL_SCHEMAS:
            fn = s["function"]
            props = fn["parameters"].get("properties", {})
            sample = {}
            for k, spec in props.items():
                t = spec.get("type")
                sample[k] = {"string": "x", "integer": 1,
                             "array": [], "boolean": True,
                             "number": 1.5, "object": {}}.get(t, "x")
            assert _v(fn["name"], sample) == [], fn["name"]


# ─────────────── integration: real execute_tool, spy bodies ──────────────
class TestExecuteToolRejectsLoudly:
    async def test_junk_arg_rejected_tool_not_run(self, db, spy, caplog):
        calls = spy("read_source_file")
        res = await tools.execute_tool(
            db, "read_source_file", {"path": "a.py", "junk": 1})
        assert calls == []
        assert res["error"] == "invalid_tool_args"
        assert res["tool"] == "read_source_file"
        assert res["problems"] == ["unknown_arg:junk"]
        assert "not run" in res["detail"].lower()

    async def test_valid_call_runs_once_with_exact_kwargs(self, db, spy):
        calls = spy("read_source_file")
        res = await tools.execute_tool(db, "read_source_file", {"path": "a.py"})
        assert calls == [("read_source_file", {"path": "a.py"})]
        assert res["ok"] is True

    async def test_missing_required_rejected(self, db, spy):
        calls = spy("find_source_files")
        res = await tools.execute_tool(db, "find_source_files", {})
        assert calls == []
        assert res["problems"] == ["missing_required:pattern"]

    async def test_mixed_valid_and_junk_is_all_or_nothing(self, db, spy):
        calls = spy("github_search")
        res = await tools.execute_tool(
            db, "github_search",
            {"pattern": "foo", "ext": ".py", "max": 5, "limit": 9},
            local_ctx={"bin_ctx": object()})
        assert calls == []
        assert res["problems"] == ["unknown_arg:limit"]

    async def test_github_tool_bad_args_never_reach_local_tool(
        self, db, monkeypatch
    ):
        reached = []

        async def _fake_call(name, args, ctx):
            reached.append(name)
            return {"ok": True}

        monkeypatch.setattr(tools, "_call_local_tool", _fake_call)
        res = await tools.execute_tool(
            db, "github_read_file", {"path": "x.py", "junk": 1},
            local_ctx={"bin_ctx": object()})
        assert reached == []
        assert res["error"] == "invalid_tool_args"

    async def test_operator_injection_in_args_rejected(self, db, spy):
        calls = spy("read_source_file")
        res = await tools.execute_tool(
            db, "read_source_file", {"path": {"$ne": None}})
        assert calls == []
        assert res["problems"] == ["wrong_type:path"]

    async def test_non_dict_args_rejected(self, db, spy):
        calls = spy("read_source_file")
        res = await tools.execute_tool(db, "read_source_file", ["a.py"])
        assert calls == []
        assert res["problems"] == ["args_not_object"]

    async def test_rejection_is_logged_keys_only_never_values(
        self, db, spy, caplog
    ):
        spy("read_source_file")
        caplog.set_level(logging.WARNING)
        await tools.execute_tool(
            db, "read_source_file",
            {"path": 123, "api_token": "sk-SUPERSECRET-999"})
        text = caplog.text
        assert "invalid_tool_args" in text
        assert "read_source_file" in text
        assert "api_token" in text
        assert "sk-SUPERSECRET-999" not in text

    async def test_result_is_plain_text_no_raw_exception(self, db, spy):
        spy("read_source_file")
        res = await tools.execute_tool(
            db, "read_source_file", {"path": "a.py", "junk": 1})
        blob = repr(res)
        for forbidden in ("Traceback", "TypeError", "unexpected keyword",
                          "File \"", "  line "):
            assert forbidden not in blob

    async def test_same_bad_call_twice_is_idempotent(self, db, spy):
        calls = spy("read_source_file")
        a = await tools.execute_tool(db, "read_source_file", {"x": 1})
        b = await tools.execute_tool(db, "read_source_file", {"x": 1})
        assert a == b and calls == []

    async def test_concurrent_mixed_calls_run_only_the_valid_ones(
        self, db, spy
    ):
        calls = spy("read_source_file")
        jobs = []
        for i in range(20):
            jobs.append(tools.execute_tool(
                db, "read_source_file", {"path": f"f{i}.py"}))
            jobs.append(tools.execute_tool(
                db, "read_source_file", {"path": f"f{i}.py", "bad": i}))
        out = await asyncio.gather(*jobs)
        assert len(calls) == 20
        assert sum(1 for r in out if r.get("error") == "invalid_tool_args") == 20

    async def test_undefined_tool_path_unchanged(self, db):
        res = await tools.execute_tool(db, "delete_everything", {"a": 1})
        assert res == {"error": "undefined_tool", "name": "delete_everything"}

    async def test_bad_days_still_gets_the_tools_own_invalid_days(self, db):
        res = await tools.execute_tool(db, "get_alerts", {"days": "abc"})
        assert res.get("error") == "invalid_days"

    async def test_no_arg_tool_with_junk_is_rejected(self, db, spy):
        calls = spy("get_backlog")
        res = await tools.execute_tool(db, "get_backlog", {"limit": 5})
        assert calls == []
        assert res["problems"] == ["unknown_arg:limit"]


# ──────── alternate door: every dispatch entry has a schema entry ────────
def test_every_dispatchable_tool_is_schema_validated():
    schema_names = {s["function"]["name"] for s in tools.TOOL_SCHEMAS}
    assert set(tools._DISPATCH) == schema_names


def test_module_reload_keeps_validator_exported():
    assert callable(importlib.import_module(
        "services.ora_chat_v2.tools").validate_tool_args)


# ──── user-facing event: plain sentence, never the raw result dict ────────
class TestUserFacingSummary:
    def _engine(self):
        return importlib.import_module("services.ora_chat_v2.engine")

    def test_invalid_args_summary_is_plain_and_has_no_internals(self):
        s = self._engine()._tool_result_summary({
            "error": "invalid_tool_args", "tool": "read_source_file",
            "problems": ["unknown_arg:junk"], "detail": "x"})
        assert "blocked" in s.lower()
        for leak in ("invalid_tool_args", "problems", "unknown_arg", "{",
                     "read_source_file"):
            assert leak not in s

    def test_other_results_keep_the_old_truncated_repr(self):
        eng = self._engine()
        assert eng._tool_result_summary({"ok": True}) == str({"ok": True})
        big = {"k": "v" * 1000}
        assert eng._tool_result_summary(big) == str(big)[:300]
        assert eng._tool_result_summary("plain") == "plain"
        assert eng._tool_result_summary(None) == "None"
