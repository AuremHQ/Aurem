"""
services/aurem_deploy_client.py - thin REST client for Aurem Deploy (aurem-deployer).

Ora's backend talks to the deployer with one org-scoped API key. Ora owns user
isolation (every Ora route checks project ownership before calling in here), so
this module only moves HTTP and keeps three promises:

  * The key comes from AUREM_DEPLOY_API_KEY at call time and is never put in a
    log line, an exception message or a return value. Error text is built from
    fixed strings and the HTTP status, never from the response body or the
    underlying exception (either could echo the Authorization header).
  * Only idempotent reads are retried (5xx / network, max 2, backoff).
    create_project and trigger_deploy are sent once: a timeout after the server
    acted would otherwise create a duplicate project or a second deploy.
  * bypass_ci_gate / cutover are admin-only on the deployer and are never sent.

Config: AUREM_DEPLOY_API_KEY (required), AUREM_DEPLOY_API_URL (default
http://127.0.0.1:8900, the deployer's localhost listener on the same VPS).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8900"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_MAX_RETRIES = 2
_BACKOFF_BASE_S = 0.5
_MAX_LIST = 50

_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")

# Tests swap this for an httpx.MockTransport; production leaves it None.
_TRANSPORT: Optional[httpx.AsyncBaseTransport] = None


class AuremDeployError(Exception):
    """Deployer call failed. `message` is safe to show to a user."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code

    def __str__(self) -> str:
        return self.message


class AuremDeployNotConfigured(AuremDeployError):
    """No usable key / URL. Routes turn this into HTTP 503."""


class AuremDeployForbidden(AuremDeployError):
    """Deployer answered 403 (key lacks the scope for that call)."""

    def __init__(self, message: str = "Aurem Deploy refused this request (HTTP 403)."):
        super().__init__(message, 403)


# ── config ───────────────────────────────────────────────────────────
def _api_key() -> str:
    key = (os.environ.get("AUREM_DEPLOY_API_KEY") or "").strip()
    if not key:
        raise AuremDeployNotConfigured("Aurem Deploy is not configured.")
    return key


def is_configured() -> bool:
    return bool((os.environ.get("AUREM_DEPLOY_API_KEY") or "").strip())


def base_url() -> str:
    raw = (os.environ.get("AUREM_DEPLOY_API_URL") or "").strip() or DEFAULT_BASE_URL
    parts = urlsplit(raw)
    ok = (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and not parts.query
        and not parts.fragment
    )
    if not ok:
        raise AuremDeployNotConfigured("Aurem Deploy URL is not valid.")
    return raw.rstrip("/")


# ── validation (everything that ends up in a path or body) ───────────
def _check_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise AuremDeployError(f"Invalid {label}.")
    return value


def _check_sha(sha: Any) -> Optional[str]:
    if sha is None:
        return None
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise AuremDeployError("Invalid commit sha.")
    return sha


def _clamp_limit(limit: Any) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return 20
    return max(1, min(_MAX_LIST, n))


# ── transport ────────────────────────────────────────────────────────
async def _request(
    method: str,
    path: str,
    *,
    json_body: Optional[dict] = None,
    params: Optional[dict] = None,
    retry: bool = False,
    auth: bool = True,
) -> Any:
    """One deployer call. Returns parsed JSON (dict or list)."""
    url = base_url() + path
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {_api_key()}"
    attempts = 1 + (_MAX_RETRIES if retry else 0)
    last: Optional[AuremDeployError] = None
    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(_BACKOFF_BASE_S * (2 ** (attempt - 1)))
        try:
            async with httpx.AsyncClient(
                timeout=TIMEOUT, follow_redirects=False, transport=_TRANSPORT
            ) as http:
                resp = await http.request(method, url, headers=headers, json=json_body, params=params)
        except httpx.HTTPError:
            # The exception text can contain the request headers: never include it.
            logger.warning("aurem-deploy %s %s: network error (attempt %d)", method, path, attempt + 1)
            last = AuremDeployError("Aurem Deploy is unreachable.")
            continue
        code = resp.status_code
        if code >= 500:
            logger.warning("aurem-deploy %s %s: HTTP %d (attempt %d)", method, path, code, attempt + 1)
            last = AuremDeployError(f"Aurem Deploy had an internal error (HTTP {code}).", code)
            continue
        if code == 403:
            raise AuremDeployForbidden()
        if 300 <= code < 400:
            raise AuremDeployError(f"Aurem Deploy sent an unexpected redirect (HTTP {code}).", code)
        if code >= 400:
            raise AuremDeployError(f"Aurem Deploy rejected the request (HTTP {code}).", code)
        try:
            return resp.json()
        except ValueError:
            raise AuremDeployError("Aurem Deploy returned a response that is not JSON.", code) from None
    assert last is not None
    raise last


