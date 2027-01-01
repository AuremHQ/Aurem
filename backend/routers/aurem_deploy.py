"""
routers/aurem_deploy.py - deploy an Ora project through Aurem Deploy.

  POST /projects/{project_id}/deploy                 start (or return the in-flight) deploy
  POST /projects/{project_id}/rollback               confirmed rollback to previous Live sha
  GET  /projects/{project_id}/deploy-status          hosted/linked/available for the Preview panel
  GET  /projects/{project_id}/domains                custom domains on the hosting platform
  POST /projects/{project_id}/domains                add a custom domain (TXT verify next)
  POST /projects/{project_id}/domains/{id}/verify    prove ownership via the TXT record
  GET  /projects/{project_id}/deploys                Ora's records merged with the deployer's history
  GET  /projects/{project_id}/deploy/{deploy_id}     refresh + return one deploy (status, steps, live URL)
  GET  /aurem-deploy/availability                    {available, reason} - one coarse word, no settings

Mounted under /api/aurem-dev (the SPA's base) and under /api (the public contract).
Same router object, so both doors run the same checks.

Order of every handler (do not reorder):
  1. authenticate (current_dev) and check the team permission on "deploy";
  2. prove the caller's account owns the project - and, for the detail route,
     that the deploy belongs to that project in Ora's own records - BEFORE any
     deployer call. Missing and not-yours give the same 403 so ids cannot be probed;
  3. 503 if Aurem Deploy is not configured (so a non-owner never learns that) -
     except deploy-status, whose whole job is reporting that state to the owner;
  4. per user+project rate limit;
  5. only then talk to the deployer. Read routes adopt an existing deployer
     project (exact repo match) but never create one on view.

The deployer API key lives in the server environment only; nothing here reads,
logs or returns it. Anything that came from the deployer is whitelisted and
cleaned by services/aurem_deploy_service.public_view before it leaves.
"""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Body, Header, HTTPException, Response

from cto_services.auth import current_dev
from cto_services.db import require_db
from services import aurem_deploy_client as client
from services import aurem_deploy_config as cfg
from services import aurem_deploy_service as svc
from services.rate_limiter import check_rate_limit_async
from services.team_permissions import check_permission

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/projects", tags=["Aurem Deploy"])
# Lets the UI ask "should I show the Deploy option?" - a yes/no only, never the settings.
public_router = APIRouter(prefix="/aurem-deploy", tags=["Aurem Deploy"])

DEPLOY_RATE_PER_MIN = 3
READ_RATE_PER_MIN = 60
LIST_LIMIT = 20

_PROJECT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,60}")
_DEPLOY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PROJECT_FIELDS = {"_id": 0, "project_id": 1, "user_id": 1, "github_owner": 1, "github_repo": 1,
                   "branch": 1, "aurem_deploy_project_id": 1, "live_url": 1, "preview_url": 1}


def _no_access() -> HTTPException:
    # One answer for "does not exist" and "not yours": ids cannot be probed.
    return HTTPException(403, "You don't have access to this project.")


def _to_http(exc: client.AuremDeployError) -> HTTPException:
    if isinstance(exc, client.AuremDeployNotConfigured):
        return HTTPException(503, "Deploying is not available right now.")
    if isinstance(exc, svc.DeployBusy):
        return HTTPException(409, exc.message)
    if exc.status_code in (409, 422):
        return HTTPException(exc.status_code, exc.message)
    # exc.message is fixed text + a status code; a deployer 403 adds only the
    # client's allowlisted/sanitized reason, never the raw deployer body.
    return HTTPException(502, exc.message)


async def _owned_project(db, account: str, project_id: str) -> dict:
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise _no_access()
    project = await db.cto_projects.find_one({"project_id": project_id, "user_id": account}, _PROJECT_FIELDS)
    if not project:
        raise _no_access()
    return project


async def _owned_deploy(db, account: str, project_id: str, deploy_id: str) -> dict:
    """The deploy record, only if it belongs to this project in Ora's own records."""
    if not isinstance(deploy_id, str) or not _DEPLOY_ID_RE.fullmatch(deploy_id):
        raise _no_access()
    rec = await db.aurem_deploys.find_one(
        {"deploy_id": deploy_id, "project_id": project_id, "user_id": account}, {"_id": 0})
    if not rec:
        raise _no_access()
    return rec


async def _ensure_available(db) -> None:
    """503 unless Aurem Deploy is configured and switched on (env, or the admin's saved settings)."""
    try:
        await cfg.load(db)  # admin-stored key / URL / on-off switch (env still wins)
    except Exception as exc:  # noqa: BLE001 - a settings read failure must not become a 500 or leak text
        logger.error("aurem-deploy: settings load failed error=%s", type(exc).__name__)
        raise HTTPException(503, "Deploying is not available right now.") from None
    if not client.is_configured():
        raise HTTPException(503, "Deploying is not available right now.")


