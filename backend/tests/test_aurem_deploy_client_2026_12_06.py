"""Unit tests for services/aurem_deploy_client.py (Aurem Deploy REST client).

The deployer is replaced by httpx.MockTransport; nothing here touches a network.
"""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from services import aurem_deploy_client as c

KEY = "adk_SECRET_KEY_9f8e7d6c5b4a"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", KEY)
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "http://deployer.test")
    sleeps: list[float] = []

    async def _fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(c.asyncio, "sleep", _fake_sleep)
    return sleeps


def _install(monkeypatch, handler):
    calls: list[httpx.Request] = []

    def _h(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return handler(req)

    monkeypatch.setattr(c, "_TRANSPORT", httpx.MockTransport(_h))
    return calls


# ── configuration ────────────────────────────────────────────────────
def test_is_configured_true_and_false(monkeypatch):
    assert c.is_configured() is True
    monkeypatch.delenv("AUREM_DEPLOY_API_KEY")
    assert c.is_configured() is False
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", "   ")
    assert c.is_configured() is False


async def test_missing_key_raises_not_configured_and_sends_nothing(monkeypatch):
    monkeypatch.delenv("AUREM_DEPLOY_API_KEY")
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json={}))
    for coro in (
        c.create_project("n", "https://github.com/o/r", "main"),
        c.trigger_deploy("p1"),
        c.list_deploys("p1"),
        c.get_deploy("d1", "p1"),
        c.get_project("p1"),
        c.list_projects(),
    ):
        with pytest.raises(c.AuremDeployNotConfigured):
            await coro
    assert calls == []


def test_default_base_url_is_localhost_when_unset(monkeypatch):
    monkeypatch.delenv("AUREM_DEPLOY_API_URL")
    assert c.base_url() == "http://127.0.0.1:8900"


def test_base_url_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "http://100.126.216.73/")
    assert c.base_url() == "http://100.126.216.73"


@pytest.mark.parametrize("bad", ["ftp://x", "javascript:alert(1)", "http://", "not a url", "http://u:p@h/"])
def test_bad_base_url_is_rejected(monkeypatch, bad):
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", bad)
    with pytest.raises(c.AuremDeployNotConfigured):
        c.base_url()


def test_timeouts_are_10_connect_30_read():
    assert c.TIMEOUT.connect == 10.0
    assert c.TIMEOUT.read == 30.0


# ── health ───────────────────────────────────────────────────────────
async def test_health_ok_without_sending_the_key(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json={"ok": True}))
    assert await c.health() is True
    assert calls[0].url.path == "/health"
    assert "authorization" not in calls[0].headers


async def test_health_false_when_not_ok(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(200, json={"ok": False}))
    assert await c.health() is False


async def test_health_false_on_network_error(monkeypatch):
    def boom(r):
        raise httpx.ConnectError("down")

    _install(monkeypatch, boom)
    assert await c.health() is False


# ── create_project ───────────────────────────────────────────────────
async def test_create_project_sends_exact_body_and_bearer(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(201, json={"id": "dp_1", "name": "ora-x"}))
    out = await c.create_project("ora-x", "https://github.com/acme/app", "main")
    assert out["id"] == "dp_1"
    req = calls[0]
    assert req.method == "POST" and req.url.path == "/projects"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(req.content) == {"name": "ora-x", "repo_url": "https://github.com/acme/app", "branch": "main"}


@pytest.mark.parametrize("name", ["", "x" * 65])
async def test_create_project_rejects_bad_name_before_any_request(monkeypatch, name):
    calls = _install(monkeypatch, lambda r: httpx.Response(201, json={"id": "dp"}))
    with pytest.raises(c.AuremDeployError):
        await c.create_project(name, "https://github.com/a/b", "main")
    assert calls == []


async def test_create_project_is_never_retried_on_5xx(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(503, text="busy"))
    with pytest.raises(c.AuremDeployError):
        await c.create_project("n", "https://github.com/a/b", "main")
    assert len(calls) == 1


async def test_create_project_response_without_id_is_an_error(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(201, json={"name": "x"}))
    with pytest.raises(c.AuremDeployError):
        await c.create_project("n", "https://github.com/a/b", "main")


