"""Iter 212m-158 regression coverage: exercise the real admin dependency.

These tests deliberately avoid source-text assertions. FastAPI resolves the
actual require_admin_dep and _finish_admin_check implementation against
matched route templates, with only identity and team-store boundaries stubbed.
"""
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from cto_services import auth


pytestmark = pytest.mark.real_admin_gate


def _app_for(path: str) -> FastAPI:
    app = FastAPI()

    @app.get(path, dependencies=[Depends(auth.require_admin_dep)])
    async def protected_tools_endpoint():
        return {"ok": True, "path": path}

    return app


@pytest.fixture
def active_team_admin(monkeypatch):
    user = {
        "user_id": "test-admin-team-user",
        "email": "team-member@example.invalid",
        "_row_lookup": "found",
        "mfa": True,
    }
    monkeypatch.setattr(auth, "current_dev", AsyncMock(return_value=user))
    from services import admin_team

    monkeypatch.setattr(
        admin_team, "get_active_member",
        AsyncMock(return_value={"user_id": user["user_id"], "status": "active"}),
    )
    monkeypatch.setattr(admin_team, "effective_level", AsyncMock(return_value=1))
    return user


def test_registered_admin_tools_route_executes_gate_and_endpoint(active_team_admin):
    app = _app_for("/api/aurem-dev/admin/users")
    with TestClient(app) as client:
        response = client.get(
            "/api/aurem-dev/admin/users",
            headers={"Authorization": "Bearer test-session"},
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "path": "/api/aurem-dev/admin/users"}


def test_unregistered_admin_route_fails_closed_through_real_dependency(active_team_admin):
    app = _app_for("/api/aurem-dev/admin/unregistered-tools-action")
    with TestClient(app) as client:
        response = client.get(
            "/api/aurem-dev/admin/unregistered-tools-action",
            headers={"Authorization": "Bearer test-session"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "Admin access required"
