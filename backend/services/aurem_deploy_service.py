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
import os
import re
import time
import unicodedata
import uuid
from typing import Any
from urllib.parse import urlsplit

from services import aurem_deploy_client as client
from services.aurem_deploy_client import AuremDeployError

logger = logging.getLogger(__name__)

LINK_LOCK_TTL_S = 60.0       # a claim older than this is a crashed worker's
LINK_WAIT_S = 8.0            # how long a second caller waits for the first link
DEPLOY_LOCK_TTL_S = 60.0
DEPLOY_WAIT_S = 3.0
ACTIVE_MAX_AGE_S = 30 * 60   # a "building" record older than this is stale
MAX_STEPS = 30
_POLL_S = 0.05

ACTIVE = frozenset({"queued", "building"})
TERMINAL = frozenset({"live", "failed"})
_STATUS_MAP = {
    "queued": "queued", "pending": "queued",
    "building": "building", "running": "building", "in_progress": "building", "deploying": "building",
    "live": "live", "green": "live", "success": "live", "succeeded": "live", "deployed": "live",
    "failed": "failed", "error": "failed", "red": "failed", "failure": "failed", "cancelled": "failed",
}

_OWNER_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_REPO_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
_PROJECT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,60}")
_DEPLOYER_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_HOST_RE = re.compile(r"[a-z0-9.-]+")


class DeployBusy(AuremDeployError):
    """Another request is already linking / starting this project's deploy."""

    def __init__(self, message: str = "A deploy for this project is already starting. Try again in a moment."):
        super().__init__(message, 409)


# ── validators ───────────────────────────────────────────────────────
def _clean_url_chars(value: str) -> bool:
    return not any(ord(ch) <= 32 or ch == "\\" for ch in value)


def _github_path(url: Any) -> str:
    """The path of a clean https://github.com URL (no creds / port / query / fragment), else ValueError."""
    if not isinstance(url, str) or not url or len(url) > 200 or not _clean_url_chars(url):
        raise ValueError("invalid repository url")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ValueError("invalid repository url") from None
    if parts.scheme != "https" or parts.netloc != "github.com" or parts.query or parts.fragment:
        raise ValueError("invalid repository url")
    return parts.path


def validate_repo_url(url: Any) -> tuple[str, str]:
    """Exact-shape check: https://github.com/<owner>/<repo>, nothing else.

    Compares the whole netloc to the literal host, so userinfo, ports, look-alike
    hosts and suffix/prefix tricks all fail. No query, fragment, .git, trailing slash.
    """
    segs = _github_path(url).split("/")
    if len(segs) != 3 or segs[0] != "":
        raise ValueError("invalid repository url")
    owner, repo = segs[1], segs[2]
    if not _OWNER_RE.fullmatch(owner) or not _REPO_RE.fullmatch(repo) or repo in (".", "..") or repo.endswith(".git"):
        raise ValueError("invalid repository url")
    return owner, repo


def build_repo_url(owner: Any, repo: Any) -> str:
    if not isinstance(owner, str) or not isinstance(repo, str):
        raise ValueError("invalid repository")  # noqa: TRY004 - callers treat every bad input as ValueError
    url = f"https://github.com/{owner}/{repo}"
    validate_repo_url(url)
    return url


def validate_branch(branch: Any) -> str:
    if not isinstance(branch, str) or not _BRANCH_RE.fullmatch(branch):
        raise ValueError("invalid branch")
    if ".." in branch or "//" in branch or "/." in branch or branch.endswith(("/", ".", ".lock")):
        raise ValueError("invalid branch")
    return branch


def deployer_project_name(project_id: Any) -> str:
    """Deterministic, so a project created just before a crash can be found again."""
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError("invalid project id")
    return f"ora-{project_id}"


def normalize_status(raw: Any) -> str:
    if not isinstance(raw, str):
        return "unknown"
    return _STATUS_MAP.get(raw.strip().lower(), "unknown")


def is_active(status: Any) -> bool:
    return status in ACTIVE


