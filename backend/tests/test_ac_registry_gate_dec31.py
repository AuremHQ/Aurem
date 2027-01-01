"""AC REGISTRY gate (2026-12-31, Teji order — Dot ke teen gate Ora par).

Pehle: plan ke acceptance criteria free-text strings the
(loop_task_specs.acceptance_criteria: list[str]) — machine-checkable
0, ship-time par sirf LLM judge. Baad: Lead (planner) sirf registry
check types emit kar sakta hai; type na ho / registry se bahar ho to
AC planning me hi reject. Manual cap 2/task, bina human sign-off
UNVERIFIED aur task PROVEN nahi. Dry-run FAIL/NOT_RUN script error
nahi hai — verdict table hai.
"""
import asyncio
import hashlib
import json
import sys
import types

import pytest

from services.ac_registry import (
    CHECK_TYPES,
    MANUAL_CAP,
    dry_run,
    evaluate,
    machine_checkable_count,
    validate_acceptance_criteria,
)

SHA = hashlib.sha256(b"PIN_RESET_OK\n").hexdigest()

# Fixture task: "PIN reset flow fix karo" — 12 AC.
LEGACY_12 = [
    "PIN reset screen khule", "galat PIN par error dikhe",
    "sahi PIN par home khule", "tests pass hon", "API 200 de",
    "config file sahi ho", "purana TODO hate", "coverage badhe",
    "lint saaf ho", "README update ho", "user ko achha lage",
    "design sundar ho",
]

TYPED_12 = [
    {"id": "ac1", "text": "PIN reset tests pass",
     "check": {"type": "tests_pass",
               "command": ["pytest", "tests/test_pin.py", "-q"]}},
    {"id": "ac2", "text": "reset screen file exists",
     "check": {"type": "file_exists", "path": "lib/reset_screen.dart"}},
    {"id": "ac3", "text": "marker file exact content",
     "check": {"type": "file_sha", "path": "lib/marker.txt",
               "sha256": SHA}},
    {"id": "ac4", "text": "lint clean",
     "check": {"type": "command_exit",
               "command": ["ruff", "check", "lib"], "expect_exit": 0}},
    {"id": "ac5", "text": "health API 200",
     "check": {"type": "http_status",
               "url": "https://api.example.com/health",
               "expect_status": 200}},
    {"id": "ac6", "text": "no TODO left in reset flow",
     "check": {"type": "grep_count", "path": "lib/reset_screen.dart",
               "pattern": "TODO", "op": "==", "value": 0}},
    {"id": "ac7", "text": "reset handler wired at least twice",
     "check": {"type": "grep_count", "path": "lib/reset_screen.dart",
               "pattern": "onReset", "op": ">=", "value": 2}},
    {"id": "ac8", "text": "coverage at least 80",
     "check": {"type": "metric_threshold", "metric": "coverage_pct",
               "op": ">=", "value": 80}},
    {"id": "ac9", "text": "config matches schema",
     "check": {"type": "json_schema", "path": "config.json",
               "schema": {"type": "object", "required": ["pin_length"],
                          "properties": {
                              "pin_length": {"type": "integer"}}}}},
    {"id": "ac10", "text": "README exists",
     "check": {"type": "file_exists", "path": "README.md"}},
    {"id": "ac11", "text": "user ko flow achha lage",
     "check": {"type": "manual"}},
    {"id": "ac12", "text": "design sundar ho",
     "check": {"type": "manual"}},
]

GOOD_CTX = {
    "files": {
        "lib/reset_screen.dart": "onReset(); onReset();\n",
        "lib/marker.txt": "PIN_RESET_OK\n",
        "config.json": json.dumps({"pin_length": 4}),
        "README.md": "# hi\n",
    },
    "command_runner": lambda cmd: 0,
    "http_get": lambda url: 200,
    "metrics": {"coverage_pct": 87.5},
}


def test_registry_has_exactly_the_8_dot_types():
    assert set(CHECK_TYPES) == {
        "tests_pass", "file_exists", "file_sha", "command_exit",
        "http_status", "grep_count", "metric_threshold", "json_schema",
    }
    assert MANUAL_CAP == 2


def test_fixture_12_ac_machine_checkable_pehle_0_baad_10():
    assert machine_checkable_count(LEGACY_12) == 0
    assert machine_checkable_count(TYPED_12) == 10
    res = validate_acceptance_criteria(TYPED_12)
    assert res["ok"], res["errors"]
    assert res["machine_count"] == 10 and res["manual_count"] == 2


