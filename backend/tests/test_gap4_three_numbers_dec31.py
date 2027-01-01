"""Gap 4 (F5 + A10) — teen number, average nahi (2026-12-31).

Before: the quality screen showed ONE blended "Quality avg" (a Mongo
``$avg`` of per-turn scores) and ``QualityMonitor._check_drift`` compared
two averages (``avg_recent`` / ``avg_prev``). One number hides whether the
problem is reliability, adoption or trust.

After: three separate parts — Reliability, Adoption, Trust — each with its
own counts, from ``core/quality_parts.py``; ``/admin/system-stats`` returns
``quality.parts`` and NO average field; drift alerts are per part.

The router tests reuse the repo's own in-process admin_analytics harness
(``client`` / ``fake_db`` fixtures from test_phase2c_admin_analytics_router).
"""
from __future__ import annotations

import importlib
import re
import time

import pytest

from tests import test_phase2c_admin_analytics_router as _harness

AUTH = _harness.AUTH


@pytest.fixture
def fake_db():
    return _harness._FakeDB()


@pytest.fixture
def client(fake_db):
    # the harness's own generator fixture, reused as-is
    yield from _harness.client.__wrapped__(fake_db)


def _qp():
    return importlib.import_module("core.quality_parts")


def _row(flags=(), session="s1", tenant="t1", ts=None):
    return {"flags": list(flags), "session_id": session, "tenant_id": tenant,
            "timestamp_ts": ts if ts is not None else time.time(), "score": 0.5}


_AVG_KEY = re.compile(r"avg|average|mean", re.IGNORECASE)


def _avg_keys(obj, path=""):
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _AVG_KEY.search(str(k)):
                found.append(f"{path}.{k}")
            found += _avg_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += _avg_keys(v, f"{path}[{i}]")
    return found


# ───────────────────────────── unit: summarize ────────────────────────────
class TestSummarize:
    def test_empty_is_not_measured_not_a_perfect_score(self):
        p = _qp().summarize([])
        assert p["reliability"] == {"turns": 0, "failed": 0, "ok_pct": None}
        assert p["trust"]["clean_pct"] is None
        assert p["adoption"] == {"turns": 0, "sessions": 0, "tenants": 0}

    def test_three_parts_exactly(self):
        p = _qp().summarize([_row()])
        assert set(p) >= {"reliability", "adoption", "trust"}
        assert set(p) - {"unclassified_flags"} == {
            "reliability", "adoption", "trust"}

    @pytest.mark.parametrize("flag", [
        "empty_response", "high_repetition", "empty_code_block",
        "agentic_too_short", "unexpected_refusal"])
    def test_reliability_flags(self, flag):
        p = _qp().summarize([_row([flag]), _row(), _row(), _row()])
        assert p["reliability"] == {"turns": 4, "failed": 1, "ok_pct": 75.0}
        assert p["trust"]["flagged"] == 0

    @pytest.mark.parametrize("flag", [
        "off_topic_no_overlap", "low_topical_overlap",
        "hallucination_signal:as an ai language model"])
    def test_trust_flags(self, flag):
        p = _qp().summarize([_row([flag]), _row()])
        assert p["trust"]["flagged"] == 1
        assert p["trust"]["clean_pct"] == 50.0
        assert p["trust"]["by_flag"] == {flag: 1}
        assert p["reliability"]["failed"] == 0

    def test_style_flag_is_neither_and_reported_as_unclassified(self):
        p = _qp().summarize([_row(["casual_too_long"]), _row()])
        assert p["reliability"]["failed"] == 0
        assert p["trust"]["flagged"] == 0
        assert p["unclassified_flags"] == {"casual_too_long": 1}

    def test_turn_with_both_kinds_counts_once_per_part(self):
        p = _qp().summarize([_row(["empty_response", "off_topic_no_overlap"])])
        assert p["reliability"]["failed"] == 1 and p["trust"]["flagged"] == 1
        assert p["reliability"]["turns"] == 1 and p["adoption"]["turns"] == 1

    def test_two_reliability_flags_on_one_turn_is_one_failed_turn(self):
        p = _qp().summarize([_row(["empty_response", "high_repetition"])])
        assert p["reliability"]["failed"] == 1

    def test_adoption_counts_distinct_sessions_and_tenants(self):
        rows = [_row(session="a", tenant="t1"), _row(session="a", tenant="t1"),
                _row(session="b", tenant="t2"), _row(session=None, tenant=None)]
        assert _qp().summarize(rows)["adoption"] == {
            "turns": 4, "sessions": 2, "tenants": 2}

    @pytest.mark.parametrize("bad", [{"$ne": None}, ["x"], 5, "", None])
    def test_non_string_ids_are_not_counted(self, bad):
        a = _qp().summarize([_row(session=bad, tenant=bad)])["adoption"]
        assert a == {"turns": 1, "sessions": 0, "tenants": 0}

    @pytest.mark.parametrize("flags", [None, "empty_response", 5, {"a": 1}])
    def test_bad_flags_container_is_treated_as_no_flags(self, flags):
        p = _qp().summarize([{"flags": flags, "session_id": "s"}])
        assert p["reliability"] == {"turns": 1, "failed": 0, "ok_pct": 100.0}

    def test_non_string_flag_entries_ignored(self):
        p = _qp().summarize([_row([None, 5, {"x": 1}, "empty_response"])])
        assert p["reliability"]["failed"] == 1

    def test_non_dict_rows_ignored(self):
        p = _qp().summarize([None, 5, "x", _row()])
        assert p["adoption"]["turns"] == 1

    def test_all_failed_and_all_ok_percentages(self):
        assert _qp().summarize([_row(["empty_response"])] * 3
                               )["reliability"]["ok_pct"] == 0.0
        assert _qp().summarize([_row()] * 3)["reliability"]["ok_pct"] == 100.0

    def test_rounding_one_decimal(self):
        p = _qp().summarize([_row(["empty_response"])] + [_row()] * 2)
        assert p["reliability"]["ok_pct"] == 66.7

    def test_by_flag_is_capped(self):
        rows = [_row([f"hallucination_signal:{i}"]) for i in range(100)]
        assert len(_qp().summarize(rows)["trust"]["by_flag"]) <= 20

    def test_unicode_flag_and_ids(self):
        p = _qp().summarize([_row(["hallucination_signal:ਗਲਤ"], session="ਸੈਸ਼ਨ")])
        assert p["trust"]["flagged"] == 1 and p["adoption"]["sessions"] == 1

    def test_large_input(self):
        rows = [_row(["empty_response"] if i % 2 else [], session=f"s{i}")
                for i in range(10_000)]
        p = _qp().summarize(rows)
        assert p["reliability"]["failed"] == 5000
        assert p["adoption"]["sessions"] == 10_000

    def test_output_has_no_average_field_anywhere(self):
        p = _qp().summarize([_row(["empty_response", "off_topic_no_overlap"]),
                             _row(["casual_too_long"]), _row()])
        assert _avg_keys(p) == []

    def test_does_not_mutate_input(self):
        rows = [_row(["empty_response"])]
        before = repr(rows)
        _qp().summarize(rows)
        assert repr(rows) == before


