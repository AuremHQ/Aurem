"""Regression guard for the Aurem Deploy contract that #461/#462 changed.

Before: GET /aurem-deploy/availability answered {"available": bool} and every
deploy route (including the log list) answered 503 while Aurem Deploy was off.
After #461/#462: availability answers {"available", "reason"} with ONE coarse
word, and the deploy-log list stays readable for the project owner while
Aurem Deploy is off (old logs must not vanish); starting a deploy is still 503.

These tests pin the new contract AND the security edges around it, so the
older tests (updated in the same PR) cannot drift again unnoticed.
"""
import pytest

from services import aurem_deploy_config as cfg
from tests.test_aurem_deploy_admin_2026_12_06 import (
    ENV_KEY,
    KEY,
    _http,
    _put,
    _tok,
    _users,
)

# Reuse the `world` fixture (fake deployer, mongo stand-in, app) of the admin test module.
pytest_plugins = ["tests.test_aurem_deploy_admin_2026_12_06"]

AVAIL = "/api/aurem-dev/aurem-deploy/availability"
DEPLOY = "/api/aurem-dev/projects/p_u/deploy"
LIST = "/api/aurem-dev/projects/p_u/deploys"
REASONS = {"available", "disabled", "key_unreadable", "not_configured"}


async def test_availability_reason_is_one_coarse_word_and_nothing_else(world):
    await _users(world)
    async with _http(world) as http:
        unconfigured = (await http.get(AVAIL, headers=_tok("usr"))).json()
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": True})
        on = await http.get(AVAIL, headers=_tok("usr"))
        await _put(http, {"enabled": False})
        off = (await http.get(AVAIL, headers=_tok("usr"))).json()
    assert unconfigured == {"available": False, "reason": "not_configured"}
    assert on.json() == {"available": True, "reason": "available"}
    assert off == {"available": False, "reason": "disabled"}
    for body in (unconfigured, on.json(), off):
        assert set(body) == {"available", "reason"} and body["reason"] in REASONS
    assert KEY not in on.text and "deployer.test" not in on.text


async def test_availability_key_unreadable_is_reported_without_leaking_the_blob(world):
    await _users(world)
    await world.db.aurem_deploy_settings.insert_one(
        {"_id": "global", "enabled": True, "api_url": "http://deployer.test", "api_key_enc": "not-decryptable-blob"})
    cfg.invalidate()
    async with _http(world) as http:
        r = await http.get(AVAIL, headers=_tok("usr"))
    assert r.status_code == 200
    assert r.json() == {"available": False, "reason": "key_unreadable"}
    assert "not-decryptable-blob" not in r.text and "deployer.test" not in r.text


async def test_env_key_never_changes_the_reason_vocabulary(world, monkeypatch):
    await _users(world)
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", ENV_KEY)
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "http://deployer.test")
    cfg.invalidate()
    async with _http(world) as http:
        on = await http.get(AVAIL, headers=_tok("usr"))
        await _put(http, {"enabled": False})
        off = await http.get(AVAIL, headers=_tok("usr"))
    assert on.json() == {"available": True, "reason": "available"}
    assert off.json() == {"available": False, "reason": "disabled"}
    assert ENV_KEY not in on.text + off.text  # which source holds the key is never revealed


async def test_availability_still_requires_login(world):
    async with _http(world) as http:
        anon = await http.get(AVAIL)
        garbage = await http.get(AVAIL, headers={"Authorization": "Bearer not.a.jwt"})
    assert anon.status_code == 401 and garbage.status_code == 401


async def test_deploy_log_list_stays_readable_for_owner_while_off_but_starting_is_503(world):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"api_url": "http://deployer.test", "api_key": KEY, "enabled": False})
        listed = await http.get(LIST, headers=_tok("usr"))
        started = await http.post(DEPLOY, headers=_tok("usr"))
    assert listed.status_code == 200
    assert started.status_code == 503
    assert KEY not in listed.text + started.text
    assert world.server.requests == []  # neither call reached the deployer while it is off


async def test_deploy_log_list_is_not_open_to_other_users_or_anonymous(world):
    await _users(world)
    async with _http(world) as http:
        await _put(http, {"enabled": False})
        anon = await http.get(LIST)
        other = await http.get(LIST, headers=_tok("adm"))  # signed in, but does not own p_u
        owner = await http.get(LIST, headers=_tok("usr"))
    assert anon.status_code == 401
    assert other.status_code in (403, 404)  # never 200: no IDOR through the ungated list route
    assert owner.status_code == 200


@pytest.mark.parametrize("bad_pid", ["p_u%24ne", "..%2F..%2Fadmin", "p_u;rm", '{"$ne":null}'])
async def test_deploy_log_list_rejects_foreign_or_injected_project_ids(world, bad_pid):
    await _users(world)
    async with _http(world) as http:
        r = await http.get(f"/api/aurem-dev/projects/{bad_pid}/deploys", headers=_tok("usr"))
    assert r.status_code in (403, 404, 422)
    assert r.status_code != 200 and r.status_code != 500
