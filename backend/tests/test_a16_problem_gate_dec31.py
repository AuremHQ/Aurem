"""A16 — khaali problem par gate STOP (2026-12-31).

`services/ambiguity_gate.py` already stops a vague task at
`submit_task` and at `routers/loop.py::start_loop`. The shared enqueue
door `_enqueue_cto_task` (chat Mode D->C handoff, MCP ship_code, push
and run-now automations) had NO problem check: an empty task was queued.

This adds one pure helper, `problem_gate_result`, reusing the existing
module (no second copy of the rules), and calls it at that door. Only a
truly empty problem is stopped there: short-but-real task text (an
automation rule saying "Fix lint errors") must keep running.
"""
from __future__ import annotations

import importlib

import pytest

EMPTY = ["", "   ", "\n\t  ", None, 5, 0, [], ["fix"], {"$ne": None}, b"fix"]


def _g():
    return importlib.import_module("services.ambiguity_gate")


class TestIsEmptyProblem:
    @pytest.mark.parametrize("value", EMPTY)
    def test_empty_or_non_string_is_empty(self, value):
        assert _g().is_empty_problem(value) is True

    @pytest.mark.parametrize("value", [
        "fix login", "a", "ਸਾਈਨਅਪ ਠੀਕ ਕਰੋ", "  fix  ", "0", "..."])
    def test_real_text_is_not_empty(self, value):
        assert _g().is_empty_problem(value) is False

    def test_huge_text(self):
        assert _g().is_empty_problem("x" * 1_000_000) is False


class TestProblemGateResult:
    @pytest.mark.parametrize("value", EMPTY)
    def test_empty_problem_stops_with_reason_and_message(self, value):
        out = _g().problem_gate_result(value)
        assert out["ok"] is False
        assert out["reason"] == "empty_problem"
        assert out["message"]

    def test_message_is_plain_no_internals(self):
        msg = _g().problem_gate_result("")["message"]
        for leak in ("Traceback", "None", "KeyError", "{", "empty_problem"):
            assert leak not in msg

    @pytest.mark.parametrize("value", [
        "Fix lint errors", "fix the signup form validation in Signup.jsx"])
    def test_short_real_task_is_not_stopped_here(self, value):
        assert _g().problem_gate_result(value) is None

    def test_is_idempotent_and_pure(self):
        a = _g().problem_gate_result("  ")
        b = _g().problem_gate_result("  ")
        assert a == b and a is not b


class TestExistingGateUnchanged:
    @pytest.mark.parametrize("text,want", [
        ("", True), ("   ", True), ("fix it", True), ("make it better", True),
        ("fix the signup form validation in Signup.jsx", False),
        ("update `signup` flow", False), ("do a thing", True)])
    def test_is_ambiguous_task_same_answers(self, text, want):
        assert _g().is_ambiguous_task(text) is want

    @pytest.mark.parametrize("value", [None, 5, [], {"$ne": None}])
    def test_is_ambiguous_task_never_raises_on_non_string(self, value):
        assert _g().is_ambiguous_task(value) is True
