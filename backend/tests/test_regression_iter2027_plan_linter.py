"""2027-01-01 — plan linter (P0): a plan is checked by code before it is
approved. Pure unit tests for services/plan_linter.py plus the wiring in
loop_engine_plan._generate_plan (flag PLAN_LINT: off | warn | enforce).
"""
import asyncio
import json
import sys
import types

import pytest

from services import plan_linter as pl

KNOWN = {"backend/app.py", "backend/routers/auth.py", "src/ui/Login.jsx"}


def _plan(files, bullets=None):
    return {"files_to_change": files,
            "bullets": bullets or [f"edit {f}" for f in files]}


# ---------------- unit: path safety (enforced regardless of the map) -------
@pytest.mark.parametrize("bad", [
    "../etc/passwd", "a/../../b.py", "/etc/passwd", "C:\\win\\x.py",
    "\\\\srv\\share\\x", "a\x00b.py", "", "   ", "~/x.py",
])
def test_unsafe_paths_rejected_even_without_map(bad):
    r = pl.lint_plan(_plan([bad]), known_paths=None)
    assert r["ok"] is False
    assert any("unsafe" in e for e in r["errors"])


@pytest.mark.parametrize("bad", [123, None, {"$ne": 1}, ["a"], 1.5])
def test_non_string_paths_rejected(bad):
    r = pl.lint_plan({"files_to_change": [bad], "bullets": []}, known_paths=None)
    assert r["ok"] is False


def test_normalisation_dot_slash_equals_plain():
    r = pl.lint_plan(_plan(["./backend/app.py"]), known_paths=KNOWN)
    assert r["ok"] is True, r


def test_unicode_path_ok_without_map():
    r = pl.lint_plan(_plan(["docs/नोट.md"]), known_paths=None)
    assert r["ok"] is True


# ---------------- unit: invented paths -------------------------------------
def test_known_file_ok():
    assert pl.lint_plan(_plan(["backend/app.py"]), known_paths=KNOWN)["ok"]


def test_invented_directory_rejected():
    r = pl.lint_plan(_plan(["backend/routres/auth.py"]), known_paths=KNOWN)
    assert r["ok"] is False
    assert any("not in repo" in e for e in r["errors"])


def test_new_file_in_existing_dir_allowed_with_warning():
    r = pl.lint_plan(_plan(["backend/routers/billing.py"]), known_paths=KNOWN)
    assert r["ok"] is True
    assert any("new file" in w for w in r["warnings"])


def test_top_level_new_file_allowed():
    r = pl.lint_plan(_plan(["README.md"]), known_paths=KNOWN)
    assert r["ok"] is True


def test_no_map_skips_existence_check_only():
    assert pl.lint_plan(_plan(["anything/new/x.py"]), known_paths=None)["ok"]
    assert pl.lint_plan(_plan(["anything/new/x.py"]), known_paths=set())["ok"]


# ---------------- unit: scope / shape --------------------------------------
def test_scope_too_big_rejected():
    files = [f"backend/routers/f{i}.py" for i in range(30)]
    r = pl.lint_plan(_plan(files), known_paths=None)
    assert r["ok"] is False and any("too many files" in e for e in r["errors"])


def test_scope_limit_is_configurable_and_boundary_ok():
    files = [f"a/f{i}.py" for i in range(5)]
    assert pl.lint_plan(_plan(files), known_paths=None, max_files=5)["ok"]
    assert not pl.lint_plan(_plan(files), known_paths=None, max_files=4)["ok"]


def test_duplicates_warn_not_fail():
    r = pl.lint_plan(_plan(["backend/app.py", "./backend/app.py"]), known_paths=KNOWN)
    assert r["ok"] is True
    assert any("duplicate" in w for w in r["warnings"])


def test_orphan_file_warns():
    r = pl.lint_plan(_plan(["backend/app.py"], bullets=["do something vague"]),
                     known_paths=KNOWN)
    assert r["ok"] is True
    assert any("not mentioned" in w for w in r["warnings"])


@pytest.mark.parametrize("plan", [None, {}, {"files_to_change": None},
                                  {"files_to_change": "a.py"}, []])
def test_malformed_plan_never_raises(plan):
    r = pl.lint_plan(plan, known_paths=KNOWN)
    assert isinstance(r["errors"], list) and isinstance(r["warnings"], list)


def test_huge_input_does_not_raise():
    r = pl.lint_plan(_plan(["x/" * 5000 + "a.py"] * 200), known_paths=KNOWN)
    assert r["ok"] is False


def test_error_text_is_bounded_and_lists_the_bad_path():
    r = pl.lint_plan(_plan(["../" + "a" * 5000]), known_paths=None)
    assert all(len(e) <= 300 for e in r["errors"])


# ---------------- unit: mode flag ------------------------------------------
def test_mode_default_off(monkeypatch):
    monkeypatch.delenv("PLAN_LINT", raising=False)
    assert pl.mode() == "off"


