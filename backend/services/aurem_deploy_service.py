"""
services/aurem_deploy_service.py - Ora's side of "Deploy with Aurem Deploy".

Owns everything that is not raw HTTP (that is services/aurem_deploy_client.py):

  * validators for anything that reaches the deployer (repo URL, branch, ids)
    and anything that reaches the browser (live URL, step text);
  * linking an Ora project to a deployer project, once, even under concurrent
    calls (an atomic claim on the cto_projects row, plus adoption of a project
    the deployer already has under our deterministic name or pointing at the
    exact same repository - e.g. SPG, hosted as deployer project "spg" before
    Ora ever linked it; read paths adopt-or-return-None and never create);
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
import math
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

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


async def _require_linked(db, project: dict) -> str:
    """ensure_linked(create=True) as a plain str: never None, so no caller can
    hand an unlinked project's missing id to the deployer client."""
    dpid = await ensure_linked(db, project)
    if not dpid:
        raise AuremDeployError("This project is not linked to Aurem Deploy yet.", 409)
    return dpid


async def ensure_linked(db, project: dict, create: bool = True) -> str | None:
    """Deployer project id for this Ora project, creating it at most once.

    The claim is a single atomic update on the project row: only one caller can
    flip it from "no claim / expired claim" to its own token, so concurrent calls
    cannot both create a deployer project. Callers that lose the race wait for
    the winner's result.

    Adoption comes before creation in both modes: a deployer project under our
    deterministic name, or one pointing at the exact same repository (SPG was
    hosted as deployer project "spg" long before Ora linked it), is linked
    instead of duplicated. With create=False (read paths: status, history,
    secrets/domains listing) nothing is ever created: an unlinked project with
    no adoptable deployer project returns None.
    """
    pid, uid = project.get("project_id"), project.get("user_id")
    if not isinstance(pid, str) or not isinstance(uid, str):
        raise AuremDeployError("Project not found.", 404)
    deadline = time.monotonic() + LINK_WAIT_S
    proj_filter = {"project_id": pid, "user_id": uid}
    while True:
        fresh = await db.cto_projects.find_one(
            proj_filter,
            {"_id": 0, "aurem_deploy_project_id": 1, "github_owner": 1, "github_repo": 1, "branch": 1,
             "live_url": 1, "preview_url": 1})
        if not fresh:
            raise AuremDeployError("Project not found.", 404)
        existing = _valid_deployer_id(fresh.get("aurem_deploy_project_id"))
        if existing:
            return await _heal_stale_link(db, pid, uid, fresh, existing)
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
        return await _link_as_owner(db, pid, uid, token, fresh, create=create)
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


def _normalize_repo_url(value: Any) -> str | None:
    """Repo URL for exact-match comparison: case, ".git" and trailing slash ignored.

    Nothing else is forgiven - a different host, owner or repo never matches.
    """
    if not isinstance(value, str):
        return None
    url = value.strip().rstrip("/").lower()
    if url.endswith(".git"):
        url = url[:-4].rstrip("/")
    return url or None


def _find_by_name(rows: list[dict], name: str | None, repo_url: str) -> dict | None:
    """The project we already created under this name, if any; a clash with another repo is an error."""
    if not name:
        return None
    for row in rows:
        if row.get("name") == name:
            if _normalize_repo_url(row.get("repo_url")) != _normalize_repo_url(repo_url):
                raise AuremDeployError("A deployer project with this name already points at another repository.", 409)
            return row
    return None


def _find_by_repo(rows: list[dict], repo_url: str) -> dict | None:
    """An existing deployer project for this exact repository, whatever its name.

    This is the SPG case: hosted on Aurem Deploy as "spg" before Ora linked
    it, so Deploy Now must adopt it, never create a duplicate. Deterministic
    tie-break when several projects point at one repo: one that is actually
    live (live_sha / live_slot present - the deployer row has no domain or
    live_url field) first, then oldest created_at, then id.
    """
    target = _normalize_repo_url(repo_url)
    matches = [row for row in rows
               if _valid_deployer_id(row.get("id"))
               and _normalize_repo_url(row.get("repo_url")) == target]
    if not matches:
        return None

    def rank(row: dict) -> tuple:
        # A configured project (build/start commands set, e.g. SPG) beats a
        # bare duplicate Ora auto-created with defaults, live or not.
        configured = bool(row.get("build_command")) or bool(row.get("start_command"))
        created = _parse_ts(row.get("created_at"))  # ISO string on deployer rows
        return (0 if _is_live(row) else 1,
                0 if configured else 1,
                created if created is not None else math.inf,
                str(row.get("id")))

    return min(matches, key=rank)


