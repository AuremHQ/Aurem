"""Index wiring for Aurem Deploy records (aurem_deploys)."""
from __future__ import annotations

import mongomock
import pytest

from scripts.init_prod_collections import _BOOTSTRAP_SPEC
from services.db_indexes import ensure_dedup_indexes


class _RecordingDB:
    def __init__(self):
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getitem__(self, coll):
        outer = self

        class _C:
            async def create_index(self, keys, **kw):
                outer.calls.append((coll, tuple(keys), kw))

        return _C()


def test_bootstrap_spec_has_the_read_path_index_for_aurem_deploys():
    spec = dict(_BOOTSTRAP_SPEC)["aurem_deploys"]
    keys = [tuple(k for k, _ in idx) for idx, _opts in spec]
    assert ("project_id", "user_id", "created_at") in keys


async def test_dedup_indexes_creates_a_unique_deploy_id_index():
    db = _RecordingDB()
    await ensure_dedup_indexes(db)
    made = [c for c in db.calls if c[0] == "aurem_deploys"]
    assert len(made) == 1
    _coll, keys, kw = made[0]
    assert keys == (("deploy_id", 1),)
    assert kw["unique"] is True and kw["name"] == "uniq_deploy_id"
    assert kw["partialFilterExpression"] == {"deploy_id": {"$exists": True, "$type": "string"}}


def test_a_unique_deploy_id_index_really_rejects_a_second_record():
    col = mongomock.MongoClient()["t"]["aurem_deploys"]
    col.create_index([("deploy_id", 1)], unique=True, name="uniq_deploy_id")
    col.insert_one({"deploy_id": "dep_1", "project_id": "p"})
    with pytest.raises(mongomock.DuplicateKeyError):
        col.insert_one({"deploy_id": "dep_1", "project_id": "p2"})
