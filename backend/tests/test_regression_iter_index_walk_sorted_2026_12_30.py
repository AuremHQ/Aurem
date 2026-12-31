"""Regression: codebase index walk must be deterministic.

`_walk_scan_dirs` stops at `_MAX_INDEXED_FILES`. With raw `os.walk` order the
files that survive the cap depend on filesystem order, so tests (and ORA's
code search) saw a different subset on different machines.
"""
import os
from pathlib import Path

import pytest

from services.ora_chat import codebase_index as ci


def _reversed_walk(real_walk):
    """os.walk wrapper that hands back dirs/files in REVERSE order, in place,
    so any code that does not sort them gets a different order."""
    def _w(top, *a, **k):
        for d, dn, fn in real_walk(top, *a, **k):
            dn.reverse()
            fn.reverse()
            yield d, dn, fn
    return _w


@pytest.fixture
def tree(tmp_path, monkeypatch):
    for sub in ("a", "b", "c"):
        (tmp_path / sub).mkdir()
        for n in ("x.py", "y.py", "z.py"):
            (tmp_path / sub / n).write_text("def f():\n    return 1\n")
    (tmp_path / "top.py").write_text("x = 1\n")
    monkeypatch.setattr(ci, "_SCAN_DIRS", [tmp_path])
    return tmp_path


def _rel(paths, root):
    return [str(Path(p).relative_to(root)) for p in paths]


def test_regression_iter_walk_order_is_sorted_even_if_fs_order_is_not(tree, monkeypatch):
    monkeypatch.setattr(ci.os, "walk", _reversed_walk(os.walk))
    got = _rel(ci._walk_scan_dirs(), tree)
    # per directory: files sorted, then sub-dirs sorted
    assert got == ["top.py"] + [f"{d}/{n}" for d in "abc" for n in ("x.py", "y.py", "z.py")]


def test_regression_iter_cap_keeps_the_same_files_whatever_fs_order(tree, monkeypatch):
    monkeypatch.setattr(ci, "_MAX_INDEXED_FILES", 4)
    natural = _rel(ci._walk_scan_dirs(), tree)
    monkeypatch.setattr(ci.os, "walk", _reversed_walk(os.walk))
    reversed_fs = _rel(ci._walk_scan_dirs(), tree)
    assert natural == reversed_fs
    assert len(natural) == 4


def test_empty_and_missing_roots_are_fine(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "_SCAN_DIRS", [tmp_path / "nope", tmp_path])
    assert ci._walk_scan_dirs() == []


def test_skip_dirs_and_hidden_dirs_still_pruned(tree, monkeypatch):
    (tree / "node_modules").mkdir()
    (tree / "node_modules" / "bad.py").write_text("x=1\n")
    (tree / ".hid").mkdir()
    (tree / ".hid" / "bad.py").write_text("x=1\n")
    monkeypatch.setattr(ci.os, "walk", _reversed_walk(os.walk))
    got = _rel(ci._walk_scan_dirs(), tree)
    assert not any("node_modules" in g or ".hid" in g for g in got)


def test_unicode_filenames_sorted_stably(tree, monkeypatch):
    (tree / "ü_é.py").write_text("x=1\n")
    monkeypatch.setattr(ci.os, "walk", _reversed_walk(os.walk))
    a = _rel(ci._walk_scan_dirs(), tree)
    b = _rel(ci._walk_scan_dirs(), tree)
    assert a == b
    assert a[:2] == ["top.py", "ü_é.py"]