async def _authorize(authorization: str | None, level: str, project_id: str, *,
                     deploy_id: str | None = None, kind: str, require_available: bool = True):
    me = await current_dev(authorization)
    db = require_db()
    ctx = await check_permission(me, "deploy", level, db=db)
    account = ctx["effective_account_id"]
    project = await _owned_project(db, account, project_id)
    rec = await _owned_deploy(db, account, project_id, deploy_id) if deploy_id is not None else None
    if require_available:
        await _ensure_available(db)
    limit = (DEPLOY_RATE_PER_MIN if kind in ("deploy", "domain-write")
             else 10 if kind == "secret-reveal" else READ_RATE_PER_MIN)
    if not await check_rate_limit_async(f"aurem-{kind}:{account}:{project_id}", limit):
        raise HTTPException(429, "Too many requests. Try again in a minute.")
    return db, project, rec


@router.post("/{project_id}/deploy")
async def start_deploy(project_id: str, response: Response,
                       authorization: str | None = Header(None)) -> dict:
    """Start a deploy of the project's linked repository (its default branch head).

    The request body is ignored on purpose: the repository, branch and commit
    come from Ora's own project record, never from the client.
    """
    db, project, _ = await _authorize(authorization, "write", project_id, kind="deploy")
    try:
        rec, created = await svc.start_deploy(db, project)
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - last resort: log the type only, never the text
        # Type only: an unexpected exception's text or traceback could carry request headers.
        logger.error("aurem-deploy: start failed project=%s error=%s", project_id, type(exc).__name__)
        raise HTTPException(500, "Couldn't start the deploy.") from None
    response.status_code = 202 if created else 200
    return {"ok": True, "created": created, **svc.public_view(rec)}



@router.post("/{project_id}/rollback")
async def rollback_deploy(project_id: str, response: Response, body: dict = Body(...),
                          authorization: str | None = Header(None)) -> dict:
    """Confirmed rollback of the latest Live deploy to the previous Live sha.

    Confirmation is a server gate, not just a UI dialog: without
    confirm=true nothing triggers. from/to shas are re-proven against
    deploy history in the service, so a stale or invented target
    cannot deploy an arbitrary commit.
    """
    db, project, _ = await _authorize(authorization, "write", project_id, kind="deploy")
    if not isinstance(body, dict) or body.get("confirm") is not True:
        raise HTTPException(422, "Rollback needs confirmation.")
    from_sha, to_sha = body.get("from_sha"), body.get("to_sha")
    if not (isinstance(from_sha, str) and isinstance(to_sha, str)):
        raise HTTPException(422, "Invalid rollback target.")
    try:
        rec, created = await svc.rollback_deploy(db, project, from_sha=from_sha, to_sha=to_sha)
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - log the type only
        logger.error("aurem-deploy: rollback failed project=%s error=%s", project_id, type(exc).__name__)
        raise HTTPException(500, "Couldn't start the rollback.") from None
    response.status_code = 202 if created else 200
    return {"ok": True, "created": created, "rollback_from": from_sha,
            "rollback_to": to_sha, **svc.public_view(rec)}


@router.get("/{project_id}/deploy-status")
async def deploy_status(project_id: str, authorization: str | None = Header(None)) -> dict:
    """Hosted/linked/available for the Preview panel - never a 503.

    The panel used to gate on global availability alone, so a project already
    hosted on Aurem Deploy (SPG) was offered a VPS. This answers per project:
    hosted if linked, on a *.deploy.auremcto.com URL, or already on the
    deployer under this exact repository (adopted, never created here).
    """
    db, project, _ = await _authorize(authorization, "read", project_id, kind="read",
                                      require_available=False)
    try:
        snap = await cfg.load(db)
        available, reason = bool(snap["available"]), snap["reason"]
    except Exception as exc:  # noqa: BLE001 - report coarse state, never leak settings text
        logger.error("aurem-deploy: deploy-status settings load failed error=%s", type(exc).__name__)
        available, reason = False, "not_configured"
    try:
        status = await svc.deploy_status(db, project, available=available, reason=reason)
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - log the type only
        logger.error("aurem-deploy: deploy-status failed project=%s error=%s",
                     project_id, type(exc).__name__)
        raise HTTPException(500, "Couldn't read the deploy status.") from None
    return {"ok": True, **status}


@router.get("/{project_id}/deploys")
async def list_deploys(project_id: str, authorization: str | None = Header(None)) -> dict:
    # No 503 gate: old deploy logs must stay visible even when the Aurem
    # Deploy API key is disconnected (Ora's own records always return;
    # the deployer merge inside is best-effort).
    db, project, _ = await _authorize(authorization, "read", project_id, kind="read",
                                      require_available=False)
    try:
        await cfg.load(db)  # push admin-stored key/URL into the client if present
    except Exception as exc:  # noqa: BLE001 - history still returns Ora's rows
        logger.error("aurem-deploy: history settings load failed error=%s", type(exc).__name__)
    deploys = await svc.list_deploy_history(db, project, limit=LIST_LIMIT)
    return {"ok": True, "deploys": deploys}


