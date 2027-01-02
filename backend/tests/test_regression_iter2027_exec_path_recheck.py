"""Execute-time path recheck (roadmap P5) + scope_drift_guard normalisation bug.

Measured bug: scope_drift_guard.assert_write_allowed did `path.lstrip("./")`,
which strips CHARACTERS, so ".github/workflows/x.yml" became
"github/workflows/x.yml" and ".env" became "env" — both stopped matching the
PROTECTED patterns. Recheck must judge the FINAL paths Execute will write,
not only the plan.
"""
import asyncio
import importlib
import os
import sys

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

rc = importlib.import_module("services.exec_path_recheck")
guard = importlib.import_module("services.scope_drift_guard")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── scope_drift_guard regression ────────────────────────────────────
@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml", "./.github/workflows/ci.yml",
    ".env", ".env.production", "backend/main.py", "./backend/main.py",
])
def test_regression_protected_paths_blocked_after_normalise(path):
    with pytest.raises(ValueError, match="scope_drift_blocked"):
        # empty planner list: the out-of-scope rule is skipped, so ONLY the
        # protected-path rule can raise (otherwise the test is vacuous).
        _run(guard.assert_write_allowed(None, loop_id="l", path=path,
                                        planner_files=[]))


def test_regression_dot_prefixed_plain_file_still_allowed():
    _run(guard.assert_write_allowed(None, loop_id="l", path="./backend/services/x.py",
                                    planner_files=["backend/services/x.py"]))


# ── mode flag ───────────────────────────────────────────────────────
@pytest.mark.parametrize("val,expected", [
    (None, "off"), ("", "off"), ("warn", "warn"), ("ENFORCE", "enforce"),
    ("garbage", "off"),
])
def test_mode(monkeypatch, val, expected):
    monkeypatch.delenv("EXEC_PATH_RECHECK", raising=False)
    if val is not None:
        monkeypatch.setenv("EXEC_PATH_RECHECK", val)
    assert rc.mode() == expected


# ── recheck ─────────────────────────────────────────────────────────
def test_clean_paths_ok():
    r = rc.recheck(["backend/services/a.py", "frontend/src/b.jsx"])
    assert r == {"ok": True, "unsafe": [], "protected": []}


@pytest.mark.parametrize("bad", [
    "../etc/passwd", "/etc/passwd", "C:\\Windows\\x", "~/x", "a/../../b",
    "a\x00b", "", "   ",
])
def test_unsafe_paths_flagged(bad):
    r = rc.recheck(["backend/ok.py", bad])
    assert r["ok"] is False and len(r["unsafe"]) == 1
    assert r["protected"] == []


@pytest.mark.parametrize("prot", [
    ".github/workflows/ci.yml", "./.github/workflows/ci.yml", ".env",
    ".env.local", "backend/main.py", "backend\\main.py",
    "backend/migrations/001.py", "backend/routers/payments.py",
])
def test_protected_paths_flagged(prot):
    r = rc.recheck([prot])
    assert r["ok"] is False and r["protected"]


def test_non_string_and_duplicates_and_huge_list():
    r = rc.recheck([None, 5, {"$ne": 1}, "backend/a.py", "backend/a.py"])
    assert r["ok"] is False and len(r["unsafe"]) == 3
    big = rc.recheck([f"backend/f{i}.py" for i in range(5000)])
    assert big["ok"] is True


def test_non_list_input_is_handled():
    assert rc.recheck(None)["ok"] is True
    assert rc.recheck("backend/a.py")["ok"] is False   # not a list: reject


def test_messages_do_not_echo_long_input():
    r = rc.recheck(["../" + "A" * 5000])
    assert all(len(m) < 300 for m in r["unsafe"])


def test_unicode_path_ok():
    assert rc.recheck(["backend/सेवा/a.py"])["ok"] is True


# ── engine wiring: behaviour through the helper the engine calls ────
def test_decide_off_never_blocks(monkeypatch):
    monkeypatch.delenv("EXEC_PATH_RECHECK", raising=False)
    assert rc.decide(["../x"]) == ("off", None)


def test_decide_warn_reports_but_does_not_block(monkeypatch):
    monkeypatch.setenv("EXEC_PATH_RECHECK", "warn")
    action, res = rc.decide([".env"])
    assert action == "warn" and res["ok"] is False


def test_decide_enforce_blocks_only_on_problem(monkeypatch):
    monkeypatch.setenv("EXEC_PATH_RECHECK", "enforce")
    assert rc.decide(["backend/a.py"])[0] == "ok"
    assert rc.decide(["backend/main.py"])[0] == "block"


def test_engine_calls_decide_before_generation():
    with open(os.path.join(BACKEND, "services", "loop_engine.py"),
              encoding="utf-8") as fh:
        src = fh.read()
    i = src.index("exec_path_recheck")
    assert i < src.index("if not paths:", i)
