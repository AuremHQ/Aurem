"""iter447 — prod showed loop_outcomes with only `_id_`: the four ensure_indexes
calls shared one try/except, and index-conflict errors were logged at DEBUG, so
one early conflict silently skipped every later collection. Each step now runs
on its own and failures are reported."""
import logging

import pytest

from services.db_indexes import run_index_steps


@pytest.mark.asyncio
async def test_one_failing_step_does_not_skip_the_rest():
    ran = []

    async def ok(name):
        async def _f(db):
            ran.append(name)
        return _f

    async def boom(db):
        ran.append("boom")
        raise RuntimeError("IndexOptionsConflict code': 85")

    steps = [("a", await ok("a")), ("b", boom), ("c", await ok("c")), ("d", await ok("d"))]
    res = await run_index_steps(object(), steps)
    assert ran == ["a", "boom", "c", "d"]
    assert res == {"a": "ok", "b": "error", "c": "ok", "d": "ok"}


@pytest.mark.asyncio
async def test_failures_are_logged_at_warning_with_the_step_name(caplog):
    async def boom(db):
        raise RuntimeError("IndexKeySpecsConflict code': 86")

    with caplog.at_level(logging.DEBUG):
        await run_index_steps(object(), [("loop_outcomes", boom)])
    recs = [r for r in caplog.records if "loop_outcomes" in r.getMessage()]
    assert recs and all(r.levelno >= logging.WARNING for r in recs)


@pytest.mark.asyncio
async def test_all_ok_and_empty():
    async def ok(db):
        return None
    assert await run_index_steps(object(), [("x", ok)]) == {"x": "ok"}
    assert await run_index_steps(object(), []) == {}


@pytest.mark.asyncio
async def test_loop_outcomes_creates_remaining_indexes_when_unique_commit_sha_fails():
    from services import loop_outcomes as lo

    created = []

    class _C:
        async def create_index(self, spec, **kw):
            if spec == "commit_sha":
                raise RuntimeError("E11000 duplicate key")
            created.append(spec if isinstance(spec, str) else tuple(spec))

    class _DB:
        def __getitem__(self, _):
            return _C()

    await lo.ensure_indexes(_DB())
    assert "ship_branch" in created and "project_id" in created and "shipped_at" in created
