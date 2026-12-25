"""
services/aurem_deploy_service.py - Ora's side of "Deploy with Aurem Deploy".

Owns everything that is not raw HTTP (that is services/aurem_deploy_client.py):

  * validators for anything that reaches the deployer (repo URL, branch, ids)
    and anything that reaches the browser (live URL, step text);
  * linking an Ora project to a deployer project, once, even under concurrent
    calls (an atomic claim on the cto_projects row, plus adoption of a project
    the deployer already has under our deterministic name);
  * starting a deploy at most once at a time per project, and keeping Ora's own
    record of it in `aurem_deploys` (the deployer's GET /deploy/{id} is not
    always readable with an API key, and the UI must never trust a deploy id
    the user typed).

Routes call these only AFTER they have proven the caller owns the project.
Nothing here logs or returns the deployer API key.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from services import aurem_deploy_client as client
from services.aurem_deploy_client import AuremDeployError
from services.aurem_deploy_validate import (  # noqa: F401 - re-exported: callers import these from here
    _DEPLOYER_ID_RE,
    _SHA_RE,
    ACTIVE,
    MAX_STEPS,
    TERMINAL,
    _clean_steps,
    build_repo_url,
    clean_text,
    deployer_project_name,
    is_active,
    is_terminal,
    normalize_status,
    public_view,
    safe_live_url,
    validate_branch,
    validate_repo_url,
)

logger = logging.getLogger(__name__)

LINK_LOCK_TTL_S = 60.0       # a claim older than this is a crashed worker's
LINK_WAIT_S = 8.0            # how long a second caller waits for the first link
DEPLOY_LOCK_TTL_S = 60.0
DEPLOY_WAIT_S = 3.0
ACTIVE_MAX_AGE_S = 30 * 60   # a "building" record older than this is stale
_POLL_S = 0.05

class DeployBusy(AuremDeployError):
    """Another request is already linking / starting this project's deploy."""

    def __init__(self, message: str = "A deploy for this project is already starting. Try again in a moment."):
        super().__init__(message, 409)


# ── link an Ora project to a deployer project ────────────────────────
def _valid_deployer_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _DEPLOYER_ID_RE.fullmatch(value) else None


async def _release_link_claim(db, pid: str, uid: str, token: str) -> None:
    await db.cto_projects.update_one(
        {"project_id": pid, "user_id": uid, "aurem_deploy_link_claim": token},
        {"$unset": {"aurem_deploy_link_claim": "", "aurem_deploy_link_claim_at": ""}})


async def ensure_linked(db, project: dict) -> str:
    """Deployer project id for this Ora project, creating it at most once.

    The claim is a single atomic update on the project row: only one caller can
    flip it from "no claim / expired claim" to its own token, so concurrent calls
    cannot both create a deployer project. Callers that lose the race wait for
    the winner's result.
    """
    pid, uid = project.get("project_id"), project.get("user_id")
    if not isinstance(pid, str) or not isinstance(uid, str):
        raise AuremDeployError("Project not found.", 404)
    deadline = time.monotonic() + LINK_WAIT_S
    proj_filter = {"project_id": pid, "user_id": uid}
    while True:
        fresh = await db.cto_projects.find_one(
            proj_filter,
            {"_id": 0, "aurem_deploy_project_id": 1, "github_owner": 1, "github_repo": 1, "branch": 1})
        if not fresh:
            raise AuremDeployError("Project not found.", 404)
        existing = _valid_deployer_id(fresh.get("aurem_deploy_project_id"))
        if existing:
            return existing
        token, now = uuid.uuid4().hex, time.time()
        won = await db.cto_projects.update_one(
            {**proj_filter,
             "$and": [
                 {"$or": [{"aurem_deploy_project_id": None}, {"aurem_deploy_project_id": ""}]},
                 {"$or": [{"aurem_deploy_link_claim_at": None},
                          {"aurem_deploy_link_claim_at": {"$lt": now - LINK_LOCK_TTL_S}}]},
             ]},
            {"$set": {"aurem_deploy_link_claim": token, "aurem_deploy_link_claim_at": now}})
        if won.matched_count == 1:
            break
        if time.monotonic() >= deadline:
            raise DeployBusy("This project is still being linked to Aurem Deploy. Try again in a moment.")
        await asyncio.sleep(_POLL_S)
    try:
        return await _link_as_owner(db, pid, uid, token, fresh)
    finally:
        await _release_link_claim(db, pid, uid, token)


