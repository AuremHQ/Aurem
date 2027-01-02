"""Regression tests for coverage ratchet backend path discovery."""

from scripts import ci_check_coverage_ratchet as ratchet


def _diff_paths(monkeypatch, output):
    monkeypatch.setattr(
        ratchet.subprocess,
        "check_output",
        lambda *args, **kwargs: output,
    )
    return ratchet._touched_py_files("base", "head")


def test_regression_iter2027_01_coverage_root_modules(monkeypatch):
    paths = _diff_paths(
        monkeypatch,
        "backend/main.py\nbackend/server.py\nbackend/core/errors.py\n"
        "backend/cto_services/db.py\n",
    )
    assert paths == [
        "backend/main.py",
        "backend/server.py",
        "backend/core/errors.py",
        "backend/cto_services/db.py",
    ]


def test_regression_iter2027_01_coverage_excludes_nested_tools(monkeypatch):
    paths = _diff_paths(
        monkeypatch,
        "backend/tests/test_example.py\nbackend/scripts/check.py\n"
        "backend/migrations/001.py\nfrontend/src/app.py\n",
    )
    assert paths == []
