"""An unlinked project must never reach the deployer client with id None.

ensure_linked() is typed `str | None` (None only on adopt-only reads). The
write paths (deploy, domains, secrets) used to pass that straight into the
client; they must now stop with a clear 409 instead."""
from __future__ import annotations

import pytest

from services import aurem_deploy_service as svc

PROJECT = {"project_id": "p1", "user_id": "u1"}


class _Boom:
    def __getattr__(self, name):
        async def _f(*a, **k):
            raise AssertionError(f"client.{name} must not be called for an unlinked project")
        return _f


@pytest.fixture
def unlinked(monkeypatch):
    async def _none(db, project, create=True):
        return None
    monkeypatch.setattr(svc, "ensure_linked", _none)
    monkeypatch.setattr(svc, "client", _Boom())


async def test_require_linked_returns_id_when_linked(monkeypatch):
    async def _ok(db, project, create=True):
        return "dp1"
    monkeypatch.setattr(svc, "ensure_linked", _ok)
    assert await svc._require_linked(None, PROJECT) == "dp1"


async def test_require_linked_raises_409_when_unlinked(unlinked):
    with pytest.raises(svc.AuremDeployError) as ei:
        await svc._require_linked(None, PROJECT)
    assert ei.value.status_code == 409


@pytest.mark.parametrize("call", [
    lambda: svc.add_domain(None, PROJECT, "a.example.com"),
    lambda: svc.verify_domain(None, PROJECT, "dom1"),
    lambda: svc.set_secret(None, PROJECT, "K", "v"),
    lambda: svc.delete_secret(None, PROJECT, "K"),
])
async def test_write_paths_never_call_client_when_unlinked(unlinked, call):
    with pytest.raises(svc.AuremDeployError) as ei:
        await call()
    assert ei.value.status_code == 409


@pytest.mark.parametrize("project", [{}, {"project_id": "p1"}, {"user_id": "u1"},
                                     {"project_id": 5, "user_id": "u1"}])
async def test_history_and_deploy_reject_projects_without_string_ids(project):
    with pytest.raises(svc.AuremDeployError) as ei:
        await svc.start_deploy(None, project)
    assert ei.value.status_code == 404
    with pytest.raises(svc.AuremDeployError) as ei:
        await svc.list_deploy_history(None, project)
    assert ei.value.status_code == 404
