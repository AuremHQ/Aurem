"""Admin settings routes for Aurem Deploy + the user-facing availability check.

Real: FastAPI routing, current_dev (JWT), the configured-founder/Admin Team gate,
the settings service, deploy routes and client. Faked: deployer and Mongo.
"""
from __future__ import annotations

import json
import logging
import os
import time

import httpx
import jwt
import pytest
from fastapi import FastAPI

os.environ.setdefault("JWT_SECRET", "admin-test-import-placeholder-xxxxxxxx")

from cto_services import auth as auth_mod
from cto_services import db as db_mod
from services import aurem_deploy_client as client
from services import aurem_deploy_config as cfg
from services import rate_limiter
from tests._aio_mongomock import AsyncMongoDB
from tests._fake_deployer import FakeDeployerServer

SECRET = "admin-test-jwt-secret-xxxxxxxxxxxxxxxxxx"
KEY = "adk_ADMIN_TYPED_KEY_9876543210abcdef"
ENV_KEY = "adk_ENV_ONLY_KEY_aaaaaaaaaaaaaaaaaaaa"
BASE = "/api/aurem-dev/admin/aurem-deploy"


@pytest.fixture(autouse=True)
def _configured_founder_for_functional_tests(request, monkeypatch):
    # Admin Team S2 policy (commit 8aa59e3d0adc15eb7e76df5f69fd7c998305279f)
    # intentionally stopped trusting legacy is_admin/tier claims and normalizes
    # them before the gate. These tests exercise deploy-settings behavior, not
    # legacy authorization, so give their fixture actor a real configured identity.
    # Tests marked real_admin_gate deliberately bypass this fixture and retain
    # their strict checks for is_admin-only denial and configured-founder access.
    if request.node.get_closest_marker("real_admin_gate"):
        yield
        return
    monkeypatch.setenv("FOUNDER_EMAILS", "adm@x.test")
    yield


def _tok(uid: str, **claims) -> dict:
    payload = {"user_id": uid, "exp": int(time.time()) + 3600, "iat": int(time.time()) - 5, **claims}
    return {"Authorization": "Bearer " + jwt.encode(payload, SECRET, "HS256")}


@pytest.fixture
def world(monkeypatch):
    db = AsyncMongoDB("admin")
    monkeypatch.setattr(auth_mod, "JWT_SECRET", SECRET)
    monkeypatch.setattr(db_mod, "_db", db)
    for var in ("AUREM_DEPLOY_API_KEY", "AUREM_DEPLOY_API_URL", "AUREM_DEPLOY_CONFIG_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setattr(rate_limiter, "_ENABLED", True)
    rate_limiter._buckets.clear()
    client.clear_runtime_config()
    cfg.invalidate()
    server = FakeDeployerServer()
    monkeypatch.setattr(client, "_TRANSPORT", httpx.MockTransport(server))

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(client.asyncio, "sleep", _no_sleep)

    from routers import admin_aurem_deploy, aurem_deploy

    app = FastAPI()
    app.include_router(admin_aurem_deploy.router, prefix="/api/aurem-dev")
    app.include_router(aurem_deploy.public_router, prefix="/api/aurem-dev")
    app.include_router(aurem_deploy.router, prefix="/api/aurem-dev")

    class W:
        pass

    w = W()
    w.db, w.server, w.app = db, server, app
    yield w
    client.clear_runtime_config()
    cfg.invalidate()


async def _users(w):
    await w.db.dev_users.insert_one({"user_id": "adm", "email": "adm@x.test", "is_admin": True, "tier": "founder"})
    await w.db.dev_users.insert_one({"user_id": "usr", "email": "usr@x.test", "tier": "free"})
    await w.db.cto_projects.insert_one(
        {"project_id": "p_u", "user_id": "usr", "github_owner": "acme", "github_repo": "app", "branch": "main"})


def _http(w):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="http://t")


async def _put(http, body, who="adm"):
    return await http.put(BASE, json=body, headers=_tok(who))


# ═════════════ happy path ═════════════
async def test_get_defaults(world):
    await _users(world)
    async with _http(world) as http:
        r = await http.get(BASE, headers=_tok("adm"))
    j = r.json()
    assert r.status_code == 200 and j["configured"] is False and j["available"] is False and j["source"] == "none"
    assert j["key_last4"] is None and j["api_url"] == client.DEFAULT_BASE_URL