@router.get("/{project_id}/deploy/{deploy_id}")
async def get_deploy(project_id: str, deploy_id: str,
                     authorization: str | None = Header(None)) -> dict:
    db, project, rec = await _authorize(authorization, "read", project_id, deploy_id=deploy_id, kind="read")
    try:
        out = await svc.refresh_deploy(db, rec, project)
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - last resort: log the type only, never the text
        logger.error("aurem-deploy: refresh failed project=%s deploy=%s error=%s",
                     project_id, deploy_id, type(exc).__name__)
        raise HTTPException(500, "Couldn't read the deploy status.") from None
    return {"ok": True, **svc.public_view(out)}


# ── custom domains: same enterprise connect, every user, own project ──
@router.get("/{project_id}/domains")
async def list_domains(project_id: str, authorization: str | None = Header(None)) -> dict:
    db, project, _ = await _authorize(authorization, "read", project_id, kind="read")
    try:
        return {"ok": True, "domains": await svc.list_domains(db, project, create=False)}
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None


@router.post("/{project_id}/domains", status_code=201)
async def add_domain(project_id: str, body: dict = Body(...),
                     authorization: str | None = Header(None)) -> dict:
    db, project, _ = await _authorize(authorization, "write", project_id, kind="domain-write")
    domain = body.get("domain") if isinstance(body, dict) else None
    if not isinstance(domain, str) or not domain.strip():
        raise HTTPException(422, "Enter a domain like app.example.com.")
    try:
        return {"ok": True, "domain": await svc.add_domain(db, project, domain)}
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None


@router.post("/{project_id}/domains/{domain_id}/verify")
async def verify_domain(project_id: str, domain_id: str,
                        authorization: str | None = Header(None)) -> dict:
    db, project, _ = await _authorize(authorization, "write", project_id, kind="domain-write")
    if not _DEPLOY_ID_RE.fullmatch(domain_id or ""):
        raise _no_access()
    try:
        return {"ok": True, **await svc.verify_domain(db, project, domain_id)}
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None


# ── project secrets (env vars): hidden by default, owner reveal only ─
@router.get("/{project_id}/secrets")
async def list_secrets(project_id: str, authorization: str | None = Header(None)) -> dict:
    db, project, _ = await _authorize(authorization, "read", project_id, kind="read")
    try:
        return {"ok": True, "keys": await svc.list_secret_keys(db, project, create=False)}
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None


@router.post("/{project_id}/secrets")
async def set_secret(project_id: str, body: dict = Body(...),
                     authorization: str | None = Header(None)) -> dict:
    db, project, _ = await _authorize(authorization, "write", project_id, kind="domain-write")
    key = body.get("key") if isinstance(body, dict) else None
    value = body.get("value") if isinstance(body, dict) else None
    if not isinstance(key, str) or not isinstance(value, str):
        raise HTTPException(422, "Enter a secret name and value.")
    try:
        return {"ok": True, "keys": await svc.set_secret(db, project, key, value)}
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None


@router.post("/{project_id}/secrets/{key}/reveal")
async def reveal_secret(project_id: str, key: str, response: Response,
                        authorization: str | None = Header(None)) -> dict:
    """Show the owner their own saved token for one key (eye / Edit).

    Write permission + ownership + a tight rate limit gate this, the
    answer is no-store, and the value is never logged. Edit saves via
    POST /secrets, which upserts on the deployer, so the pipeline
    uses the new token from the next deploy.
    """
    db, project, _ = await _authorize(authorization, "write", project_id, kind="secret-reveal")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key or ""):
        raise _no_access()
    try:
        value = await svc.reveal_secret(db, project, key)
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None
    if value is None:
        raise _no_access()
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True, "key": key, "value": value}


@router.delete("/{project_id}/secrets/{key}")
async def delete_secret(project_id: str, key: str,
                        authorization: str | None = Header(None)) -> dict:
    db, project, _ = await _authorize(authorization, "write", project_id, kind="domain-write")
    try:
        return {"ok": True, "keys": await svc.delete_secret(db, project, key)}
    except client.AuremDeployError as exc:
        raise _to_http(exc) from None


@public_router.get("/availability")
async def availability(authorization: str | None = Header(None)) -> dict:
    """{available, reason}: reason is available|disabled|key_unreadable|not_configured."""
    await current_dev(authorization)
    try:
        return await cfg.availability(require_db())
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - last resort: log the type only
        logger.error("aurem-deploy: availability failed error=%s", type(exc).__name__)
        return {"available": False, "reason": "not_configured"}