def _as_dict(data: Any) -> dict:
    if not isinstance(data, dict):
        raise AuremDeployError("Aurem Deploy returned an unexpected response shape.")
    return data


def _as_list(data: Any, key: str) -> list:
    if isinstance(data, dict):
        data = data.get(key)
    if not isinstance(data, list):
        raise AuremDeployError("Aurem Deploy returned an unexpected response shape.")
    return [row for row in data if isinstance(row, dict)]


# ── public API ───────────────────────────────────────────────────────
async def health() -> bool:
    """Public /health. Never raises: False means 'not reachable / not ok'."""
    try:
        data = await _request("GET", "/health", auth=False)
    except AuremDeployError:
        return False
    return isinstance(data, dict) and data.get("ok") is True


async def create_project(name: str, repo_url: str, branch: str = "main") -> dict:
    """POST /projects. Sent once, never retried (a repeat could duplicate)."""
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        raise AuremDeployError("Invalid project name.")
    if not isinstance(repo_url, str) or not isinstance(branch, str):
        raise AuremDeployError("Invalid repository or branch.")
    _api_key()
    data = _as_dict(await _request(
        "POST", "/projects", json_body={"name": name, "repo_url": repo_url, "branch": branch}))
    if not isinstance(data.get("id"), str) or not data["id"]:
        raise AuremDeployError("Aurem Deploy did not return a project id.")
    return data


async def trigger_deploy(project_id: str, sha: Optional[str] = None) -> dict:
    """POST /projects/{id}/deploy. Sent once, never retried (could double-deploy)."""
    pid = _check_id(project_id, "project id")
    checked = _check_sha(sha)
    _api_key()
    body = {"sha": checked} if checked else {}
    data = _as_dict(await _request("POST", f"/projects/{pid}/deploy", json_body=body))
    deploy_id = data.get("deploy_id")
    if not isinstance(deploy_id, str) or not deploy_id:
        raise AuremDeployError("Aurem Deploy did not return a deploy id.")
    return {"deploy_id": deploy_id}


async def list_deploys(project_id: str, limit: Any = 20) -> list[dict]:
    pid = _check_id(project_id, "project id")
    _api_key()
    data = await _request(
        "GET", f"/projects/{pid}/deploys", params={"limit": _clamp_limit(limit)}, retry=True)
    return _as_list(data, "deploys")


async def get_project(project_id: str) -> dict:
    pid = _check_id(project_id, "project id")
    _api_key()
    return _as_dict(await _request("GET", f"/projects/{pid}", retry=True))


async def list_projects() -> list[dict]:
    _api_key()
    return _as_list(await _request("GET", "/projects", retry=True), "projects")


async def get_deploy(deploy_id: str, project_id: Optional[str] = None) -> dict:
    """GET /deploy/{id}.

    Known deployer gap: in Postgres mode an API key gets 403 on this route
    (fail-closed). When that happens and `project_id` is known, the status is
    read from the project's deploy list instead and the result is flagged
    `degraded` so callers and reports can see the gap rather than have it hidden.
    """
    did = _check_id(deploy_id, "deploy id")
    pid = _check_id(project_id, "project id") if project_id is not None else None
    _api_key()
    try:
        return _as_dict(await _request("GET", f"/deploy/{did}", retry=True))
    except AuremDeployForbidden:
        if pid is None:
            raise
    logger.warning(
        "aurem-deploy: deployer gap - GET /deploy/%s returned 403 for an API key; "
        "falling back to the project's deploy list", did)
    for row in await list_deploys(pid, limit=_MAX_LIST):
        if did in (row.get("id"), row.get("deploy_id")):
            return {**row, "degraded": True, "degraded_reason": "deployer_get_deploy_403"}
    raise AuremDeployError("That deploy was not found in the deployer's list.", 404)