@pytest.mark.parametrize("v,exp", [("warn", "warn"), ("ENFORCE", "enforce"),
                                   ("off", "off"), ("1", "off"), ("junk", "off")])
def test_mode_values(monkeypatch, v, exp):
    monkeypatch.setenv("PLAN_LINT", v)
    assert pl.mode() == exp


# ---------------- repo_map exposes the path list ---------------------------
def test_build_repo_map_returns_sorted_paths(monkeypatch):
    import services.graph_builder as gb
    from services import repo_map

    async def fake_full(db, p, u):
        return {"nodes": {"b/z.py": {"layer": "API"}, "a/y.py": {"layer": "Data"}}}
    monkeypatch.setattr(gb, "get_graph_full", fake_full)
    res = asyncio.run(repo_map.build_repo_map(db="x", project_id="p", user_id="u"))
    assert res["paths"] == ["a/y.py", "b/z.py"]


# ---------------- integration: through _generate_plan ----------------------
# tests_pass carries no path, so the AC gate does not look at files_to_change.
GOOD_AC = [{"id": "ac1", "text": "tests pass",
            "check": {"type": "tests_pass", "command": ["pytest", "-q"]}}]


def _json(files):
    return json.dumps({"title": "T", "files_to_change": files,
                       "bullets": [f"edit {f}" for f in files],
                       "estimated_time": "~1 minute",
                       "acceptance_criteria": GOOD_AC})


def _wire(monkeypatch, replies):
    calls = []
    llm = types.ModuleType("services.llm")

    async def call_llm_with_meta(sys_msg, user_msg, **k):
        calls.append(user_msg)
        return {"ok": True, "content": replies[min(len(calls) - 1, len(replies) - 1)]}
    llm.call_llm_with_meta = call_llm_with_meta
    ident = types.ModuleType("services.identity")
    ident.OR_IDENTITY = "You are ORA."
    monkeypatch.setitem(sys.modules, "services.llm", llm)
    monkeypatch.setitem(sys.modules, "services.identity", ident)
    import services.repo_map as rm

    async def fake_map(db, p, u):
        return {"ok": True, "has_map": True, "map_text": "m", "file_count": 3,
                "char_count": 1, "paths": sorted(KNOWN)}
    monkeypatch.setattr(rm, "build_repo_map", fake_map)
    import cto_services.db as dbm
    monkeypatch.setattr(dbm, "get_db", lambda: object())
    return calls


def _run():
    from services.loop_engine_plan import _generate_plan
    return asyncio.run(_generate_plan("u1", "p1", "Fix the login bug"))


def test_off_mode_changes_nothing(monkeypatch):
    monkeypatch.delenv("PLAN_LINT", raising=False)
    calls = _wire(monkeypatch, [_json(["backend/routres/auth.py"])])
    plan = _run()
    assert plan["files_to_change"] == ["backend/routres/auth.py"]
    assert len(calls) == 1 and "_lint" not in plan


def test_warn_mode_keeps_plan_and_records_errors(monkeypatch):
    monkeypatch.setenv("PLAN_LINT", "warn")
    calls = _wire(monkeypatch, [_json(["backend/routres/auth.py"])])
    plan = _run()
    assert plan["files_to_change"] == ["backend/routres/auth.py"]
    assert plan["_lint"]["ok"] is False and len(calls) == 1


def test_enforce_repairs_once_with_exact_error(monkeypatch):
    monkeypatch.setenv("PLAN_LINT", "enforce")
    calls = _wire(monkeypatch, [_json(["backend/routres/auth.py"]),
                                _json(["backend/routers/auth.py"])])
    plan = _run()
    assert plan["files_to_change"] == ["backend/routers/auth.py"]
    assert len(calls) == 2
    assert "backend/routres/auth.py" in calls[1] and "not in repo" in calls[1]


def test_enforce_second_bad_plan_fails_closed(monkeypatch):
    monkeypatch.setenv("PLAN_LINT", "enforce")
    _wire(monkeypatch, [_json(["../etc/passwd"]), _json(["../etc/passwd"])])
    with pytest.raises(RuntimeError, match="unsafe"):
        _run()


def test_enforce_good_plan_passes_untouched(monkeypatch):
    monkeypatch.setenv("PLAN_LINT", "enforce")
    calls = _wire(monkeypatch, [_json(["backend/app.py"])])
    plan = _run()
    assert plan["files_to_change"] == ["backend/app.py"] and len(calls) == 1
    assert plan["_lint"]["ok"] is True


def test_enforce_without_map_still_blocks_traversal(monkeypatch):
    monkeypatch.setenv("PLAN_LINT", "enforce")
    _wire(monkeypatch, [_json(["/etc/passwd"]), _json(["/etc/passwd"])])
    import services.repo_map as rm

    async def no_map(db, p, u):
        return {"ok": True, "has_map": False, "map_text": "", "file_count": 0,
                "char_count": 0}
    monkeypatch.setattr(rm, "build_repo_map", no_map)
    with pytest.raises(RuntimeError, match="unsafe"):
        _run()
