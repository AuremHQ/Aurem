"""iter438: every field these hot-path queries filter on has an index
that LEADS with that field (a compound index only serves its first key).

Audit 2026-12-14 found four queries with no usable index:
  cto_payments.session_id              (payments.py:539/579, pending_action.py:739;
                                        index existed only on stripe_session_id)
  first_scan_results.project_id        (onboarding_first_scan.py:54/103/135)
  aurem_cto_deploy_runs.run_id         (routers/deploy.py:441/452/463)
  loop_outcomes.ship_branch            (loop_safety.py:991/1020)
"""
import pytest

from scripts.init_prod_collections import init_prod_collections
from services import loop_outcomes


class _FakeColl:
    def __init__(self):
        self.indexes = []   # list of (keys tuple, opts dict)

    def with_options(self, **kw):
        return self

    async def insert_one(self, doc):
        return None

    async def update_one(self, *a, **kw):
        return type("R", (), {"modified_count": 0, "upserted_id": None})()

    async def delete_one(self, q):
        return type("R", (), {"deleted_count": 0})()

    async def create_index(self, keys, **opts):
        if isinstance(keys, str):
            keys = [(keys, 1)]
        self.indexes.append((tuple(tuple(k) for k in keys), opts))
        return "ok"

    def leading_fields(self):
        return {k[0][0] for k, _ in self.indexes}


class _FakeDB:
    def __init__(self):
        self.c = {}

    async def list_collection_names(self):
        return list(self.c)

    def __getitem__(self, name):
        return self.c.setdefault(name, _FakeColl())

    def __getattr__(self, name):
        return self[name]


@pytest.mark.asyncio
@pytest.mark.parametrize("coll,field", [
    ("cto_payments", "session_id"),
    ("first_scan_results", "project_id"),
    ("aurem_cto_deploy_runs", "run_id"),
])
async def test_bootstrap_indexes_queried_field(coll, field):
    db = _FakeDB()
    await init_prod_collections(db)
    assert field in db[coll].leading_fields(), (
        f"{coll}.{field} is queried but no index leads with it")


@pytest.mark.asyncio
async def test_loop_outcomes_ship_branch_indexed():
    db = _FakeDB()
    await loop_outcomes.ensure_indexes(db)
    assert "ship_branch" in db[loop_outcomes._COLL].leading_fields()


@pytest.mark.asyncio
async def test_existing_indexes_kept():
    """Adding indexes must not drop the ones already relied on."""
    db = _FakeDB()
    await init_prod_collections(db)
    assert "stripe_session_id" in db["cto_payments"].leading_fields()
    assert "user_id" in db["cto_payments"].leading_fields()
    assert "user_id" in db["aurem_cto_deploy_runs"].leading_fields()
    await loop_outcomes.ensure_indexes(db)
    assert "commit_sha" in db[loop_outcomes._COLL].leading_fields()


@pytest.mark.asyncio
async def test_bootstrap_is_idempotent_with_new_specs():
    db = _FakeDB()
    out1 = await init_prod_collections(db)
    out2 = await init_prod_collections(db)
    assert not out1["errors"] and not out2["errors"]