# ── trigger_deploy ───────────────────────────────────────────────────
async def test_trigger_deploy_without_sha_sends_empty_body(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(202, json={"deploy_id": "dep_1"}))
    out = await c.trigger_deploy("dp_1")
    assert out == {"deploy_id": "dep_1"}
    assert calls[0].url.path == "/projects/dp_1/deploy"
    assert json.loads(calls[0].content) == {}


async def test_trigger_deploy_with_sha(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(202, json={"deploy_id": "dep_1"}))
    sha = "a" * 40
    await c.trigger_deploy("dp_1", sha=sha)
    assert json.loads(calls[0].content) == {"sha": sha}


async def test_trigger_deploy_never_sends_admin_only_fields(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(202, json={"deploy_id": "d"}))
    await c.trigger_deploy("dp_1", sha="b" * 40)
    body = calls[0].content.decode()
    assert "bypass_ci_gate" not in body and "cutover" not in body


@pytest.mark.parametrize("bad_sha", ["abc", "g" * 40, "A" * 40, "a" * 41, "a;rm -rf /", "$(id)", 123])
async def test_trigger_deploy_rejects_bad_sha_before_any_request(monkeypatch, bad_sha):
    calls = _install(monkeypatch, lambda r: httpx.Response(202, json={"deploy_id": "d"}))
    with pytest.raises(c.AuremDeployError):
        await c.trigger_deploy("dp_1", sha=bad_sha)
    assert calls == []


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(502, text="bad gateway"),
    lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow")),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused")),
])
async def test_trigger_deploy_is_never_retried(monkeypatch, handler):
    calls = _install(monkeypatch, handler)
    with pytest.raises(c.AuremDeployError):
        await c.trigger_deploy("dp_1")
    assert len(calls) == 1


async def test_trigger_deploy_response_without_deploy_id_is_an_error(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(202, json={"status": "queued"}))
    with pytest.raises(c.AuremDeployError):
        await c.trigger_deploy("dp_1")


async def test_trigger_deploy_403_is_reported_as_forbidden(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(403, json={"error": "nope"}))
    with pytest.raises(c.AuremDeployForbidden) as ei:
        await c.trigger_deploy("dp_1")
    assert ei.value.status_code == 403


# ── GET retries ──────────────────────────────────────────────────────
async def test_get_retries_5xx_twice_then_succeeds(monkeypatch, _env):
    seq = iter([503, 502, 200])

    def h(r):
        code = next(seq)
        return httpx.Response(code, json=[{"id": "d1"}]) if code == 200 else httpx.Response(code, text="x")

    calls = _install(monkeypatch, h)
    out = await c.list_deploys("dp_1")
    assert out == [{"id": "d1"}]
    assert len(calls) == 3
    assert len(_env) == 2 and _env[1] > _env[0]  # backoff grows


async def test_get_gives_up_after_two_retries(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(500, text="x"))
    with pytest.raises(c.AuremDeployError):
        await c.get_project("dp_1")
    assert len(calls) == 3


async def test_get_retries_network_errors(monkeypatch):
    n = {"i": 0}

    def h(r):
        n["i"] += 1
        if n["i"] < 3:
            raise httpx.ConnectError("flap")
        return httpx.Response(200, json={"id": "dp_1"})

    _install(monkeypatch, h)
    assert (await c.get_project("dp_1"))["id"] == "dp_1"
    assert n["i"] == 3


@pytest.mark.parametrize("code", [400, 401, 404])
async def test_get_does_not_retry_4xx(monkeypatch, code):
    calls = _install(monkeypatch, lambda r: httpx.Response(code, json={"error": "x"}))
    with pytest.raises(c.AuremDeployError) as ei:
        await c.get_project("dp_1")
    assert len(calls) == 1 and ei.value.status_code == code


async def test_list_deploys_passes_limit(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json={"deploys": [{"id": "a"}]}))
    out = await c.list_deploys("dp_1", limit=5)
    assert out == [{"id": "a"}]
    assert calls[0].url.params["limit"] == "5"