def _is_live(row: dict) -> bool:
    return bool(row.get("live_sha")) or row.get("live_slot") not in (None, "", False)


async def _heal_stale_link(db, pid: str, uid: str, fresh: dict, existing: str) -> str:
    """Relink a stale Ora-created duplicate to the live hosted project.

    Before adoption existed, Deploy Now created an "ora-p-*" duplicate with
    default dirs/commands and no env or domains, and the stored link then
    won forever (SPG: duplicate proj_46130498b98a vs live "spg"). Heal
    only that exact shape: the linked project is Ora-named, never went
    live, and another project for the same repo+branch in the same org
    IS live. A user's own project, a live link, or any doubt keeps the
    stored link - healing must never break a working deploy.
    """
    try:
        repo_url = build_repo_url(fresh.get("github_owner"), fresh.get("github_repo"))
    except Exception:
        return existing
    try:
        rows = await _existing_projects()
        current = next((r for r in rows if r.get("id") == existing), None)
        best = _find_by_repo(rows, repo_url)
        if current is None or best is None or best.get("id") == existing:
            return existing
        if not str(current.get("name") or "").startswith("ora-p-"):
            return existing
        if _is_live(current) or not _is_live(best):
            return existing
        branch = fresh.get("branch") or "main"
        if best.get("branch") not in (None, "", branch):
            return existing
        if current.get("org_id") and best.get("org_id") not in (None, current.get("org_id")):
            return existing
        org_id = await _verified_org_id()
        if org_id and best.get("org_id") not in (None, org_id):
            return existing
        dpid = _valid_deployer_id(best.get("id"))
        if not dpid:
            return existing
        now = time.time()
        won = await db.cto_projects.update_one(
            {"project_id": pid, "user_id": uid,
             "aurem_deploy_project_id": existing,
             "$or": [{"aurem_deploy_link_claim_at": None},
                     {"aurem_deploy_link_claim_at": {"$lt": now - LINK_LOCK_TTL_S}}]},
            {"$set": {"aurem_deploy_project_id": dpid,
                      "aurem_deploy_org_id": clean_text(best.get("org_id") or org_id, 64)
                      if isinstance(best.get("org_id") or org_id, str) else None},
             "$unset": {"aurem_deploy_link_claim": "", "aurem_deploy_link_claim_at": ""}})
        if won.matched_count == 1:
            logger.warning("aurem-deploy: healed stale duplicate link %s -> %s", existing, dpid)
            return dpid
        return existing
    except Exception:
        logger.warning("aurem-deploy: stale-link heal check failed; keeping %s", existing)
        return existing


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


async def _link_as_owner(db, pid: str, uid: str, token: str, fresh: dict,
                         create: bool = True) -> str | None:
    try:
        repo_url = build_repo_url(fresh.get("github_owner"), fresh.get("github_repo"))
        # Branch only matters when creating; a read path adopting an existing
        # project must not fail over a branch it will never send.
        branch = validate_branch(fresh.get("branch") or "main") if create else "main"
        try:
            name: str | None = deployer_project_name(pid)
        except ValueError:
            if create:
                raise
            name = None
    except ValueError:
        if not create:
            return None  # no usable repo: nothing to adopt, and reads never create
        raise AuremDeployError("This project's repository can't be deployed with Aurem Deploy.", 422) from None
    # Org verification applies to adoption exactly as to creation: a repo match
    # under the wrong org's key must never be linked.
    org_id = await _verified_org_id()
    rows = await _existing_projects()
    # Name check only for the clash error: a stale ora-p-* duplicate under
    # our name must never beat the live hosted project for the same repo.
    _find_by_name(rows, name, repo_url)
    match = _find_by_repo(rows, repo_url)
    if match is not None and org_id and match.get("org_id") not in (None, org_id):
        raise AuremDeployError(
            "Aurem Deploy key belongs to the wrong organisation.", 502)
    if match is None and not create:
        return None
    if match is None:
        seat = None
        if org_id:
            await client.register_seat(org_id, uid, await _seat_plan(db, uid))
            seat = uid
        if name is None:  # unreachable: create=True re-raises above; keeps the type honest
            raise AuremDeployError("This project's repository can't be deployed with Aurem Deploy.", 422)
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


