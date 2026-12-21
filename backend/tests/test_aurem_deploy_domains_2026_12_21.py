"""Custom domains ride the same enterprise connect as deploy:
every enterprise user, own project, via the org key server-side."""
from __future__ import annotations

import json

import httpx
import pytest

from services import aurem_deploy_client as c
from services import aurem_deploy_service as svc


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", "edk_test_key")
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "http://deployer.test")


def _install(monkeypatch, handler):
    calls = []

    def _h(req):
        calls.append(req)
        return handler(req)

    monkeypatch.setattr(c, "_TRANSPORT", httpx.MockTransport(_h))
    return calls


async def test_add_domain_posts_to_enterprise_api(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(201, json={
        "id": "dom1", "domain": "app.example.com", "source": "custom",
        "txt_host": "_aurem-verify.app.example.com",
        "txt_value": "aurem-verify=abc", "verified_at": None,
        "dns_records": [{"type": "TXT", "host": "_aurem-verify.app.example.com",
                         "value": "aurem-verify=abc"}]}))
    row = await c.add_project_domain("p1", "App.Example.com.")
    assert calls[0].method == "POST"
    assert calls[0].url.path == "/projects/p1/domains"
    assert json.loads(calls[0].content) == {"domain": "app.example.com"}
    view = svc.public_domain_view(row)
    assert view["domain"] == "app.example.com"
    assert view["verified"] is False
    assert view["dns_records"][0]["type"] == "TXT"


async def test_verify_domain_posts_to_verify_route(monkeypatch):
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json={
        "verified": True,
        "domain": {"id": "dom1", "domain": "app.example.com",
                   "source": "custom", "verified_at": "2026-12-21"}}))
    out = await c.verify_project_domain("p1", "dom1")
    assert calls[0].url.path == "/projects/p1/domains/dom1/verify"
    assert out["verified"] is True


@pytest.mark.parametrize("bad", ["", "no-dot", "https://x.com", "a b.com", "-bad.com"])
async def test_bad_domain_rejected_before_any_call(monkeypatch, bad):
    calls = _install(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(c.AuremDeployError):
        await c.add_project_domain("p1", bad)
    assert calls == []


def test_public_domain_view_drops_unexpected_fields():
    view = svc.public_domain_view({
        "id": "dom1", "domain": "app.example.com", "source": "custom",
        "verified_at": None, "secret": "nope",
        "dns_records": [{"type": "MX", "host": "@", "value": "x"},
                        {"type": "A", "host": "@", "value": "5.222.3.198"}]})
    assert "secret" not in view
    assert view["dns_records"] == [
        {"type": "A", "host": "@", "value": "5.222.3.198"}]
