"""
routers/admin_aurem_deploy.py - admin settings for Aurem Deploy.

  GET    /admin/aurem-deploy          current settings (never the key)
  PUT    /admin/aurem-deploy          set the API URL / API key / on-off switch (owner only)
  DELETE /admin/aurem-deploy/key      remove the stored key and switch Deploy off (owner only)
  POST   /admin/aurem-deploy/test     read-only connection test: GET /health + GET /projects (owner only)

Every route sits behind the router-level admin gate. The write routes are registered as
owner-only in services/admin_access_registry.py, so an admin-team member can look but not change.
The key is accepted here and never returned: responses carry only the last four characters of an
admin-stored key. Validation and encryption live in services/aurem_deploy_config.py.
"""
from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from cto_services.auth import require_admin_dep
from cto_services.db import require_db
from services import aurem_deploy_client as client
from services import aurem_deploy_config as cfg
from services.rate_limiter import check_rate_limit_async

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/admin/aurem-deploy", tags=["Admin-aurem-deploy"],
    dependencies=[Depends(require_admin_dep)],
)

TEST_RATE_PER_MIN = 5


class SettingsBody(BaseModel):
    # Anything not listed is refused (422), so a body cannot smuggle in fields like updated_by.
    model_config = ConfigDict(extra="forbid")
    api_url: StrictStr | None = Field(default=None, max_length=cfg.MAX_URL_LEN + 50)
    api_key: StrictStr | None = Field(default=None, max_length=600)
    enabled: StrictBool | None = None


def _admin_id(admin: dict) -> str:
    return str(admin.get("user_id") or "unknown")


@router.get("")
async def get_settings(admin: Annotated[dict, Depends(require_admin_dep)]) -> dict:
    return {"ok": True, **await cfg.load(require_db(), force=True)}


@router.put("")
async def put_settings(body: SettingsBody, admin: Annotated[dict, Depends(require_admin_dep)]) -> dict:
    try:
        snap = await cfg.save(require_db(), admin_id=_admin_id(admin), api_url=body.api_url,
                              api_key=body.api_key, enabled=body.enabled)
    except cfg.NoEncryptionSecret:
        raise HTTPException(503, "The server has no secret to encrypt the key with.") from None
    except ValueError as exc:
        # The validators' messages are fixed strings; they never contain the submitted value.
        raise HTTPException(422, str(exc)) from None
    return {"ok": True, **snap}


@router.delete("/key")
async def delete_key(admin: Annotated[dict, Depends(require_admin_dep)]) -> dict:
    return {"ok": True, **await cfg.clear_key(require_db(), admin_id=_admin_id(admin))}


@router.post("/test")
async def test_connection(admin: Annotated[dict, Depends(require_admin_dep)]):
    """Read-only: GET /health, then GET /projects with the saved key. Creates nothing."""
    if not await check_rate_limit_async(f"aurem-deploy-admin-test:{_admin_id(admin)}", TEST_RATE_PER_MIN):
        raise HTTPException(429, "Too many tests. Try again in a minute.")
    snap = await cfg.load(require_db(), force=True)
    if not snap["configured"]:
        return JSONResponse(status_code=409, content={"ok": False, "error": "not_configured"})
    if not await client.health():
        return {"ok": False, "stage": "health", "error": "Aurem Deploy did not answer on /health."}
    try:
        rows = await client.list_projects(ignore_switch=True)
        orgs = await client.list_orgs(ignore_switch=True)
    except client.AuremDeployError as exc:
        return {"ok": False, "stage": "projects", "error": exc.message}
    org_ids = sorted({o["id"] for o in orgs if isinstance(o.get("id"), str)})
    expected = client.expected_org_id()
    return {"ok": True, "health": True, "projects": len(rows),
            "org_ids": org_ids,
            "org_match": (org_ids == [expected]) if expected else None}