async def test_admin_adds_url_and_key_and_enables(world, caplog):
    await _users(world)
    with caplog.at_level(logging.DEBUG):
        async with _http(world) as http:
            r = await _put(http, {"api_url": "http://100.126.216.73", "api_key": KEY, "enabled": True})
            g = await http.get(BASE, headers=_tok("adm"))
    j = r.json()
    assert r.status_code == 200 and j["available"] is True and j["source"] == "admin" and j["key_last4"] == KEY[-4:]
    assert j["api_url"] == "http://100.126.216.73" and j["updated_by"] == "adm"
    assert KEY not in r.text and KEY not in g.text and KEY not in str(dict(r.headers))
    raw = await world.db.aurem_deploy_settings.find_one({"_id": "global"})
    assert KEY not in json.dumps(raw, default=str)
    assert all(KEY not in rec.getMessage() for rec in caplog.records)


async def test_partial_update_and_switch_off_and_on(world):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"api_url": "http://127.0.0.1:8900", "api_key": KEY, "enabled": True})
        off = await _put(http, {"enabled": False})
        on = await _put(http, {"enabled": True})
    assert off.json()["available"] is False and off.json()["key_last4"] == KEY[-4:]
    assert on.json()["available"] is True


async def test_delete_removes_the_key_and_turns_it_off(world):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"api_url": "http://127.0.0.1:8900", "api_key": KEY, "enabled": True})
        r = await http.delete(BASE + "/key", headers=_tok("adm"))
        g = await http.get(BASE, headers=_tok("adm"))
    assert r.status_code == 200 and r.json()["configured"] is False
    assert g.json()["available"] is False and g.json()["key_last4"] is None


async def test_env_key_is_reported_and_still_wins(world, monkeypatch):
    await _users(world)
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", ENV_KEY)
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "http://env.test")
    async with _http(world) as http:
        r = await _put(http, {"api_url": "http://stored.test", "api_key": KEY, "enabled": True})
        g = await http.get(BASE, headers=_tok("adm"))
    for j in (r.json(), g.json()):
        assert j["source"] == "env" and j["url_source"] == "env" and j["api_url"] == "http://env.test"
    assert ENV_KEY not in r.text + g.text


# ═════════════ validation, abuse ═════════════
@pytest.mark.parametrize("body", [
    {"api_url": "http://169.254.169.254"}, {"api_url": "ftp://x.test"}, {"api_url": "http://user:pw@x.test"},
    {"api_url": "http://2852039166"}, {"api_url": "javascript:alert(1)"}, {"api_url": "x" * 5000},
    {"api_key": "short"}, {"api_key": "has a space in it"}, {"api_key": "k\r\nX-Evil: 1 aaaaaaaa"}, {"api_key": "k" * 600},
    {"enabled": "yes"}, {"enabled": 1}, {"enabled": None, "api_key": None, "api_url": None}, {}, [],
    {"api_key": {"$ne": ""}}, {"api_url": {"$gt": ""}}, {"enabled": {"$ne": False}},
    {"api_key": ["a" * 20]}, {"api_key": 12345678},
])
async def test_bad_input_is_rejected_and_stores_nothing(world, body):
    await _users(world)
    async with _http(world) as http:
        r = await _put(http, body)
    assert r.status_code in (400, 422), r.text
    assert await world.db.aurem_deploy_settings.find_one({"_id": "global"}) is None
    assert client.is_configured() is False


async def test_extra_fields_are_refused_not_ignored(world):
    await _users(world)
    async with _http(world) as http:
        r = await _put(http, {"api_key": KEY, "enabled": True, "updated_by": "someone-else", "_id": "x",
                              "api_key_enc": "gAAAAfake", "$set": {"a": 1}, "source": "env"})
    assert r.status_code == 422
    assert await world.db.aurem_deploy_settings.find_one({"_id": "global"}) is None


async def test_updated_by_comes_from_the_token_not_the_body(world):
    await _users(world)
    async with _http(world) as http:
        r = await _put(http, {"api_key": KEY, "enabled": True})
    assert r.json()["updated_by"] == "adm"


async def test_no_encryption_secret_is_a_clean_503_and_nothing_is_stored(world, monkeypatch):
    await _users(world)
    monkeypatch.delenv("JWT_SECRET")
    monkeypatch.setattr(auth_mod, "JWT_SECRET", SECRET)  # tokens still verify; only the config secret is gone
    async with _http(world) as http:
        r = await _put(http, {"api_key": KEY, "enabled": True})
    assert r.status_code == 503 and KEY not in r.text
    assert await world.db.aurem_deploy_settings.find_one({"_id": "global"}) is None


# ═════════════ connection test ═════════════
async def test_connection_test_not_configured_is_a_409_and_calls_nothing(world):
    await _users(world)
    async with _http(world) as http:
        r = await http.post(BASE + "/test", headers=_tok("adm"))
    assert r.status_code == 409 and r.json()["ok"] is False
    assert world.server.requests == []


