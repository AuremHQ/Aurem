"""Org-check + seat wiring for Ora -> Aurem Deploy (Dec 20 gap fix)."""
from __future__ import annotations

import asyncio

import pytest

from services import aurem_deploy_client as client
from services import aurem_deploy_service as svc
from tests._aio_mongomock import AsyncMongoDB

PROJECT = {"project_id": "p_0123456789", "user_id": "u_owner1",
           "github_owner": "acme", "github_repo": "app", "branch": "main"}


def _db():
    db = AsyncMongoDB()
    asyncio.run(db.cto_projects.insert_one(dict(PROJECT)))
    asyncio.run(db.dev_users.insert_one({"user_id": "u_owner1", "tier": "pro"}))
    return db


class FakeClient:
    def __init__(self, orgs, existing=None, seat_error=None):
        self.orgs, self.existing, self.seat_error = orgs, existing or [], seat_error
        self.seats, self.created = [], []

    async def list_orgs(self, *, ignore_switch=False):
        return self.orgs

    async def list_projects(self, *, ignore_switch=False):
        return self.existing

    async def register_seat(self, org_id, external_user_id, plan):
        if self.seat_error:
            raise self.seat_error
        self.seats.append((org_id, external_user_id, plan))
        return {"external_user_id": external_user_id, "plan": plan}

    async def create_project(self, name, repo_url, branch="main", seat=None):
        self.created.append((name, repo_url, branch, seat))
        return {"id": "dp_1", "name": name, "repo_url": repo_url,
                "org_id": self.orgs[0]["id"] if self.orgs else "org_x", "seat": seat}


def _install(monkeypatch, fake, expected=None):
    monkeypatch.setattr(svc, "client", fake)
    monkeypatch.setattr(client, "expected_org_id", lambda: expected, raising=False)
    monkeypatch.setattr(fake, "expected_org_id", lambda: expected, raising=False)
    monkeypatch.setattr(fake, "AuremDeployError", client.AuremDeployError, raising=False)
    monkeypatch.setattr(fake, "AuremDeployForbidden", client.AuremDeployForbidden, raising=False)


def test_wrong_org_key_blocks_link_and_creates_nothing(monkeypatch):
    fake = FakeClient([{"id": "org_default", "name": "Default"}])
    _install(monkeypatch, fake, expected="org_ora")
    db = _db()
    with pytest.raises(client.AuremDeployError):
        asyncio.run(svc.ensure_linked(db, dict(PROJECT)))
    assert fake.created == [] and fake.seats == []
    row = asyncio.run(db.cto_projects.find_one({"project_id": PROJECT["project_id"]}))
    assert not row.get("aurem_deploy_project_id")


def test_seat_registered_with_owner_plan_and_project_tagged(monkeypatch):
    fake = FakeClient([{"id": "org_ora", "name": "ORA by Aurem"}])
    _install(monkeypatch, fake, expected="org_ora")
    db = _db()
    dpid = asyncio.run(svc.ensure_linked(db, dict(PROJECT)))
    assert dpid == "dp_1"
    assert fake.seats == [("org_ora", "u_owner1", "pro")]
    assert fake.created[0][3] == "u_owner1"
    row = asyncio.run(db.cto_projects.find_one({"project_id": PROJECT["project_id"]}))
    assert row["aurem_deploy_org_id"] == "org_ora"


def test_seat_failure_creates_no_project(monkeypatch):
    fake = FakeClient([{"id": "org_ora"}], seat_error=client.AuremDeployError("nope", 409))
    _install(monkeypatch, fake, expected="org_ora")
    with pytest.raises(client.AuremDeployError):
        asyncio.run(svc.ensure_linked(_db(), dict(PROJECT)))
    assert fake.created == []


def test_client_register_seat_and_create_seat_payload(monkeypatch):
    import httpx
    seen = []

    def handler(req):
        import json
        seen.append((req.method, req.url.path, json.loads(req.content) if req.content else {}))
        if req.url.path.endswith("/seats"):
            return httpx.Response(201, json={"external_user_id": "u1", "plan": "pro"})
        if req.url.path == "/orgs":
            return httpx.Response(200, json=[{"id": "org_ora", "name": "ORA by Aurem"}])
        return httpx.Response(201, json={"id": "dp_9", "org_id": "org_ora"})

    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", "edk_test")
    monkeypatch.setattr(client, "_TRANSPORT", httpx.MockTransport(handler))
    assert asyncio.run(client.list_orgs())[0]["id"] == "org_ora"
    asyncio.run(client.register_seat("org_ora", "u1", "pro"))
    asyncio.run(client.create_project("ora-p-1", "https://github.com/acme/app", "main", seat="u1"))
    assert seen[1] == ("POST", "/orgs/org_ora/seats", {"external_user_id": "u1", "plan": "pro"})
    assert seen[2][2]["seat"] == "u1"
    with pytest.raises(client.AuremDeployError):
        asyncio.run(client.register_seat("org_ora", "u1", "gold"))