def is_terminal(status: Any) -> bool:
    return status in TERMINAL


def _live_suffixes() -> list[str]:
    raw = os.environ.get("AUREM_DEPLOY_LIVE_URL_SUFFIXES") or "auremcto.com"
    out = []
    for item in raw.split(","):
        item = item.strip().lower().lstrip(".")
        if item and _HOST_RE.fullmatch(item):
            out.append(item)
    return out


def _split_url(value: Any, max_len: int) -> tuple[Any, int | None] | None:
    """(parsed url, explicit port) for a clean string URL, else None."""
    if not isinstance(value, str) or not value or len(value) > max_len or not _clean_url_chars(value):
        return None
    try:
        parts = urlsplit(value)
        return parts, parts.port
    except ValueError:
        return None


def _https_host(value: Any) -> str | None:
    """The host of a clean https URL (no creds, no explicit port), else None."""
    split = _split_url(value, 2048)
    if split is None:
        return None
    parts, port = split
    host = parts.hostname or ""
    if (parts.scheme != "https" or parts.username is not None or parts.password is not None
            or port is not None or not host or not _HOST_RE.fullmatch(host)):
        return None
    return host


def safe_live_url(value: Any) -> str | None:
    """The URL only if it is https on an expected domain; otherwise None.

    It is shown to users as a link, so it must not be javascript:/data:, must not
    smuggle credentials or a port, and must not be a look-alike host.
    """
    host = _https_host(value)
    if host and any(host == suffix or host.endswith("." + suffix) for suffix in _live_suffixes()):
        return value
    return None


def clean_text(value: Any, limit: int = 200) -> str:
    """Plain text from an untrusted value: no control/format chars, one line, capped.

    HTML is deliberately not escaped here: the UI renders it as text, and escaping
    twice would show users `&lt;`.
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return ""
    kept = "".join(ch for ch in value if ch in "\t\n\r" or unicodedata.category(ch) not in ("Cc", "Cf"))
    return re.sub(r"\s+", " ", kept).strip()[:limit]


def _clean_steps(steps: Any) -> list[dict]:
    if not isinstance(steps, list):
        return []
    out = []
    for item in steps:
        if not isinstance(item, dict):
            continue
        out.append({"name": clean_text(item.get("name"), 120), "status": clean_text(item.get("status"), 40)})
        if len(out) >= MAX_STEPS:
            break
    return out


def public_view(rec: dict) -> dict:
    """The only shape that leaves the server: a whitelist, never the raw document."""
    status = rec.get("status")
    return {
        "deploy_id": rec.get("deploy_id"),
        "project_id": rec.get("project_id"),
        "status": status if is_active(status) or is_terminal(status) else "unknown",
        "sha": rec.get("sha") if isinstance(rec.get("sha"), str) and _SHA_RE.fullmatch(rec["sha"]) else None,
        "steps": _clean_steps(rec.get("steps")),
        "live_url": safe_live_url(rec.get("live_url")),
        "duration_ms": rec.get("duration_ms") if isinstance(rec.get("duration_ms"), int) else None,
        "created_at": rec.get("created_at"),
        "updated_at": rec.get("updated_at"),
        "finished_at": rec.get("finished_at"),
        "degraded": bool(rec.get("degraded")),
        "refresh_error": bool(rec.get("refresh_error")),
    }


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


async def _link_as_owner(db, pid: str, uid: str, token: str, fresh: dict) -> str:
    try:
        repo_url = build_repo_url(fresh.get("github_owner"), fresh.get("github_repo"))
        branch = validate_branch(fresh.get("branch") or "main")
        name = deployer_project_name(pid)
    except ValueError:
        raise AuremDeployError("This project's repository can't be deployed with Aurem Deploy.", 422) from None
    match = _find_by_name(await _existing_projects(), name, repo_url)
    if match is None:
        match = await client.create_project(name, repo_url, branch)
    dpid = _valid_deployer_id(match.get("id"))
    if not dpid:
        raise AuremDeployError("Aurem Deploy returned an unusable project id.")
    org = match.get("org_id")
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