@pytest.mark.parametrize("limit", [0, -1, 10_000, "5; drop", None])
async def test_list_deploys_clamps_limit(monkeypatch, limit):
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json=[]))
    await c.list_deploys("dp_1", limit=limit)
    assert 1 <= int(calls[0].url.params["limit"]) <= 50


async def test_list_projects(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json={"projects": [{"id": "p"}]}))
    assert await c.list_projects() == [{"id": "p"}]
    assert calls[0].url.path == "/projects"


# ── get_deploy 403 fallback ──────────────────────────────────────────
async def test_get_deploy_ok_path(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(
        200, json={"status": "building", "sha": "a" * 40, "steps": [{"name": "build"}]}))
    out = await c.get_deploy("dep_1", "dp_1")
    assert out["status"] == "building" and out.get("degraded") is not True
    assert calls[0].url.path == "/deploy/dep_1"


async def test_get_deploy_403_falls_back_to_list_and_flags_gap(monkeypatch, caplog):
    def h(r):
        if r.url.path == "/deploy/dep_1":
            return httpx.Response(403, json={"error": "forbidden"})
        return httpx.Response(200, json=[{"id": "dep_0", "status": "live"},
                                          {"id": "dep_1", "status": "building", "sha": "c" * 40}])

    calls = _install(monkeypatch, h)
    with caplog.at_level(logging.WARNING):
        out = await c.get_deploy("dep_1", "dp_1")
    assert out["status"] == "building"
    assert out["degraded"] is True
    assert out["degraded_reason"] == "deployer_get_deploy_403"
    assert [r.url.path for r in calls] == ["/deploy/dep_1", "/projects/dp_1/deploys"]
    assert any("deployer gap" in rec.getMessage().lower() for rec in caplog.records)


async def test_get_deploy_403_fallback_matches_on_deploy_id_key_too(monkeypatch):
    def h(r):
        if r.url.path.startswith("/deploy/"):
            return httpx.Response(403, json={})
        return httpx.Response(200, json=[{"deploy_id": "dep_1", "status": "live"}])

    _install(monkeypatch, h)
    assert (await c.get_deploy("dep_1", "dp_1"))["status"] == "live"


async def test_get_deploy_403_and_not_in_list_is_an_error(monkeypatch):
    def h(r):
        if r.url.path.startswith("/deploy/"):
            return httpx.Response(403, json={})
        return httpx.Response(200, json=[{"id": "other", "status": "live"}])

    _install(monkeypatch, h)
    with pytest.raises(c.AuremDeployError):
        await c.get_deploy("dep_1", "dp_1")


async def test_get_deploy_403_without_project_id_cannot_fall_back(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(403, json={}))
    with pytest.raises(c.AuremDeployForbidden):
        await c.get_deploy("dep_1")
    assert len(calls) == 1


# ── path / id safety ─────────────────────────────────────────────────
@pytest.mark.parametrize("bad", ["../admin", "a/b", "a b", "", "x" * 129, "id?x=1", "id#f", "%2e%2e", "a\nb", "ü"])
async def test_ids_are_validated_before_any_request(monkeypatch, bad):
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json={}))
    for coro in (c.get_project(bad), c.list_deploys(bad), c.trigger_deploy(bad), c.get_deploy(bad, "dp_1"),
                 c.get_deploy("dep_1", bad)):
        with pytest.raises(c.AuremDeployError):
            await coro
    assert calls == []


# ── malformed responses ──────────────────────────────────────────────
async def test_non_json_response_is_a_clean_error(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(200, text="<html>oops</html>"))
    with pytest.raises(c.AuremDeployError):
        await c.get_project("dp_1")


async def test_json_of_wrong_shape_is_a_clean_error(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(200, json=["not", "a", "dict"]))
    with pytest.raises(c.AuremDeployError):
        await c.get_project("dp_1")