def test_untyped_or_unknown_type_ac_rejected_in_planning():
    for bad in (
        ["tests pass hon"],                                  # no type
        [{"text": "x", "check": {"type": "vibes"}}],         # not registry
        [{"text": "x"}],                                     # no check
        [],                                                  # empty
        [{"text": "x", "check": {"type": "file_exists"}}],   # missing param
        [{"text": "x", "check": {"type": "grep_count", "path": "a",
                                 "pattern": "[", "op": "==",
                                 "value": 0}}],              # bad regex
        [{"id": "a", "text": "x",
          "check": {"type": "file_exists", "path": "a"}},
         {"id": "a", "text": "y",
          "check": {"type": "file_exists", "path": "b"}}],   # dup id
    ):
        res = validate_acceptance_criteria(bad)
        assert res["ok"] is False and res["errors"], bad


def test_manual_cap_2_per_task():
    three = TYPED_12 + [{"id": "ac13", "text": "ek aur manual",
                         "check": {"type": "manual"}}]
    res = validate_acceptance_criteria(three)
    assert res["ok"] is False
    assert any("manual" in e for e in res["errors"])


def test_dry_run_fail_and_not_run_are_verdicts_not_script_errors():
    # Kaam se pehle: files nahi, runner nahi — dry-run raise nahi karega.
    table = dry_run(TYPED_12, {"files": {}})
    statuses = {r["id"]: r["status"] for r in table["rows"]}
    assert statuses["ac2"] == "FAIL"        # file missing
    assert statuses["ac1"] == "NOT_RUN"     # no command runner
    assert statuses["ac5"] == "NOT_RUN"     # no http getter
    assert statuses["ac11"] == "UNVERIFIED"  # manual, no sign-off
    assert table["proven"] is False


def test_verdict_table_after_work_manual_blocks_proven_until_signoff():
    table = evaluate(TYPED_12, GOOD_CTX)
    assert [r["status"] for r in table["rows"][:10]] == ["PASS"] * 10
    assert [r["status"] for r in table["rows"][10:]] == ["UNVERIFIED"] * 2
    assert table["proven"] is False        # sign-off bina PROVEN nahi
    signed = evaluate(TYPED_12, GOOD_CTX, human_signoffs={
        "ac11": {"by": "teji", "at": "2026-12-31T20:00:00Z"},
        "ac12": {"by": "teji", "at": "2026-12-31T20:01:00Z"},
    })
    assert [r["status"] for r in signed["rows"][10:]] == ["PASS"] * 2
    assert signed["proven"] is True


def test_each_machine_type_can_fail():
    ctx = dict(GOOD_CTX)
    ctx["files"] = dict(GOOD_CTX["files"],
                        **{"lib/marker.txt": "WRONG\n",
                           "config.json": json.dumps({"pin_length": "4"}),
                           "lib/reset_screen.dart": "TODO onReset\n"})
    ctx["command_runner"] = lambda cmd: 1
    ctx["http_get"] = lambda url: 500
    ctx["metrics"] = {"coverage_pct": 40}
    table = evaluate(TYPED_12, ctx)
    by_id = {r["id"]: r["status"] for r in table["rows"]}
    for ac in ("ac1", "ac3", "ac4", "ac5", "ac6", "ac7", "ac8", "ac9"):
        assert by_id[ac] == "FAIL", (ac, by_id)
    assert by_id["ac2"] == "PASS" and by_id["ac10"] == "PASS"
    assert table["proven"] is False


# ── Planning gate: _generate_plan ────────────────────────────────────

def _stub_planner(monkeypatch, contents):
    llm = types.ModuleType("services.llm")
    calls = {"sys": [], "user": []}

    async def call_llm_with_meta(sys_msg, user_msg, **k):
        calls["sys"].append(sys_msg)
        calls["user"].append(user_msg)
        idx = min(len(calls["sys"]) - 1, len(contents) - 1)
        return {"ok": True, "content": contents[idx]}

    llm.call_llm_with_meta = call_llm_with_meta
    identity = types.ModuleType("services.identity")
    identity.OR_IDENTITY = "You are ORA."
    monkeypatch.setitem(sys.modules, "services.llm", llm)
    monkeypatch.setitem(sys.modules, "services.identity", identity)
    return calls


_PLAN_NO_AC = json.dumps({
    "title": "Fix PIN", "files_to_change": ["lib/reset_screen.dart"],
    "bullets": ["fix it"], "estimated_time": "~3 minutes"})
