"""ORA speed plan, Phase 0: compute_blocker_report.

Behavioural tests over an in-memory fake Mongo (no source grepping).
The report must cover ALL real loops (not only completed ones), report
failure reasons, self-heal restarts and 'file too large' stats, never
guess missing values, and never write."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from services.loop_speed_diagnostic import compute_blocker_report

NOW = datetime.now(UTC)


def _match(doc, query):
    for key, cond in query.items():
        val = doc.get(key)
        if isinstance(cond, dict):
            if "$gte" in cond and not (val is not None and val >= cond["$gte"]):
                return False
            if "$in" in cond and val not in cond["$in"]:
                return False
        elif val != cond:
            return False
    return True


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, spec):
        key, direction = spec[0]
        self._docs.sort(key=lambda d: d.get(key) or datetime.min.replace(
            tzinfo=UTC), reverse=direction < 0)
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __aiter__(self):
        async def gen():
            for d in self._docs:
                yield d
        return gen()


class _Coll:
    def __init__(self, docs):
        self.docs = docs
        self.writes = 0

    def find(self, query=None, projection=None):
        return _Cursor(d for d in self.docs if _match(d, query or {}))

    async def insert_one(self, *_a, **_k):
        self.writes += 1

    update_one = delete_one = insert_one


class _Db:
    def __init__(self, sessions=(), events=(), runlog=()):
        self.loop_sessions = _Coll(list(sessions))
        self.loop_events = _Coll(list(events))
        self.loop_run_log = _Coll(list(runlog))


def _s(lid, state, user="u1", reason=None, age_days=1):
    d = {"loop_id": lid, "state": state, "user_id": user,
         "updated_at": NOW - timedelta(days=age_days)}
    if reason:
        d["resume_reason"] = reason
    return d


def _run(db, **kw):
    return asyncio.run(compute_blocker_report(db, **kw))


def test_empty_window_is_honest_not_zero_confidence():
    r = _run(_Db())
    assert r["ok"] is True
    assert r["sample_size"] == 0 and r["sample_too_small"] is True
    assert r["completion_pct"] == 0.0
    assert r["file_too_large"]["bytes_p50"] is None
    assert r["file_too_large"]["bytes_max"] is None
    assert r["file_too_large"]["ceiling_bytes"] is None


def test_counts_all_states_not_only_completed():
    db = _Db([_s("a", "completed"), _s("b", "completed"),
              _s("c", "failed", reason="total_budget_exceeded"),
              _s("d", "failed", reason="total_budget_exceeded"),
              _s("e", "failed", reason="worker_restart_mid_loop"),
              _s("f", "failed"), _s("g", "cancelled")])
    r = _run(db)
    assert r["sample_size"] == 7
    assert r["loops_by_state"] == {"completed": 2, "failed": 4,
                                   "cancelled": 1}
    assert r["completion_pct"] == round(100 * 2 / 7, 1)
    assert r["failed_by_reason"] == {"total_budget_exceeded": 2,
                                     "worker_restart_mid_loop": 1,
                                     "no_reason_recorded": 1}


def test_excludes_test_users_and_old_loops():
    db = _Db([_s("a", "completed"),
              _s("b", "failed", user="test_x"),
              _s("c", "failed", user="e2e_y"),
              _s("d", "failed", user="founder_z"),
              _s("e", "failed", user="dogfood_q"),
              _s("f", "failed", user=None),
              _s("g", "failed", age_days=45)])
    r = _run(db, window_days=30)
    assert r["sample_size"] == 1
    assert r["loops_by_state"] == {"completed": 1}


def test_self_heal_restart_counted_per_loop_not_per_event():
    db = _Db([_s("a", "completed"), _s("b", "completed"), _s("c", "failed")],
             events=[{"loop_id": "a", "state": "self_healing"},
                     {"loop_id": "a", "state": "self_healing"},
                     {"loop_id": "c", "state": "self_healing"},
                     {"loop_id": "b", "state": "executing"},
                     {"loop_id": "zzz", "state": "self_healing"}])
    r = _run(db)
    assert r["loops_with_self_heal_restart"] == 2
    assert r["self_heal_restart_pct"] == round(100 * 2 / 3, 1)


def test_file_too_large_stats_and_top_paths():
    runlog = [
        {"loop_id": "a", "kind": "executor_file_too_large",
         "path": "src/Big.jsx", "bytes": 100_000, "ceiling": 96_000},
        {"loop_id": "a", "kind": "executor_file_too_large",
         "path": "src/Big.jsx", "bytes": 120_000, "ceiling": 96_000},
        {"loop_id": "b", "kind": "executor_file_too_large",
         "path": "api/huge.py", "bytes": 300_000, "ceiling": 96_000},
        {"loop_id": "b", "kind": "something_else", "path": "x",
         "bytes": 9},
        {"loop_id": "other", "kind": "executor_file_too_large",
         "path": "not/in/window.py", "bytes": 500_000, "ceiling": 96_000},
    ]
    db = _Db([_s("a", "failed"), _s("b", "failed"), _s("c", "completed")],
             runlog=runlog)
    ftl = _run(db)["file_too_large"]
    assert ftl["events"] == 3
    assert ftl["loops_affected"] == 2
    assert ftl["loops_affected_pct"] == round(100 * 2 / 3, 1)
    assert ftl["bytes_p50"] == 120_000.0
    assert ftl["bytes_max"] == 300_000.0
    assert ftl["ceiling_bytes"] == 96_000
    assert ftl["top_paths"][0] == {"path": "src/Big.jsx", "events": 2}
    assert {p["path"] for p in ftl["top_paths"]} == {"src/Big.jsx",
                                                     "api/huge.py"}


def test_malformed_rows_do_not_crash_or_poison_stats():
    runlog = [{"loop_id": "a", "kind": "executor_file_too_large",
               "path": None, "bytes": "NaN"},
              {"loop_id": "a", "kind": "executor_file_too_large",
               "path": "ok.py", "bytes": 200_000, "ceiling": "x"}]
    db = _Db([_s("a", "failed")], runlog=runlog)
    ftl = _run(db)["file_too_large"]
    assert ftl["events"] == 1  # only the numeric byte count is a size sample
    assert ftl["bytes_max"] == 200_000.0
    assert ftl["ceiling_bytes"] is None


def test_report_is_read_only_and_states_what_it_cannot_measure():
    db = _Db([_s("a", "completed")], events=[{"loop_id": "a",
                                              "state": "self_healing"}])
    r = _run(db)
    assert (db.loop_sessions.writes, db.loop_events.writes,
            db.loop_run_log.writes) == (0, 0, 0)
    joined = " ".join(r["notes"])
    assert "NOT MEASURED" in joined
    assert "ALL real loops" in joined


def test_session_cap_bounds_the_work():
    db = _Db([_s(f"l{i}", "completed") for i in range(700)])
    assert _run(db)["sample_size"] == 500