# ── the key never leaks ──────────────────────────────────────────────
async def test_key_not_in_error_even_if_deployer_echoes_it(monkeypatch, caplog):
    _install(monkeypatch, lambda r: httpx.Response(
        500, text=f"internal error for Bearer {KEY}", headers={"x-echo": KEY}))
    with caplog.at_level(logging.DEBUG), pytest.raises(c.AuremDeployError) as ei:
        await c.trigger_deploy("dp_1")
    assert KEY not in str(ei.value) and KEY not in repr(ei.value) and KEY not in ei.value.message
    assert all(KEY not in rec.getMessage() for rec in caplog.records)


async def test_key_not_in_network_error_text(monkeypatch, caplog):
    def boom(r):
        raise httpx.ConnectError(f"cannot reach Bearer {KEY}")

    _install(monkeypatch, boom)
    with caplog.at_level(logging.DEBUG), pytest.raises(c.AuremDeployError) as ei:
        await c.get_project("dp_1")
    assert KEY not in str(ei.value)
    assert all(KEY not in rec.getMessage() for rec in caplog.records)


def test_key_not_in_not_configured_error_or_module_repr(monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "ftp://bad")
    with pytest.raises(c.AuremDeployNotConfigured) as ei:
        c.base_url()
    assert KEY not in str(ei.value)


# ── 403 detail: safe reason reaches the user, secrets never do ───────
# Regression (2026-12-31): a deployer 403 became a generic message, so
# Deploy Now showed only "Couldn't start the deploy" and the real root
# (org mismatch / GitHub App access / plan limit) was invisible.
async def test_403_safe_detail_is_shown_to_the_user(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(
        403, json={"detail": "Project is not linked to a GitHub repository"}))
    with pytest.raises(c.AuremDeployForbidden) as ei:
        await c.trigger_deploy("dp_1")
    assert ei.value.status_code == 403
    assert "not linked to a GitHub repository" in ei.value.message


@pytest.mark.parametrize("body", [
    {"message": "Seat limit reached for this plan"},
    {"error": "Seat limit reached for this plan"},
    {"detail": {"message": "Seat limit reached for this plan"}},
])
async def test_403_detail_read_from_message_error_or_nested(monkeypatch, body):
    _install(monkeypatch, lambda r: httpx.Response(403, json=body))
    with pytest.raises(c.AuremDeployForbidden) as ei:
        await c.trigger_deploy("dp_1")
    assert "plan limit" in ei.value.message.lower()


async def test_403_org_mismatch_maps_to_a_fixed_clear_reason(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(403, json={
        "detail": "API key cannot select another org "
                  "(X-Org-Id does not match the key's org)"}))
    with pytest.raises(c.AuremDeployForbidden) as ei:
        await c.trigger_deploy("dp_1")
    assert "different organisation" in ei.value.message
    assert "X-Org-Id" not in ei.value.message  # fixed wording, not a raw echo


async def test_403_github_app_access_maps_to_a_fixed_clear_reason(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(403, json={
        "detail": "GitHub App is not installed on this repository"}))
    with pytest.raises(c.AuremDeployForbidden) as ei:
        await c.trigger_deploy("dp_1")
    assert "GitHub" in ei.value.message and "installed" in ei.value.message


@pytest.mark.parametrize("detail", [
    f"bad credentials for Bearer {KEY}",
    "token=abc123def456ghi789jkl012mno345",
    "see https://internal.example.com/admin for help",
    "contact owner@example.com to continue",
    "x" * 500,
    "nope",
    "",
])
async def test_403_unsafe_or_empty_detail_stays_generic(monkeypatch, caplog, detail):
    _install(monkeypatch, lambda r: httpx.Response(403, json={"detail": detail}))
    with caplog.at_level(logging.DEBUG), pytest.raises(c.AuremDeployForbidden) as ei:
        await c.trigger_deploy("dp_1")
    assert ei.value.message == "Aurem Deploy refused this request (HTTP 403)."
    assert KEY not in ei.value.message
    assert all(KEY not in rec.getMessage() for rec in caplog.records)


async def test_403_non_json_body_stays_generic(monkeypatch):
    _install(monkeypatch, lambda r: httpx.Response(403, text="<html>forbidden</html>"))
    with pytest.raises(c.AuremDeployForbidden) as ei:
        await c.trigger_deploy("dp_1")
    assert ei.value.message == "Aurem Deploy refused this request (HTTP 403)."