async def _existing_projects() -> list[dict]:
    """The deployer's projects; empty (with a warning) if this key may not list them."""
    try:
        return await client.list_projects()
    except client.AuremDeployForbidden:
        logger.warning("aurem-deploy: deployer gap - GET /projects is 403 for this key; cannot look for an "
                       "existing project before creating one")
        return []


def _find_by_name(rows: list[dict], name: str, repo_url: str) -> dict | None:
    """The project we already created under this name, if any; a clash with another repo is an error."""
    for row in rows:
        if row.get("name") == name:
            if row.get("repo_url") != repo_url:
                raise AuremDeployError("A deployer project with this name already points at another repository.", 409)
            return row
    return None


async def _verified_org_id() -> str | None:
    """The key's own org, checked against AUREM_DEPLOY_ORG_ID when set.

    An enterprise key sees exactly one org via GET /orgs. A mismatch means
    the wrong key is configured (the Dec 6-14 org_default incident): refuse
    before creating anything. No orgs readable + no expectation = old
    behaviour (None, no seat wiring).
    """
    expected = client.expected_org_id()
    try:
        orgs = await client.list_orgs()
    except client.AuremDeployForbidden:
        orgs = []
    except client.AuremDeployNotConfigured:
        if expected:
            raise
        return None
    ids = [o.get("id") for o in orgs if isinstance(o.get("id"), str)]
    if expected:
        if ids != [expected]:
            raise AuremDeployError(
                "Aurem Deploy key belongs to the wrong organisation.", 502)
        return expected
    return ids[0] if len(ids) == 1 else None


_SEAT_PLAN_BY_TIER = {"free": "free", "starter": "starter", "pro": "pro",
                      "team": "team", "business": "team"}


async def _seat_plan(db, uid: str) -> str:
    try:
        row = await db.dev_users.find_one({"user_id": uid}, {"_id": 0, "tier": 1})
    except Exception:  # plan lookup must never block a deploy
        row = None
    tier = str((row or {}).get("tier") or "").lower()
    return _SEAT_PLAN_BY_TIER.get(tier, "free")


async def _link_as_owner(db, pid: str, uid: str, token: str, fresh: dict) -> str:
    try:
        repo_url = build_repo_url(fresh.get("github_owner"), fresh.get("github_repo"))
        branch = validate_branch(fresh.get("branch") or "main")
        name = deployer_project_name(pid)
    except ValueError:
        raise AuremDeployError("This project's repository can't be deployed with Aurem Deploy.", 422) from None
    org_id = await _verified_org_id()
    match = _find_by_name(await _existing_projects(), name, repo_url)
    if match is not None and org_id and match.get("org_id") not in (None, org_id):
        raise AuremDeployError(
            "Aurem Deploy key belongs to the wrong organisation.", 502)
    if match is None:
        seat = None
        if org_id:
            await client.register_seat(org_id, uid, await _seat_plan(db, uid))
            seat = uid
        match = await client.create_project(name, repo_url, branch, seat=seat)
    dpid = _valid_deployer_id(match.get("id"))
    if not dpid:
        raise AuremDeployError("Aurem Deploy returned an unusable project id.")
    org = match.get("org_id") or org_id
    if org_id and org != org_id:
        raise AuremDeployError(
            "Aurem Deploy key belongs to the wrong organisation.", 502)
    await db.cto_projects.update_one(
        {"project_id": pid, "user_id": uid, "aurem_deploy_link_claim": token},
        {"$set": {"aurem_deploy_project_id": dpid,
                  "aurem_deploy_org_id": clean_text(org, 64) if isinstance(org, str) and org else None},
         "$unset": {"aurem_deploy_link_claim": "", "aurem_deploy_link_claim_at": ""}})
    return dpid


