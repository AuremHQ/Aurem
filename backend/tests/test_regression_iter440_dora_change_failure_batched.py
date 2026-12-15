"""iter440: compute_dora ran 2 count_documents per deploy (rollback_attempts,
incidents) to get the change-failure rate -> 2N+ queries. It must use a
fixed number of queries and return the same numbers as the per-deploy rule:
a deploy is "failed" if a rollback or incident timestamp falls inside
[deploy.timestamp, deploy.timestamp + window] (ISO string comparison)."""
import random
from datetime import datetime, timedelta, timezone

import pytest

from services.dora_metrics import compute_dora


def _m(row, flt):
    for k, v in flt.items():
        val = row.get(k)
        if isinstance(v, dict):
            for op, bound in v.items():
                if op == "$gte" and not (isinstance(val, type(bound)) and val >= bound):
                    return False
                if op == "$lte" and not (isinstance(val, type(bound)) and val <= bound):
                    return False
                if op == "$ne" and val == bound:
                    return False
        elif val != v:
            return False
    return True


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, key, direction=1):
        self.rows = sorted(self.rows, key=lambda r: r.get(key), reverse=direction < 0)
        return self

    async def to_list(self, n):
        return self.rows if n is None else self.rows[:n]


class _Coll:
    def __init__(self, rows, counter, name):
        self.rows, self.counter, self.name = rows, counter, name

    def find(self, flt, proj=None):
        self.counter.append((self.name, "find"))
        return _Cur([dict(r) for r in self.rows if _m(r, flt)])

    async def count_documents(self, flt):
        self.counter.append((self.name, "count"))
        return sum(1 for r in self.rows if _m(r, flt))


class _DB:
    def __init__(self, deploys, rollbacks, incidents):
        self.calls = []
        self.deploy_events = _Coll(deploys, self.calls, "deploy_events")
        self.rollback_attempts = _Coll(rollbacks, self.calls, "rollback_attempts")
        self.incidents = _Coll(incidents, self.calls, "incidents")


def _iso(dt):
    return dt.isoformat()


def _world(n_deploys, seed=7):
    rnd = random.Random(seed)
    base = datetime.now(timezone.utc) - timedelta(days=20)
    deploys = [{"timestamp": _iso(base + timedelta(hours=i * 3)), "env": "production"}
               for i in range(n_deploys)]
    rollbacks = [{"timestamp": _iso(base + timedelta(hours=rnd.uniform(0, n_deploys * 3)))}
                 for _ in range(max(1, n_deploys // 8))]
    incidents = [{"detected_at_iso": _iso(base + timedelta(hours=rnd.uniform(0, n_deploys * 3))),
                  "status": "open"} for _ in range(max(1, n_deploys // 10))]
    return deploys, rollbacks, incidents


def _oracle(deploys, rollbacks, incidents, hours=24):
    failed = 0
    for d in deploys:
        s = d["timestamp"]
        e = (datetime.fromisoformat(s) + timedelta(hours=hours)).isoformat()
        rb = any(s <= r["timestamp"] <= e for r in rollbacks)
        inc = any(s <= i["detected_at_iso"] <= e for i in incidents)
        failed += bool(rb or inc)
    return round(failed / len(deploys) * 100, 1)


@pytest.mark.asyncio
async def test_fixed_query_count_for_200_deploys():
    db = _DB(*_world(200))
    await compute_dora(db, period_days=30)
    assert len(db.calls) <= 5, db.calls
    assert not [c for c in db.calls if c[1] == "count"]


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [1, 7, 60, 200])
async def test_change_failure_rate_matches_per_deploy_rule(n):
    deploys, rb, inc = _world(n)
    out = await compute_dora(_DB(deploys, rb, inc), period_days=30)
    assert out["change_failure_rate"]["pct"] == _oracle(deploys, rb, inc)


@pytest.mark.asyncio
async def test_no_deploys_gives_none_and_no_extra_queries():
    db = _DB([], [{"timestamp": "2026-01-01T00:00:00+00:00"}], [])
    out = await compute_dora(db, period_days=30)
    assert out["change_failure_rate"]["pct"] is None
    assert not [c for c in db.calls if c[0] in ("rollback_attempts",)]


@pytest.mark.asyncio
async def test_boundary_is_inclusive_on_both_ends():
    base = datetime.now(timezone.utc) - timedelta(days=2)
    s = _iso(base)
    e = _iso(base + timedelta(hours=24))
    for ts in (s, e):
        out = await compute_dora(
            _DB([{"timestamp": s, "env": "production"}], [{"timestamp": ts}], []),
            period_days=30)
        assert out["change_failure_rate"]["pct"] == 100.0
    just_after = _iso(base + timedelta(hours=24, seconds=1))
    out = await compute_dora(
        _DB([{"timestamp": s, "env": "production"}], [{"timestamp": just_after}], []),
        period_days=30)
    assert out["change_failure_rate"]["pct"] == 0.0


@pytest.mark.asyncio
async def test_non_string_timestamps_never_count():
    base = datetime.now(timezone.utc) - timedelta(days=2)
    s = _iso(base)
    bad = [{"timestamp": 12345}, {"timestamp": None}, {}]
    out = await compute_dora(
        _DB([{"timestamp": s, "env": "production"}], bad, []), period_days=30)
    assert out["change_failure_rate"]["pct"] == 0.0