_PLAN_TYPED = json.dumps({
    "title": "Fix PIN", "files_to_change": ["lib/reset_screen.dart"],
    "bullets": ["fix it"], "estimated_time": "~3 minutes",
    "acceptance_criteria": TYPED_12})


def test_planner_prompt_lists_registry_types(monkeypatch):
    from services.loop_engine_plan import _generate_plan
    calls = _stub_planner(monkeypatch, [_PLAN_TYPED])
    plan = asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))
    assert plan["acceptance_criteria"] == TYPED_12
    for t in CHECK_TYPES:
        assert t in calls["sys"][0], t


def test_plan_without_typed_ac_rejected_after_repair(monkeypatch):
    from services.loop_engine_plan import _generate_plan
    calls = _stub_planner(monkeypatch, [_PLAN_NO_AC, _PLAN_NO_AC])
    with pytest.raises(RuntimeError, match="acceptance"):
        asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))
    assert len(calls["sys"]) == 2          # ek repair retry mila
    assert "acceptance" in calls["user"][1].lower()


def test_plan_with_bad_ac_repaired_once_then_accepted(monkeypatch):
    from services.loop_engine_plan import _generate_plan
    bad = json.dumps({
        "title": "Fix PIN", "files_to_change": ["a.dart"],
        "bullets": ["x"], "estimated_time": "?",
        "acceptance_criteria": [{"text": "achha lage",
                                 "check": {"type": "vibes"}}]})
    _stub_planner(monkeypatch, [bad, _PLAN_TYPED])
    plan = asyncio.run(_generate_plan("u1", None, "Fix the PIN flow"))
    assert plan["acceptance_criteria"] == TYPED_12


# ── Freeze: typed AC WORM spec me store ──────────────────────────────

class _Coll:
    def __init__(self):
        self.rows = []

    async def find_one(self, q):
        for r in self.rows:
            if all(r.get(k) == v for k, v in q.items()):
                return dict(r)
        return None

    async def insert_one(self, row):
        self.rows.append(dict(row))


def test_freeze_stores_typed_criteria_and_summary():
    from services import loop_task_specs as lts
    db = {"loop_task_specs": _Coll()}
    plan = {"files_to_change": ["lib/reset_screen.dart"],
            "bullets": ["fix"], "acceptance_criteria": TYPED_12}
    row = asyncio.run(lts.freeze(
        db, loop_id="l1", task_id=None, user_id="u1", project_id=None,
        user_message="Fix PIN", plan=plan))
    assert row["acceptance_criteria_typed"] == TYPED_12
    assert row["ac_summary"] == {"machine_count": 10, "manual_count": 2,
                                 "total": 12}
    assert row["acceptance_criteria"]        # legacy list ab bhi hai


def test_freeze_legacy_plan_unchanged():
    from services import loop_task_specs as lts
    db = {"loop_task_specs": _Coll()}
    row = asyncio.run(lts.freeze(
        db, loop_id="l2", task_id=None, user_id="u1", project_id=None,
        user_message="Fix PIN", plan="- criterion one here\n"))
    assert "acceptance_criteria_typed" not in row


# ── Verifier: machine FAIL = deterministic no, table row me ─────────

def test_verifier_machine_fail_is_no_without_llm(monkeypatch):
    import services.loop_independent_verifier as liv
    spec = {"original_task": "Fix PIN", "user_id": "u1",
            "project_id": None, "acceptance_criteria": LEGACY_12,
            "acceptance_criteria_typed": TYPED_12}

    async def fake_get_spec(db, loop_id):
        return spec

    async def exploding_llm(*a, **k):
        raise AssertionError("LLM must not run when a machine check FAILs")

    monkeypatch.setattr(liv, "_get_spec", fake_get_spec)
    monkeypatch.setattr(liv, "_one_shot", exploding_llm)
    db = {"loop_verification_log": _Coll()}
    files = [{"path": "lib/reset_screen.dart",
              "content": "TODO still here\n"}]
    row = asyncio.run(liv.verify(db, loop_id="l1", files=files))
    assert row["verdict"] == "no"
    assert row["ac_proven"] is False
    by_id = {r["id"]: r["status"] for r in row["ac_verdict_table"]}
    assert by_id["ac6"] == "FAIL"
    assert by_id["ac1"] == "NOT_RUN"       # runner verifier ke paas nahi
    assert by_id["ac11"] == "UNVERIFIED"