# ── deploys ──────────────────────────────────────────────────────────
async def _find_active(db, pid: str, uid: str) -> dict | None:
    return await db.aurem_deploys.find_one(
        {"project_id": pid, "user_id": uid, "status": {"$in": sorted(ACTIVE)},
         "created_at": {"$gt": time.time() - ACTIVE_MAX_AGE_S}},
        {"_id": 0}, sort=[("created_at", -1)])


async def start_deploy(db, project: dict) -> tuple[dict, bool]:
    """(record, created). Returns the in-flight deploy instead of starting a second.

    The deployer call is made exactly once per attempt and under a short lock on
    the project row, so two clicks (or two tabs) cannot trigger two deploys.
    """
    pid, uid = project.get("project_id"), project.get("user_id")
    active = await _find_active(db, pid, uid)
    if active:
        return active, False
    dpid = await ensure_linked(db, project)
    proj_filter = {"project_id": pid, "user_id": uid}
    deadline = time.monotonic() + DEPLOY_WAIT_S
    token = uuid.uuid4().hex
    while True:
        now = time.time()
        got = await db.cto_projects.update_one(
            {**proj_filter, "$or": [{"aurem_deploy_lock_at": None},
                                    {"aurem_deploy_lock_at": {"$lt": now - DEPLOY_LOCK_TTL_S}}]},
            {"$set": {"aurem_deploy_lock": token, "aurem_deploy_lock_at": now}})
        if got.matched_count == 1:
            break
        active = await _find_active(db, pid, uid)
        if active:
            return active, False
        if time.monotonic() >= deadline:
            raise DeployBusy()
        await asyncio.sleep(_POLL_S)
    try:
        active = await _find_active(db, pid, uid)
        if active:
            return active, False
        result = await client.trigger_deploy(dpid)
        now = time.time()
        rec = {
            "deploy_id": result["deploy_id"], "project_id": pid, "user_id": uid,
            "aurem_deploy_project_id": dpid, "status": "queued", "raw_status": "queued",
            "sha": None, "steps": [], "live_url": None, "duration_ms": None,
            "created_at": now, "updated_at": now, "finished_at": None,
        }
        await db.aurem_deploys.insert_one(dict(rec))
        await db.cto_projects.update_one(proj_filter, {"$set": {"deploy_status": "queued"}})
        return rec, True
    finally:
        await db.cto_projects.update_one(
            {**proj_filter, "aurem_deploy_lock": token},
            {"$unset": {"aurem_deploy_lock": "", "aurem_deploy_lock_at": ""}})


async def _resolve_live_url(payload: dict, dpid: str | None) -> str | None:
    for cand in (payload.get("live_url"), payload.get("url")):
        url = safe_live_url(cand)
        if url:
            return url
    if not dpid:
        return None
    try:
        proj = await client.get_project(dpid)
    except AuremDeployError:
        return None
    for cand in (proj.get("live_url"), proj.get("url")):
        url = safe_live_url(cand)
        if url:
            return url
    domain = proj.get("domain")
    if isinstance(domain, str) and domain:
        return safe_live_url(f"https://{domain}")
    return None


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 9 else None


def _payload_updates(payload: dict, status: str, now: float) -> dict[str, Any]:
    """Only whitelisted, cleaned fields from the deployer's payload (never ids or owners)."""
    sha = payload.get("sha")
    updates: dict[str, Any] = {
        "status": status,
        "raw_status": clean_text(payload.get("status"), 40),
        "steps": _clean_steps(payload.get("steps")),
        "sha": sha if isinstance(sha, str) and _SHA_RE.fullmatch(sha) else None,
        "duration_ms": _int_or_none(payload.get("duration_ms")),
        "updated_at": now,
    }
    if payload.get("degraded") is True:
        updates["degraded"] = True
        updates["degraded_reason"] = clean_text(payload.get("degraded_reason"), 60)
    if is_terminal(status):
        updates["finished_at"] = now
    return updates


