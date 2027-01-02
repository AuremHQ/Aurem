"""Call ledger (roadmap P0): every LLM call row says which layer made it,
whether it worked, and whether it was a Council call — so cost per layer
and the failed-call share can be MEASURED instead of guessed.

Rules under test: extra fields are additive (old callers unchanged), the
write never raises, and nothing secret / free-form (raw error text, prompt)
reaches the row.
"""
import asyncio
import importlib
import os
import sys

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

fields_mod = importlib.import_module("services.llm_ledger_fields")
breaker = importlib.import_module("services.llm_cost_breaker")


class _Coll:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    async def insert_one(self, doc):
        if self.fail:
            raise RuntimeError("mongo down")
        self.rows.append(doc)


class _DB:
    def __init__(self, fail=False):
        self.llm_cost_ledger = _Coll(fail)


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


# ── unit: outcome classification ────────────────────────────────────
@pytest.mark.parametrize("result,expected", [
    ({"ok": True, "content": "hi"}, "ok"),
    ({"ok": False, "error_code": "COST_CAP_REACHED"}, "capped"),
    ({"ok": False, "error_code": "COST_CAP_USER_MONTHLY"}, "capped"),
    ({"ok": False, "error": "timeout"}, "error"),
    ({"ok": False}, "error"),
    ({}, "error"),
    (None, "error"),
    ("not a dict", "error"),
])
def test_classify_outcome(result, expected):
    assert fields_mod.classify_outcome(result) == expected


# ── unit: council detection ─────────────────────────────────────────
@pytest.mark.parametrize("provider,expected", [
    ("deepseek-v3-council-c", True),
    ("glm-council-b", True),
    ("COUNCIL-ceo", True),
    ("claude-sonnet-pro-fallback", False),
    ("", False),
    (None, False),
])
def test_is_council(provider, expected):
    assert fields_mod.is_council(provider) is expected


# ── unit: field builder ─────────────────────────────────────────────
def test_build_fields_ok_call():
    f = fields_mod.build_fields(
        {"ok": True, "provider": "glm-x"}, phase_tag="EXECUTE",
        mode="code_fix", review_mode="pro", feature="loop")
    assert f == {"layer": "EXECUTE", "outcome": "ok", "council": False,
                 "mode": "code_fix", "review_mode": "pro", "error_code": None}


def test_build_fields_failed_council_call_keeps_only_code():
    f = fields_mod.build_fields(
        {"ok": False, "provider": "x-council-a", "error_code": "TIMEOUT",
         "error": "secret sk-abc123 leaked in message"},
        phase_tag=None, mode="code_fix", review_mode="pro", feature="plan")
    assert f["outcome"] == "error" and f["council"] is True
    assert f["error_code"] == "TIMEOUT"
    assert f["layer"] == "plan"          # falls back to feature when no phase
    assert "sk-abc123" not in repr(f)    # raw error text never stored


def test_build_fields_caps_lengths_and_casts_types():
    f = fields_mod.build_fields(
        {"ok": False, "error_code": "E" * 500}, phase_tag="P" * 500,
        mode=123, review_mode=["x"], feature=None)
    assert len(f["error_code"]) <= 64 and len(f["layer"]) <= 64
    assert isinstance(f["mode"], str) and isinstance(f["review_mode"], str)


def test_build_fields_unicode_and_none_inputs():
    f = fields_mod.build_fields(None, phase_tag="प्लान", mode=None,
                                review_mode=None, feature=None)
    assert f["layer"] == "प्लान" and f["outcome"] == "error"
    assert f["mode"] is None and f["review_mode"] is None


def test_build_fields_operator_injection_is_inert_string():
    f = fields_mod.build_fields({"ok": False, "error_code": {"$ne": 1}},
                                phase_tag={"$gt": ""}, mode="m",
                                review_mode="r", feature=None)
    assert isinstance(f["layer"], str) and isinstance(f["error_code"], str)
    assert not any(isinstance(v, dict) for v in f.values())


# ── unit: record_cost stays backward compatible and never raises ────
def test_record_cost_old_signature_unchanged():
    db = _DB()
    _run(breaker.record_cost(db, provider="p", cost_usd=0.01,
                             user_id="u", loop_id="l", model="m"))
    row = db.llm_cost_ledger.rows[0]
    assert row["provider"] == "p" and row["cost_usd"] == 0.01
    assert "outcome" not in row and "layer" not in row


def test_record_cost_stores_new_fields():
    db = _DB()
    _run(breaker.record_cost(db, provider="p", cost_usd=0.02, user_id="u",
                             loop_id="l", model="m",
                             extra={"layer": "EXECUTE", "outcome": "error",
                                    "council": True, "error_code": "X"}))
    row = db.llm_cost_ledger.rows[0]
    assert (row["layer"], row["outcome"], row["council"]) == ("EXECUTE", "error", True)


def test_record_cost_extra_cannot_overwrite_core_fields():
    db = _DB()
    _run(breaker.record_cost(db, provider="real", cost_usd=0.5, user_id="u",
                             loop_id="l", model="m",
                             extra={"cost_usd": 0.0, "provider": "fake",
                                    "user_id": "other", "ts": 0}))
    row = db.llm_cost_ledger.rows[0]
    assert row["cost_usd"] == 0.5 and row["provider"] == "real"
    assert row["user_id"] == "u" and row["ts"] != 0


def test_record_cost_write_failure_never_raises():
    _run(breaker.record_cost(_DB(fail=True), provider="p", cost_usd=1.0,
                             extra={"layer": "x"}))


def test_record_cost_none_db_is_noop():
    _run(breaker.record_cost(None, provider="p", cost_usd=1.0, extra={"a": 1}))


def test_record_cost_bad_extra_type_is_ignored():
    db = _DB()
    _run(breaker.record_cost(db, provider="p", cost_usd=0.1, extra="oops"))
    assert len(db.llm_cost_ledger.rows) == 1


# ── wiring: _meta.py passes the fields into record_cost ─────────────
def test_meta_wires_fields_into_record_cost():
    with open(os.path.join(BACKEND, "services", "llm", "_meta.py"),
              encoding="utf-8") as fh:
        src = fh.read()
    assert "build_fields" in src and "extra=" in src


def test_meta_drives_real_call_and_writes_outcome(monkeypatch):
    """Drive call_llm_with_meta itself with a failing inner call; the
    ledger row must carry outcome=error and the error code."""
    meta = importlib.import_module("services.llm._meta")
    db = _DB()
    import cto_services.db as dbmod
    monkeypatch.setattr(dbmod, "get_db", lambda: db)

    async def _inner(**kw):
        return {"ok": False, "provider": "x-council-a", "content": "",
                "error_code": "UPSTREAM_402", "error": "balance secret"}
    monkeypatch.setattr(meta, "_call_llm_with_meta_inner", _inner)
    import services.llm_cost_breaker as br

    async def _ok(*a, **k):
        return None
    monkeypatch.setattr(br, "assert_within_cap", _ok)
    monkeypatch.setattr(br, "assert_within_user_monthly_cap", _ok)
    res = _run(meta.call_llm_with_meta("sys", "usr", max_tokens=50,
                                       mode="code_fix", review_mode="pro"))
    assert res["ok"] is False
    rows = db.llm_cost_ledger.rows
    assert len(rows) == 1
    assert rows[0]["outcome"] == "error" and rows[0]["council"] is True
    assert rows[0]["error_code"] == "UPSTREAM_402"
    assert "balance secret" not in repr(rows[0])
