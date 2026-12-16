"""Iter 433 - owner-facing input path for the Visibility Kit LocalBusiness
facts: PUT /visibility/projects/{pid}/local-business.

Security: only the project's owner can write it (IDOR), operator-injection
and oversized/typed junk are rejected by validation, and the stored value
is exactly the validated record (no mass assignment)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import routers.visibility as V

GOOD = {
    "name": "Acme Autobody", "telephone": "+1-555-010-0199",
    "address": {"streetAddress": "1 Main St", "addressLocality": "Toronto"},
}


class _Coll:
    def __init__(self, docs):
        self.docs, self.updates = docs, []

    async def find_one(self, flt, proj=None):
        for d in self.docs:
            if all(d.get(k) == v for k, v in flt.items()):
                return d
        return None

    async def update_one(self, flt, upd, upsert=False):
        self.updates.append((flt, upd))


class _DB:
    def __init__(self):
        self.cto_projects = _Coll([{"project_id": "p1", "user_id": "owner"}])


@pytest.fixture
def env(monkeypatch):
    db = _DB()
    who = {"id": "owner"}

    async def _dev(_auth):
        return {"user_id": who["id"]}

    async def _perm(user, *a, **k):
        return {"effective_account_id": user["user_id"]}

    monkeypatch.setattr(V, "current_dev", _dev)
    monkeypatch.setattr(V, "check_permission", _perm)
    monkeypatch.setattr(V, "get_db", lambda: db)
    return db, who


async def test_owner_can_save_and_value_is_stored_under_site_meta(env):
    db, _ = env
    body = V.LocalBusinessBody(**GOOD)
    out = await V.set_local_business("p1", body, authorization="t")
    assert out["ok"] is True
    flt, upd = db.cto_projects.updates[0]
    assert flt == {"project_id": "p1", "user_id": "owner"}
    saved = upd["$set"]["site_meta.schema.local_business"]
    assert saved["name"] == "Acme Autobody"
    assert saved["address"]["addressLocality"] == "Toronto"


async def test_other_user_cannot_write_idor(env):
    db, who = env
    who["id"] = "attacker"
    with pytest.raises(HTTPException) as e:
        await V.set_local_business("p1", V.LocalBusinessBody(**GOOD), authorization="t")
    assert e.value.status_code == 404
    assert db.cto_projects.updates == []


@pytest.mark.parametrize("field,bad", [
    ("name", ""), ("name", "A" * 500), ("telephone", {"$ne": 1}),
    ("telephone", "x" * 100),
])
def test_validation_rejects_bad_values(field, bad):
    with pytest.raises(ValidationError):
        V.LocalBusinessBody(**{**GOOD, field: bad})


def test_unknown_fields_are_rejected_no_mass_assignment():
    with pytest.raises(ValidationError):
        V.LocalBusinessBody(**GOOD, user_id="attacker", plan="enterprise")


def test_address_requires_street_and_locality():
    with pytest.raises(ValidationError):
        V.LocalBusinessBody(**{**GOOD, "address": {"addressLocality": "Toronto"}})


def test_same_as_must_be_http_urls():
    with pytest.raises(ValidationError):
        V.LocalBusinessBody(**GOOD, sameAs=["javascript:alert(1)"])


def test_route_is_registered_on_the_router():
    paths = {(r.path, tuple(sorted(r.methods))) for r in V.router.routes}
    assert ("/visibility/projects/{project_id}/local-business", ("PUT",)) in paths


def test_saved_record_flows_through_kit_build_into_the_html_head():
    """Wiring: site_meta.schema.local_business (what the endpoint stores)
    reaches the managed JSON-LD block the engine injects."""
    import services.seo.kit_engine  # noqa: F401 - facade must load first (circular import)
    from services.seo import kit_build
    from services.seo import schema_markup as S

    site_meta = {"schema": {"local_business": {
        **GOOD, "address": {**GOOD["address"]}}}}
    schema, _, _ = kit_build._resolve_site_and_answers(
        "Acme", "https://acme.example", site_meta,
        options=type("O", (), {"description": ""})(), requested_items=["structured_data"])
    html = S.apply_managed_block("<head></head>", schema)
    assert '"@type": "LocalBusiness"' in html
    assert "https://acme.example/#localbusiness" in html