async def test_connection_test_is_read_only_and_reports_the_project_count(world):
    await _users(world)
    world.server.projects["dp_x"] = {"id": "dp_x", "name": "n"}
    async with _http(world) as http:
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": True})
        r = await http.post(BASE + "/test", headers=_tok("adm"))
    assert r.status_code == 200 and r.json() == {"ok": True, "health": True, "projects": 1, "org_ids": ["org_ora"], "org_match": None}
    assert [(q.method, q.url.path) for q in world.server.requests] == [("GET", "/health"), ("GET", "/projects"), ("GET", "/orgs")]
    assert world.server.requests[1].headers["authorization"] == f"Bearer {KEY}"


async def test_connection_test_works_before_users_are_enabled(world):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": False})
        r = await http.post(BASE + "/test", headers=_tok("adm"))
        user = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
    assert r.json()["ok"] is True
    assert user.status_code == 503  # the probe did not open the door for users
    assert not world.server.calls("POST", "/projects")


@pytest.mark.parametrize("break_what,stage", [("health", "health"), ("list", "projects")])
async def test_connection_test_failures_are_reported_safely(world, break_what, stage):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": True})

        def handler(req: httpx.Request):
            if break_what == "health" and req.url.path == "/health":
                return httpx.Response(500, text=f"boom {KEY}")
            if break_what == "list" and req.url.path == "/projects":
                return httpx.Response(403, text=f"nope {KEY}")
            return httpx.Response(200, json={"ok": True} if req.url.path == "/health" else [])

        client._TRANSPORT = httpx.MockTransport(handler)
        r = await http.post(BASE + "/test", headers=_tok("adm"))
    j = r.json()
    assert r.status_code == 200 and j["ok"] is False and j["stage"] == stage and KEY not in r.text


async def test_connection_test_is_rate_limited(world):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": True})
        codes = [(await http.post(BASE + "/test", headers=_tok("adm"))).status_code for _ in range(8)]
    assert codes[0] == 200 and codes[-1] == 429


# ═════════════ who can touch it ═════════════
async def test_unauthenticated_and_ordinary_users_are_refused_everywhere(world):
    await _users(world)
    calls = (("get", BASE, None), ("put", BASE, {"api_key": KEY}), ("delete", BASE + "/key", None), ("post", BASE + "/test", None))
    async with _http(world) as http:
        for method, url, body in calls:
            anon = await http.request(method.upper(), url, json=body)
            assert anon.status_code == 401, (method, url)
            user = await http.request(method.upper(), url, json=body, headers=_tok("usr"))
            assert user.status_code == 403, (method, url)
    assert await world.db.aurem_deploy_settings.find_one({"_id": "global"}) is None
    assert world.server.requests == []


@pytest.mark.real_admin_gate
async def test_real_gate_ordinary_user_and_admin_flag_alone_are_not_enough(world):
    await _users(world)
    async with _http(world) as http:
        for who in ("usr", "adm"):  # `adm` only has the legacy is_admin flag, which the real gate ignores
            for method, url, body in (("get", BASE, None), ("put", BASE, {"api_key": KEY}), ("delete", BASE + "/key", None)):
                r = await http.request(method.upper(), url, json=body, headers=_tok(who))
                assert r.status_code == 403, (who, method)


@pytest.mark.real_admin_gate
async def test_real_gate_founder_can_do_everything(world, monkeypatch):
    await _users(world)
    monkeypatch.setenv("FOUNDER_EMAILS", "adm@x.test")
    async with _http(world) as http:
        assert (await http.get(BASE, headers=_tok("adm"))).status_code == 200
        assert (await _put(http, {"api_url": "http://127.0.0.1:8900", "api_key": KEY, "enabled": True})).status_code == 200
        assert (await http.delete(BASE + "/key", headers=_tok("adm"))).status_code == 200


@pytest.mark.real_admin_gate
async def test_real_gate_team_member_can_view_but_never_change_or_probe(world):
    await _users(world)
    await world.db.dev_users.insert_one({"user_id": "tm", "email": "tm@x.test", "tier": "free"})
    await world.db.admin_team_members.insert_one(
        {"user_id": "tm", "status": "active", "role": "developer", "overrides": {"settings.apikeys": "manage"}})
    async with _http(world) as http:
        ok = await http.get(BASE, headers=_tok("tm", mfa=True))
        no_mfa = await http.get(BASE, headers=_tok("tm"))
        put = await http.put(BASE, json={"api_key": KEY}, headers=_tok("tm", mfa=True))
        dele = await http.delete(BASE + "/key", headers=_tok("tm", mfa=True))
        probe = await http.post(BASE + "/test", headers=_tok("tm", mfa=True))
    assert ok.status_code == 200 and KEY not in ok.text
    assert no_mfa.status_code == 403
    assert put.status_code == dele.status_code == probe.status_code == 403
    assert await world.db.aurem_deploy_settings.find_one({"_id": "global"}) is None
    assert world.server.requests == []