# ── deploy status for the Preview panel ──────────────────────────────
_AVAILABILITY_REASONS = frozenset({"available", "disabled", "key_unreadable", "not_configured"})


def _is_deploy_host_url(value: Any) -> bool:
    """True for an https URL on *.deploy.auremcto.com (already hosted with us)."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
        return (parts.scheme == "https" and parts.username is None and parts.password is None
                and parts.port is None and host.endswith(".deploy.auremcto.com"))
    except ValueError:
        return False


async def deploy_status(db, project: dict, *, available: bool, reason: str) -> dict:
    """{available, reason, hosted, linked, live_url} - booleans only, no ids.

    Hosted means this project already lives on Aurem Deploy: Ora has it
    linked, its live/preview URL is a *.deploy.auremcto.com host, or the
    deployer already has a project for this exact repository (adopted here,
    never created - SPG/"spg" is the case this exists for). When Deploy is
    unavailable the deployer is not called at all; local signals still count,
    so the panel can say "hosted" instead of offering a VPS.
    """
    pid, uid = project.get("project_id"), project.get("user_id")
    fresh = None
    if isinstance(pid, str) and isinstance(uid, str):
        fresh = await db.cto_projects.find_one(
            {"project_id": pid, "user_id": uid},
            {"_id": 0, "project_id": 1, "user_id": 1, "github_owner": 1, "github_repo": 1,
             "branch": 1, "aurem_deploy_project_id": 1, "live_url": 1, "preview_url": 1})
    row = fresh or project
    linked = _valid_deployer_id(row.get("aurem_deploy_project_id")) is not None
    live_url = safe_live_url(row.get("live_url")) or safe_live_url(row.get("preview_url"))
    hosted = linked or _is_deploy_host_url(row.get("live_url")) \
        or _is_deploy_host_url(row.get("preview_url"))
    if available and not linked and fresh:
        try:
            adopted = await ensure_linked(db, row, create=False)
        except Exception as exc:  # noqa: BLE001 - status must answer even if the deployer cannot
            logger.warning("aurem-deploy: deploy-status adoption check failed error=%s",
                           type(exc).__name__)
            adopted = None
        if adopted:
            linked = True
            hosted = True
    return {
        "available": bool(available),
        "reason": reason if reason in _AVAILABILITY_REASONS
                  else ("available" if available else "not_configured"),
        "hosted": bool(hosted),
        "linked": bool(linked),
        "live_url": live_url,
    }


# ── deploys ──────────────────────────────────────────────────────────
async def _find_active(db, pid: str, uid: str) -> dict | None:
    return await db.aurem_deploys.find_one(
        {"project_id": pid, "user_id": uid, "status": {"$in": sorted(ACTIVE)},
         "created_at": {"$gt": time.time() - ACTIVE_MAX_AGE_S}},
        {"_id": 0}, sort=[("created_at", -1)])


async def start_deploy(db, project: dict, sha: str | None = None,
                       rollback_from: str | None = None) -> tuple[dict, bool]:
    """(record, created). Returns the in-flight deploy instead of starting a second.

    The deployer call is made exactly once per attempt and under a short lock on
    the project row, so two clicks (or two tabs) cannot trigger two deploys.
    """
    pid, uid = project.get("project_id"), project.get("user_id")
    if not isinstance(pid, str) or not isinstance(uid, str):
        raise AuremDeployError("Project not found.", 404)
    active = await _find_active(db, pid, uid)
    if active:
        return active, False
    dpid = await _require_linked(db, project)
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
        result = await client.trigger_deploy(dpid, sha)
        now = time.time()
        rec = {
            "deploy_id": result["deploy_id"], "project_id": pid, "user_id": uid,
            "aurem_deploy_project_id": dpid, "status": "queued", "raw_status": "queued",
            "sha": sha, "rollback_from": rollback_from, "steps": [],
            "live_url": None, "duration_ms": None,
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


# ── deploy history: Ora records merged with the deployer's own ───────
def _parse_ts(value: Any) -> float | None:
    """Epoch seconds from an epoch number or an ISO-8601 string, else None.

    Ora records store epoch floats; the deployer's public_deploy rows carry
    ISO strings. Both must sort together, newest first.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if not math.isfinite(ts) or ts <= 0:
            return None
        return ts / 1000.0 if ts > 10 ** 12 else ts  # epoch milliseconds
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return _parse_ts(float(text))
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _steps_with_logs(steps: Any) -> list[dict]:
    """Cleaned steps for history, including a capped log tail per step.

    public_view/_clean_steps keep only name+status (the live-refresh shape);
    history is where the user reads old deploy logs, so the tail is included
    here - cleaned and capped like every other deployer-supplied text.
    """
    if not isinstance(steps, list):
        return []
    out = []
    for item in steps:
        if not isinstance(item, dict):
            continue
        step = {"name": clean_text(item.get("name"), 120),
                "status": clean_text(item.get("status"), 40)}
        log_tail = clean_text(item.get("log_tail"), 500)
        if log_tail:
            step["log_tail"] = log_tail
        out.append(step)
        if len(out) >= MAX_STEPS:
            break
    return out