class TestPartRate:
    def test_none_when_no_rows(self):
        assert _qp().part_rate([], "reliability") is None

    def test_fraction_ok(self):
        rows = [_row(["empty_response"]), _row(), _row(), _row()]
        assert _qp().part_rate(rows, "reliability") == 0.75
        assert _qp().part_rate(rows, "trust") == 1.0

    def test_unknown_part_raises(self):
        with pytest.raises(ValueError):
            _qp().part_rate([_row()], "speed")


# ─────────────────────── QualityMonitor drift per part ───────────────────────
class _Cur:
    def __init__(self, rows):
        self._rows = rows

    async def to_list(self, n):
        return self._rows[:n]


class _QS:
    def __init__(self, rows):
        self.rows = rows

    def find(self, _q, sort=None, limit=None):
        return _Cur(self.rows)


class _QA:
    def __init__(self):
        self.docs = []

    async def insert_one(self, doc):
        self.docs.append(doc)


class _DriftDB:
    def __init__(self, rows):
        self.quality_scores = _QS(rows)
        self.quality_alerts = _QA()


def _rows(recent_flags, prev_flags, n_recent=10, n_prev=40):
    # newest first, as the monitor reads them
    return ([_row(recent_flags) for _ in range(n_recent)]
            + [_row(prev_flags) for _ in range(n_prev)])


