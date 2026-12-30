"""Pins the return contract that ensure_linked's typing overloads promise.

create=True always yields a deployer project id (str) - callers pass it
straight to the deployer client. create=False (read paths) may yield None
and must then create NOTHING on the deployer and store no id.
Added with the mypy fix for aurem_deploy_service (8 'str | None' findings).
"""
from services import aurem_deploy_service as svc
from tests.test_aurem_deploy_service_2026_12_06 import _project, _row

pytest_plugins = ["tests.test_aurem_deploy_service_2026_12_06"]  # reuse the `db` and `dep` fixtures


async def test_create_true_returns_a_str_id_and_stores_it(db, dep):
    p = await _project(db)
    dpid = await svc.ensure_linked(db, p)
    assert isinstance(dpid, str) and dpid
    assert (await _row(db))["aurem_deploy_project_id"] == dpid
    assert len(dep.created) == 1


async def test_create_false_on_unlinked_project_returns_none_and_creates_nothing(db, dep):
    p = await _project(db)
    assert await svc.ensure_linked(db, p, create=False) is None
    assert dep.created == []
    assert not (await _row(db)).get("aurem_deploy_project_id")


async def test_create_false_adopts_an_existing_deployer_project_without_creating(db, dep):
    p = await _project(db)
    await svc.ensure_linked(db, p)  # creates dp_1 under the deterministic name
    await db.cto_projects.update_one({"project_id": "p_one"}, {"$unset": {"aurem_deploy_project_id": ""}})
    adopted = await svc.ensure_linked(db, await _row(db), create=False)
    assert isinstance(adopted, str) and adopted == dep.created[0]["id"]
    assert len(dep.created) == 1  # adoption, not a second project


async def test_create_false_never_calls_the_deployer_create_path_when_key_is_unusable(db, dep):
    p = await _project(db)
    dep.fail_create = RuntimeError("must not be called on a read path")
    assert await svc.ensure_linked(db, p, create=False) is None
    assert dep.created == []