def _history_view(rec: dict) -> dict:
    view = public_view(rec)
    view["steps"] = _steps_with_logs(rec.get("steps"))
    return view


def _deployer_deploy_view(row: dict, pid: str) -> dict | None:
    """One deployer public_deploy row in public_view shape, or None if unusable.

    Row shape: {id, project_id, sha, status, created_at ISO, steps[...]} -
    deploy_id/commit_sha spellings are accepted too. Only whitelisted fields
    survive; the live URL must pass the same safe check as Ora's own.
    """
    deploy_id = _valid_deployer_id(row.get("deploy_id")) or _valid_deployer_id(row.get("id"))
    if not deploy_id:
        return None
    live_url = safe_live_url(row.get("live_url")) or safe_live_url(row.get("url"))
    if not live_url and isinstance(row.get("domain"), str) and row["domain"]:
        live_url = safe_live_url(f"https://{row['domain']}")
    rec = {
        "deploy_id": deploy_id,
        "project_id": pid,
        "status": normalize_status(row.get("status")),
        "sha": row.get("sha") or row.get("commit_sha"),
        "steps": row.get("steps"),
        "live_url": live_url,
        "duration_ms": _int_or_none(row.get("duration_ms")),
        "created_at": _parse_ts(row.get("created_at")),
        "updated_at": _parse_ts(row.get("updated_at")),
        "finished_at": _parse_ts(row.get("finished_at")),
        "degraded": row.get("degraded") is True,
    }
    return _history_view(rec)


async def list_deploy_history(db, project: dict, limit: int = 20) -> list[dict]:
    """Newest-first deploy history: Ora's records plus the deployer's own.

    Deploys that happened outside Ora (SPG was deployed on Aurem Deploy
    directly) only exist in the deployer's list, so both are merged and
    deduped by deploy_id, preferring Ora's record. Linking here is
    adopt-only (create=False): viewing history never creates a project.
    Any deployer failure is best-effort - Ora's rows still return.
    """
    pid, uid = project.get("project_id"), project.get("user_id")
    if not isinstance(pid, str) or not isinstance(uid, str):
        raise AuremDeployError("Project not found.", 404)
    ora_rows = await db.aurem_deploys.find(
        {"project_id": pid, "user_id": uid}, {"_id": 0}
    ).sort("created_at", -1).limit(limit).to_list(limit)
    views: dict[str, dict] = {}
    anonymous: list[dict] = []
    for rec in ora_rows:
        view = _history_view(rec)
        if isinstance(view.get("deploy_id"), str) and view["deploy_id"]:
            views.setdefault(view["deploy_id"], view)
        else:
            anonymous.append(view)
    try:
        dpid = await ensure_linked(db, project, create=False)
        deployer_rows = await client.list_deploys(dpid, limit=limit) if dpid else []
    except Exception as exc:  # noqa: BLE001 - history is best-effort; log the type only
        logger.warning("aurem-deploy: deployer history unavailable error=%s", type(exc).__name__)
        deployer_rows = []
    for row in deployer_rows:
        if not isinstance(row, dict):
            continue
        dview = _deployer_deploy_view(row, pid)
        if dview and dview["deploy_id"] not in views:
            views[dview["deploy_id"]] = dview
    merged = list(views.values()) + anonymous
    merged.sort(key=lambda v: (_parse_ts(v.get("created_at")) or 0.0,
                               str(v.get("deploy_id") or "")), reverse=True)
    return merged[:limit]