class TestDriftPerPart:
    async def test_reliability_drop_alerts_reliability_only(self):
        from core.quality_monitor import QualityMonitor
        db = _DriftDB(_rows(["empty_response"], []))
        await QualityMonitor(db)._check_drift("t1")
        assert len(db.quality_alerts.docs) == 1
        a = db.quality_alerts.docs[0]
        assert a["part"] == "reliability" and a["alert_type"] == "quality_drift"
        assert a["rate_recent"] == 0.0 and a["rate_prev"] == 1.0
        assert a["drop"] == 1.0
        assert _avg_keys(a) == []

    async def test_trust_drop_alerts_trust_only(self):
        from core.quality_monitor import QualityMonitor
        db = _DriftDB(_rows(["off_topic_no_overlap"], []))
        await QualityMonitor(db)._check_drift("t1")
        assert [a["part"] for a in db.quality_alerts.docs] == ["trust"]

    async def test_both_parts_can_alert_separately(self):
        from core.quality_monitor import QualityMonitor
        db = _DriftDB(_rows(["empty_response", "off_topic_no_overlap"], []))
        await QualityMonitor(db)._check_drift("t1")
        assert sorted(a["part"] for a in db.quality_alerts.docs) == [
            "reliability", "trust"]

    async def test_no_drift_no_alert(self):
        from core.quality_monitor import QualityMonitor
        db = _DriftDB(_rows([], []))
        await QualityMonitor(db)._check_drift("t1")
        assert db.quality_alerts.docs == []

    async def test_drop_of_ten_points_is_below_the_trigger(self):
        from core.quality_monitor import QualityMonitor
        rows = [_row(["empty_response"])] + [_row() for _ in range(9)]
        rows += [_row() for _ in range(40)]
        db = _DriftDB(rows)
        await QualityMonitor(db)._check_drift("t1")
        assert db.quality_alerts.docs == []

    async def test_fewer_than_twenty_rows_never_alerts(self):
        from core.quality_monitor import QualityMonitor
        db = _DriftDB(_rows(["empty_response"], [], n_recent=10, n_prev=9))
        await QualityMonitor(db)._check_drift("t1")
        assert db.quality_alerts.docs == []

    async def test_no_tenant_is_a_noop(self):
        from core.quality_monitor import QualityMonitor
        db = _DriftDB(_rows(["empty_response"], []))
        await QualityMonitor(db)._check_drift(None)
        assert db.quality_alerts.docs == []


# ───────────────── integration: /admin/system-stats, real router ─────────────
class TestSystemStatsQuality:
    def _get(self, client, **params):
        r = client.get("/api/aurem-dev/admin/system-stats", headers=AUTH,
                       params={"window_hours": 24, **params})
        assert r.status_code == 200, r.text
        return r.json()

    def test_json_has_three_parts_and_zero_average_fields(self, client, fake_db):
        fake_db.quality_scores.rows += [
            _row(["empty_response"], session="a"),
            _row(["off_topic_no_overlap"], session="b"),
            _row([], session="b"), _row([], session="c"),
        ]
        q = self._get(client)["quality"]
        assert set(q["parts"]) - {"unclassified_flags"} == {
            "reliability", "adoption", "trust"}
        assert q["parts"]["reliability"] == {
            "turns": 4, "failed": 1, "ok_pct": 75.0}
        assert q["parts"]["trust"]["flagged"] == 1
        assert q["parts"]["adoption"]["sessions"] == 3
        assert _avg_keys(q) == []
        assert "avg_score_24h" not in q

    def test_empty_window_reports_not_measured(self, client):
        q = self._get(client)["quality"]
        assert q["parts"]["reliability"]["ok_pct"] is None
        assert q["parts"]["trust"]["clean_pct"] is None
        assert q["parts"]["adoption"]["turns"] == 0

    def test_rows_outside_window_are_excluded(self, client, fake_db):
        old = time.time() - 10 * 86400
        fake_db.quality_scores.rows += [_row(["empty_response"], ts=old),
                                        _row([])]
        q = self._get(client)["quality"]
        assert q["parts"]["reliability"]["turns"] == 1

    def test_drift_alerts_count_still_reported(self, client, fake_db):
        fake_db.quality_scores.rows.append(_row([]))
        fake_db.quality_alerts.rows += [{"acknowledged": False},
                                        {"acknowledged": True}]
        assert self._get(client)["quality"]["drift_alerts_unacked"] == 1

    def test_unauthenticated_is_401(self, client):
        assert client.get("/api/aurem-dev/admin/system-stats").status_code == 401

    def test_bad_window_is_rejected_not_executed(self, client):
        r = client.get("/api/aurem-dev/admin/system-stats", headers=AUTH,
                       params={"window_hours": "abc"})
        assert r.status_code == 422

    def test_no_raw_exception_text_in_body(self, client, fake_db):
        fake_db.quality_scores.rows.append(_row(["empty_response"]))
        body = client.get("/api/aurem-dev/admin/system-stats",
                          headers=AUTH).text
        for leak in ("Traceback", "KeyError", "TypeError"):
            assert leak not in body

    def test_other_keys_of_system_stats_unchanged(self, client):
        body = self._get(client)
        for key in ("parliament", "tool_router", "intent_gateway",
                    "syntax_gate", "quality"):
            assert key in body
        assert set(body["quality"]) >= {
            "parts", "low_score_count", "drift_alerts_unacked", "top_flags"}