async def refresh_deploy(db, rec: dict, project: dict | None = None) -> dict:
    """Pull the deployer's view of one of OUR deploy records and store it.

    Terminal records are final and never call the deployer. Only whitelisted
    fields are copied from the deployer payload, so it cannot rewrite ownership.
    """
    if is_terminal(rec.get("status")):
        return rec
    dpid = rec.get("aurem_deploy_project_id") or (project or {}).get("aurem_deploy_project_id")
    try:
        payload = await client.get_deploy(rec["deploy_id"], dpid)
    except AuremDeployError:
        return {**rec, "refresh_error": True}
    status = normalize_status(payload.get("status"))
    updates = _payload_updates(payload, status, time.time())
    updates["live_url"] = await _resolve_live_url(payload, dpid) if status == "live" else None
    key = {"deploy_id": rec["deploy_id"], "project_id": rec["project_id"], "user_id": rec["user_id"]}
    res = await db.aurem_deploys.update_one({**key, "status": {"$nin": sorted(TERMINAL)}}, {"$set": updates})
    if res.matched_count == 0:  # someone else already finished it: their answer wins
        stored = await db.aurem_deploys.find_one(key, {"_id": 0})
        return stored or rec
    proj_set: dict[str, Any] = {"deploy_status": status}
    if updates["live_url"]:
        proj_set["live_url"] = updates["live_url"]
    await db.cto_projects.update_one(
        {"project_id": rec["project_id"], "user_id": rec["user_id"]}, {"$set": proj_set})
    return {**rec, **updates}


# ── custom domains (same enterprise connect, every user, own project) ──
def public_domain_view(row: Any) -> dict | None:
    """Whitelisted domain row for the browser. Anything unexpected in
    the deployer payload is dropped, never passed through."""
    if not isinstance(row, dict):
        return None
    domain = row.get("domain")
    if not isinstance(domain, str) or not domain or len(domain) > 253:
        return None
    records = []
    for rec in row.get("dns_records") or []:
        if not isinstance(rec, dict):
            continue
        rtype, host, value = rec.get("type"), rec.get("host"), rec.get("value")
        if rtype in ("A", "TXT") and isinstance(host, str) and isinstance(value, str):
            records.append({"type": rtype, "host": clean_text(host, 253),
                            "value": clean_text(value, 512)})
    return {
        "id": clean_text(row.get("id"), 128) if isinstance(row.get("id"), str) else None,
        "domain": clean_text(domain, 253),
        "source": row.get("source") if row.get("source") in ("custom", "default", "caddy") else "custom",
        "verified": bool(row.get("verified_at")),
        "txt_host": clean_text(row.get("txt_host"), 253) if isinstance(row.get("txt_host"), str) else None,
        "txt_value": clean_text(row.get("txt_value"), 512) if isinstance(row.get("txt_value"), str) else None,
        "dns_records": records,
    }


async def list_domains(db, project: dict) -> list[dict]:
    dpid = await ensure_linked(db, project)
    rows = await client.list_project_domains(dpid)
    return [v for v in (public_domain_view(r) for r in rows) if v]


async def add_domain(db, project: dict, domain: str) -> dict:
    dpid = await ensure_linked(db, project)
    row = await client.add_project_domain(dpid, domain)
    view = public_domain_view(row)
    if view is None:
        raise AuremDeployError("Aurem Deploy returned an unusable domain.", 502)
    return view


async def verify_domain(db, project: dict, domain_id: str) -> dict:
    dpid = await ensure_linked(db, project)
    out = await client.verify_project_domain(dpid, domain_id)
    return {"verified": bool(out.get("verified")),
            "reason": clean_text(out.get("reason"), 64) if isinstance(out.get("reason"), str) else None,
            "domain": public_domain_view(out.get("domain"))}


# ── project secrets: key names only ever leave the server ───────────
async def list_secret_keys(db, project: dict) -> list[str]:
    dpid = await ensure_linked(db, project)
    rows = await client.list_project_env(dpid)
    keys = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("key"), str):
            keys.append(clean_text(row["key"], 128))
    return keys


async def set_secret(db, project: dict, key: str, value: str) -> list[str]:
    dpid = await ensure_linked(db, project)
    await client.set_project_env(dpid, key, value)
    return await list_secret_keys(db, project)


async def delete_secret(db, project: dict, key: str) -> list[str]:
    dpid = await ensure_linked(db, project)
    await client.delete_project_env(dpid, key)
    return await list_secret_keys(db, project)