# ═════════════ users: availability and the whole path ═════════════
async def test_availability_requires_login_and_exposes_only_a_boolean(world):
    await _users(world)
    async with _http(world) as http:
        anon = await http.get("/api/aurem-dev/aurem-deploy/availability")
        off = await http.get("/api/aurem-dev/aurem-deploy/availability", headers=_tok("usr"))
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": True})
        on = await http.get("/api/aurem-dev/aurem-deploy/availability", headers=_tok("usr"))
        await _put(http, {"enabled": False})
        off_again = await http.get("/api/aurem-dev/aurem-deploy/availability", headers=_tok("usr"))
    assert anon.status_code == 401
    # Contract since #461/#462: {available, reason} - ONE coarse word, nothing else.
    assert off.json() == {"available": False, "reason": "not_configured"}
    assert on.json() == {"available": True, "reason": "available"}
    assert off_again.json() == {"available": False, "reason": "disabled"}
    assert set(on.json()) == {"available", "reason"}  # still no settings, URL or key in the body
    assert KEY not in on.text and "deployer.test" not in on.text


async def test_admin_adds_the_api_then_a_user_deploys_with_that_exact_key(world):
    await _users(world)
    async with _http(world) as http:
        before = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": True})
        after = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
    assert before.status_code == 503
    assert after.status_code == 202 and after.json()["status"] == "queued"
    assert world.server.requests and all(q.headers.get("authorization") == f"Bearer {KEY}"
                                        for q in world.server.requests if q.url.path != "/health")
    assert KEY not in after.text


async def test_switching_off_stops_users_immediately_even_with_an_env_key(world, monkeypatch):
    await _users(world)
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", ENV_KEY)
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "http://deployer.test")
    async with _http(world) as http:
        ok = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
        await _put(http, {"enabled": False})
        blocked = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
        list_blocked = await http.get("/api/aurem-dev/projects/p_u/deploys", headers=_tok("usr"))
    # New deploys stop at once (503). Old deploy logs stay readable (200) by design since #461/#462:
    # list_deploys has no availability gate. Ownership is still enforced (see the routes tests).
    assert ok.status_code == 202 and blocked.status_code == 503 and list_blocked.status_code == 200
    assert len(world.server.calls("POST", "/projects/dp_1/deploy")) == 1


async def test_removing_the_key_stops_users(world):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": True})
        assert (await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))).status_code == 202
        await http.delete(BASE + "/key", headers=_tok("adm"))
        blocked = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
        avail = await http.get("/api/aurem-dev/aurem-deploy/availability", headers=_tok("usr"))
    assert blocked.status_code == 503
    assert avail.json() == {"available": False, "reason": "disabled"}


async def test_another_worker_or_a_restart_picks_the_settings_up_from_the_database(world):
    """The admin saved on worker A; this process never saw the save (fresh client state, empty cache)."""
    await _users(world)
    await world.db.aurem_deploy_settings.insert_one(
        {"_id": "global", "enabled": True, "api_url": "http://deployer.test", "api_key_enc": cfg.encrypt_key(KEY)})
    client.clear_runtime_config()
    cfg.invalidate()
    async with _http(world) as http:
        r = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
    assert r.status_code == 202, r.text
    assert any(q.headers.get("authorization") == f"Bearer {KEY}" for q in world.server.requests)


async def test_a_database_switch_off_is_honoured_by_a_process_that_never_saw_the_save(world):
    await _users(world)
    await world.db.aurem_deploy_settings.insert_one(
        {"_id": "global", "enabled": False, "api_url": "http://deployer.test", "api_key_enc": cfg.encrypt_key(KEY)})
    client.clear_runtime_config()
    cfg.invalidate()
    async with _http(world) as http:
        r = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
    assert r.status_code == 503 and world.server.requests == []


async def test_a_broken_settings_read_is_a_503_without_leaking_anything(world, monkeypatch, caplog):
    await _users(world)

    async def boom(*_a, **_k):
        raise RuntimeError(f"db exploded {KEY}")

    monkeypatch.setattr(cfg, "load", boom)
    with caplog.at_level(logging.DEBUG):
        async with _http(world) as http:
            r = await http.post("/api/aurem-dev/projects/p_u/deploy", headers=_tok("usr"))
    assert r.status_code == 503 and KEY not in r.text and "exploded" not in r.text
    assert all(KEY not in rec.getMessage() for rec in caplog.records)
