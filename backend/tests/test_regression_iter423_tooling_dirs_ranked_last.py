"""Iter 423 — repo list/search must not let vendored agent-tooling folders
(.agents/, .claude/) crowd out real project code in the capped results.

Observed: in the Aurem repo `.agents/skills/**` (hundreds of docs) filled the
capped list/search output, the model summarised those docs and dropped the
user's task. Ordering only: nothing is hidden, and an explicit path/pattern
that targets tooling dirs keeps natural order.
"""
import pytest

from services import local_tools as lt

TOOLING = {".agents/skills/a/SKILL.md", ".claude/x.md", ".agents/z.md"}
CODE = ["backend/main.py", "README.md", "frontend/src/App.jsx"]


def _mixed():
    return [".agents/skills/a/SKILL.md", "backend/main.py", ".claude/x.md",
            "README.md", ".agents/z.md", "frontend/src/App.jsx"]


def test_tooling_paths_go_last_and_order_is_stable():
    out = lt._tooling_last(_mixed(), "")
    assert out[:3] == CODE
    assert set(out[3:]) == TOOLING
    assert out[3:] == [".agents/skills/a/SKILL.md", ".claude/x.md", ".agents/z.md"]


def test_nothing_is_dropped_and_idempotent():
    once = lt._tooling_last(_mixed(), "")
    assert sorted(once) == sorted(_mixed())
    assert lt._tooling_last(once, "") == once


@pytest.mark.parametrize("sub", [".agents", ".agents/skills", "/.agents/", ".claude"])
def test_explicit_tooling_subpath_keeps_natural_order(sub):
    assert lt._tooling_last(_mixed(), sub) == _mixed()


@pytest.mark.parametrize("items", [[], [""], ["a"], ["\u202e.agents/x"], ["x" * 10000]])
def test_edge_inputs_do_not_crash(items):
    assert sorted(lt._tooling_last(items, "")) == sorted(items)


@pytest.mark.parametrize("sub", [None, 7, {"$ne": None}, ["a"]])
def test_malformed_subpath_does_not_crash_or_drop(sub):
    assert sorted(lt._tooling_last(_mixed(), sub)) == sorted(_mixed())


def test_lookalike_dirs_are_not_treated_as_tooling():
    items = [".agentsx/a.py", "my.agents/b.py", "src/.agents/c.py", "backend/m.py"]
    assert lt._tooling_last(items, "") == items


def test_works_on_match_dicts_via_key():
    ms = [{"file": ".agents/skills/a.md", "line_no": 1},
          {"file": "backend/m.py", "line_no": 2}]
    out = lt._tooling_last(ms, "", key=lambda m: m["file"])
    assert [m["file"] for m in out] == ["backend/m.py", ".agents/skills/a.md"]


@pytest.mark.asyncio
async def test_list_repo_files_cap_shows_code_before_tooling(monkeypatch):
    tree = [{"type": "blob", "path": f".agents/skills/s{i}/SKILL.md"} for i in range(300)]
    tree += [{"type": "blob", "path": "backend/main.py"}]

    class _R:
        def raise_for_status(self): pass
        def json(self): return {"tree": tree, "truncated": False}

    class _C:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, *a, **k): return _R()

    from services import http
    monkeypatch.setattr(http, "ext_client", lambda *a, **k: _C())
    monkeypatch.setattr(lt, "_repo_ctx_from", lambda ctx: {
        "owner": "o", "repo": "r", "branch": "main", "token": "t"})
    res = await lt.list_repo_files({"user_id": "u"}, {"max": 5})
    assert res["ok"] and res["tree"][0] == "backend/main.py"
    assert res["total"] == 301
