"""Regression: the Auto-QA CLI must say WHY it failed.

On #474 the "Auto-QA agent" check was red with an empty output: the CLI printed only
scope + "overall": "FAIL" and kept the failing row (a regression lock whose live-env tests
skipped) inside a report artifact nobody could open from the check page.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from services import qa_matrix


def _results():
    return [
        {"scenario": "full_loop_lifecycle", "rows": [
            {"variant": "suite", "result": "PASS", "detail": "14 passed"}]},
        {"scenario": "regression_locks", "rows": [
            {"variant": "regression-x", "result": "FAIL",
             "detail": "REGRESSION LOCK FAILED — test_a.py:SUSPICIOUS"},
            {"variant": "login", "result": "INCONCLUSIVE", "detail": "no token"}]},
    ]


def test_problem_rows_lists_every_non_pass_row_with_its_detail():
    lines = qa_matrix.problem_rows(_results())
    text = "\n".join(lines)
    assert "FAIL" in text and "regression-x" in text and "test_a.py:SUSPICIOUS" in text
    assert "INCONCLUSIVE" in text and "no token" in text
    assert "14 passed" not in text  # PASS rows are not noise


def test_problem_rows_is_empty_when_everything_passes():
    ok = [{"scenario": "s", "rows": [{"variant": "v", "result": "PASS", "detail": "ok"}]}]
    assert qa_matrix.problem_rows(ok) == []


def test_cli_prints_the_failing_rows_and_writes_step_summary(monkeypatch, tmp_path, capsys):
    async def fake_run_auto(*a, **k):
        return {"scope": {"scenarios": []}, "overall": "FAIL", "report": "r.md",
                "results": _results()}

    summary = tmp_path / "summary.md"
    monkeypatch.setattr(qa_matrix, "run_auto", fake_run_auto)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(sys, "argv", ["qa_matrix", "--message", "m", "--files", "a"])
    with pytest.raises(SystemExit) as exc:
        qa_matrix._cli()
    assert exc.value.code == 1  # exit semantics unchanged: FAIL stays red
    out = capsys.readouterr().out
    assert "regression-x" in out and "test_a.py:SUSPICIOUS" in out
    assert json.loads(out[out.index("{"):out.rindex("}") + 1])["overall"] == "FAIL"
    assert "regression-x" in summary.read_text()