async def rollback_deploy(db, project: dict, *, from_sha: str, to_sha: str) -> tuple[dict, bool]:
    """Roll the latest Live deploy back to the previous Live commit.

    Real pipeline, not a button trick: the previous Live sha is sent to
    the deployer as a fresh deploy of that exact commit, through the
    same locked start_deploy path (one at a time, Ora record, polling).
    The target is never trusted from the client - history must prove
    from_sha is the newest Live sha and to_sha the next distinct Live
    sha, otherwise the request is stale/invented and nothing triggers.
    """
    if not (isinstance(from_sha, str) and _SHA_RE.fullmatch(from_sha)
            and isinstance(to_sha, str) and _SHA_RE.fullmatch(to_sha)
            and from_sha != to_sha):
        raise AuremDeployError("Invalid rollback target.", 422)
    history = await list_deploy_history(db, project, limit=20)
    live_shas: list[str] = []
    for row in history:
        sha = row.get("sha")
        if row.get("status") == "live" and isinstance(sha, str) and _SHA_RE.fullmatch(sha):
            if sha not in live_shas:
                live_shas.append(sha)
    if len(live_shas) < 2 or live_shas[0] != from_sha or live_shas[1] != to_sha:
        raise AuremDeployError(
            "Rollback target is no longer the previous live deploy. Refresh and try again.", 409)
    return await start_deploy(db, project, sha=to_sha, rollback_from=from_sha)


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


async def list_domains(db, project: dict, create: bool = False) -> list[dict]:
    """Domains on the linked deployer project; empty when not linked.

    A read must never create a deployer project just because the user opened
    the panel - adoption of an existing project still happens, creation is
    left to Deploy Now / add-domain.
    """
    dpid = await ensure_linked(db, project, create=create)
    if not dpid:
        return []
    rows = await client.list_project_domains(dpid)
    return [v for v in (public_domain_view(r) for r in rows) if v]


async def add_domain(db, project: dict, domain: str) -> dict:
    dpid = await _require_linked(db, project)
    row = await client.add_project_domain(dpid, domain)
    view = public_domain_view(row)
    if view is None:
        raise AuremDeployError("Aurem Deploy returned an unusable domain.", 502)
    return view


async def verify_domain(db, project: dict, domain_id: str) -> dict:
    dpid = await _require_linked(db, project)
    out = await client.verify_project_domain(dpid, domain_id)
    return {"verified": bool(out.get("verified")),
            "reason": clean_text(out.get("reason"), 64) if isinstance(out.get("reason"), str) else None,
            "domain": public_domain_view(out.get("domain"))}


# ── project secrets: key names only ever leave the server ───────────
async def list_secret_keys(db, project: dict, create: bool = False) -> list[str]:
    """Secret key names on the linked deployer project; empty when not linked.

    Same read rule as list_domains: adopt an existing project, never create
    one on view. set/delete ensure the link (creating if needed) first.
    """
    dpid = await ensure_linked(db, project, create=create)
    if not dpid:
        return []
    rows = await client.list_project_env(dpid)
    keys = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("key"), str):
            keys.append(clean_text(row["key"], 128))
    return keys


async def set_secret(db, project: dict, key: str, value: str) -> list[str]:
    dpid = await _require_linked(db, project)
    await client.set_project_env(dpid, key, value)
    return await list_secret_keys(db, project)


async def delete_secret(db, project: dict, key: str) -> list[str]:
    dpid = await _require_linked(db, project)
    await client.delete_project_env(dpid, key)
    return await list_secret_keys(db, project)


async def reveal_secret(db, project: dict, key: str) -> str | None:
    """The saved value for ONE key, for the project owner only.

    The router authenticates, proves ownership, requires write
    permission and rate-limits before calling this; the value is
    returned once with no-store and is never logged here. Returns
    None when the project is unlinked or the key does not exist, so
    missing and not-yours look the same. Every other secret stays
    hidden: only the exact requested key's value leaves.
    """
    dpid = await ensure_linked(db, project, create=False)
    if not dpid:
        return None
    rows = await client.list_project_env(dpid)
    for row in rows:
        if isinstance(row, dict) and row.get("key") == key:
            value = row.get("value")
            return value if isinstance(value, str) else None
    return None
