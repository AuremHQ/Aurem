"""iter439: persist_findings_to_backlog read one existing row per finding
(N+1). It must do ONE batched read and keep the exact old semantics:
exposure_count +1 per sighting capped at 4, aged-out rows untouched,
low/info excluded, duplicate ids inside one scan counted sequentially,
other users' / projects' rows never leak in.
"""
import pytest

from services import loop_full_scan
from services.loop_full_scan import persist_findings_to_backlog


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def __aiter__(self):
        self._it = iter(self._rows)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


def _match(row, flt):
    for k, v in flt.items():
        if isinstance(v, dict) and "$in" in v:
            if row.get(k) not in v["$in"]:
                return False
        elif row.get(k) != v:
            return False
    return True


class _FakeFindings:
    def __init__(self, rows=None, find_raises=False):
        self.rows = list(rows or [])
        self.reads = 0
        self.writes = 0
        self.find_raises = find_raises

    def find(self, flt, proj=None):
        self.reads += 1
        if self.find_raises:
            raise RuntimeError("boom")
        return _Cursor([dict(r) for r in self.rows if _match(r, flt)])

    async def find_one(self, flt, projection=None):
        self.reads += 1
        for r in self.rows:
            if _match(r, flt):
                return dict(r)
        return None

    async def update_one(self, flt, upd, upsert=False):
        self.writes += 1
        for r in self.rows:
            if _match(r, flt):
                r.update(upd.get("$set", {}))
                return
        if upsert:
            row = dict(flt)
            row.update(upd.get("$setOnInsert", {}))
            row.update(upd.get("$set", {}))
            self.rows.append(row)


class _FakeDB:
    def __init__(self, **kw):
        self.cto_open_findings = _FakeFindings(**kw)


def _f(i, sev="high"):
    return {"scanner": "s", "rule_id": f"rule_{i}", "severity": sev,
            "file": f"app/f{i}.py", "line": i, "title": "t", "message": "m"}


def _row(db, fid=None, **kw):
    for r in db.cto_open_findings.rows:
        if fid is None or r["finding_id"] == fid:
            return r


@pytest.mark.asyncio
async def test_one_read_for_fifty_findings():
    db = _FakeDB()
    n = await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[_f(i) for i in range(50)])
    assert n == 50
    assert db.cto_open_findings.reads == 1, db.cto_open_findings.reads


@pytest.mark.asyncio
async def test_exposure_increments_and_caps_at_four():
    db = _FakeDB()
    for _ in range(7):
        await persist_findings_to_backlog(
            db, user_id="u1", project_id="p1", findings=[_f(1)])
    assert _row(db)["exposure_count"] == 4


@pytest.mark.asyncio
async def test_aged_out_row_is_left_alone():
    db = _FakeDB()
    await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[_f(1)])
    _row(db)["status"] = "aged-out"
    _row(db)["exposure_count"] = 4
    n = await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[_f(1)])
    assert n == 0
    assert _row(db)["status"] == "aged-out"


@pytest.mark.asyncio
async def test_low_and_info_excluded_medium_kept():
    db = _FakeDB()
    n = await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1",
        findings=[_f(1, "low"), _f(2, "info"), _f(3, "medium")])
    assert n == 1
    assert len(db.cto_open_findings.rows) == 1


@pytest.mark.asyncio
async def test_same_finding_twice_in_one_scan_counts_sequentially():
    db = _FakeDB()
    n = await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[_f(1), _f(1)])
    assert n == 2
    assert _row(db)["exposure_count"] == 2


@pytest.mark.asyncio
async def test_other_users_and_projects_rows_do_not_leak_in():
    db = _FakeDB()
    await persist_findings_to_backlog(
        db, user_id="u2", project_id="p1", findings=[_f(1)])
    await persist_findings_to_backlog(
        db, user_id="u1", project_id="p9", findings=[_f(1)])
    await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[_f(1)])
    mine = [r for r in db.cto_open_findings.rows
            if r["user_id"] == "u1" and r["project_id"] == "p1"]
    assert len(mine) == 1 and mine[0]["exposure_count"] == 1


@pytest.mark.asyncio
async def test_batched_read_failure_falls_back_to_per_finding_reads():
    db = _FakeDB(find_raises=True)
    n = await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[_f(1), _f(2)])
    assert n == 2
    assert len(db.cto_open_findings.rows) == 2


@pytest.mark.asyncio
async def test_empty_and_all_excluded_do_no_reads():
    db = _FakeDB()
    assert await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[]) == 0
    assert await persist_findings_to_backlog(
        db, user_id="u1", project_id="p1", findings=[_f(1, "low")]) == 0
    assert db.cto_open_findings.reads == 0
