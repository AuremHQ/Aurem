"""
services/aurem_deploy_client.py - thin REST client for Aurem Deploy (aurem-deployer).

Ora's backend talks to the deployer with one org-scoped API key. Ora owns user
isolation (every Ora route checks project ownership before calling in here), so
this module only moves HTTP and keeps three promises:

  * The key comes from AUREM_DEPLOY_API_KEY at call time and is never put in a
    log line, an exception message or a return value. Error text is built from
    fixed strings and the HTTP status, never from the underlying exception
    (it could echo the Authorization header). The one exception is a 403:
    its detail is the only place the real root lives (org mismatch, GitHub
    App access, plan limit), so it reaches the user through an allowlist —
    known reasons map to fixed wording, anything else must pass a strict
    sanitize check (no secret words, URLs, emails or token-like strings),
    and the raw body is never logged.
  * Only idempotent reads are retried (5xx / network, max 2, backoff).
    create_project and trigger_deploy are sent once: a timeout after the server
    acted would otherwise create a duplicate project or a second deploy.
  * bypass_ci_gate / cutover are admin-only on the deployer and are never sent.

Config: AUREM_DEPLOY_API_KEY and AUREM_DEPLOY_API_URL from the environment (default URL
http://127.0.0.1:8900, the deployer's localhost listener on the same VPS). The environment
always wins. When it is empty, an admin-stored key/URL (services/aurem_deploy_config.py,
decrypted and handed over via set_runtime_config) is used, and the admin's on/off switch
turns the client off in either case.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any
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
_DOMAIN_RE = re.compile(r"([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}")

# Tests swap this for an httpx.MockTransport; production leaves it None.
_TRANSPORT: httpx.AsyncBaseTransport | None = None

# Admin-managed settings, pushed in by services/aurem_deploy_config.py. Env beats these.
_RUNTIME: dict[str, Any] = {"key": None, "url": None, "enabled": True}


def set_runtime_config(*, api_key: str | None, api_url: str | None, enabled: bool) -> None:
    _RUNTIME.update({"key": api_key or None, "url": api_url or None, "enabled": bool(enabled)})


def clear_runtime_config() -> None:
    set_runtime_config(api_key=None, api_url=None, enabled=True)


class AuremDeployError(Exception):
    """Deployer call failed. `message` is safe to show to a user."""

    def __init__(self, message: str, status_code: int | None = None):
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
def _key_or_none(ignore_switch: bool = False) -> str | None:
    if not _RUNTIME["enabled"] and not ignore_switch:
        return None  # the admin switch is a kill switch, whichever source holds the key
    return (os.environ.get("AUREM_DEPLOY_API_KEY") or "").strip() or _RUNTIME["key"]


def _api_key(ignore_switch: bool = False) -> str:
    key = _key_or_none(ignore_switch)
    if not key:
        raise AuremDeployNotConfigured("Aurem Deploy is not configured.")
    return key


def is_configured() -> bool:
    return bool(_key_or_none())


def expected_org_id() -> str | None:
    """Org the key MUST belong to (AUREM_DEPLOY_ORG_ID), or None if unset.

    Dec 6-14 a key for the wrong org (org_default) was set and nothing
    noticed. When this is set, linking refuses any other org. Unset keeps
    old behaviour so prod does not break before ops sets it.
    """
    raw = (os.environ.get("AUREM_DEPLOY_ORG_ID") or "").strip()
    return raw if raw and _ID_RE.fullmatch(raw) else None


def base_url() -> str:
    raw = (os.environ.get("AUREM_DEPLOY_API_URL") or "").strip() or _RUNTIME["url"] or DEFAULT_BASE_URL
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


def _check_sha(sha: Any) -> str | None:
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


# ── 403 detail: allowlist first, strict sanitize second, else generic ─
_FORBIDDEN_GENERIC = "Aurem Deploy refused this request (HTTP 403)."
# (category, needles in the lowercased detail, fixed user wording)
_FORBIDDEN_REASONS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("org_mismatch",
     ("another org", "x-org-id", "org mismatch", "does not match the key",
      "does not belong to", "not in your org"),
     "the deploy key belongs to a different organisation than this project"),
    ("admin_only",
     ("admin token required", "api keys cannot use this endpoint",
      "admin-only", "admin only"),
     "this action needs an admin token on Aurem Deploy; the deploy key cannot do it"),
    ("github_access",
     ("github app", "not installed", "installation",
      "no access to the repository", "no access to repository",
      "repository access"),
     ("Aurem Deploy does not have GitHub access to this repository — "
      "check the GitHub App is installed on it")),
    ("plan_limit",
     ("plan limit", "seat limit", "project limit", "quota",
      "limit reached", "upgrade your plan"),
     "a plan limit on Aurem Deploy was reached"),
    ("billing",
     ("billing", "payment", "subscription", "past due"),
     "there is a billing problem on Aurem Deploy"),
    ("suspended",
     ("suspended", "account disabled", "project is paused", "account is paused"),
     "this project or account is paused or suspended on Aurem Deploy"),
)
_FORBIDDEN_GENERIC_DETAILS = {
    "", "forbidden", "nope", "error", "access denied",
    "permission denied", "not allowed", "unauthorized",
}
_SECRET_WORDS_RE = re.compile(
    r"bearer|token|secret|password|passwd|api[ _-]?key|authorization|"
    r"credential|private[ _-]?key|session|cookie|\bjwt\b", re.IGNORECASE)
_SAFE_DETAIL_RE = re.compile(r"[A-Za-z0-9 ,.:;()'/_+&%#-]+")
_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{24,}|\d{12,}")


def _forbidden_message(resp: httpx.Response) -> tuple[str, str]:
    """(user message, reason category) for a deployer 403.

    The category is safe to log; the raw detail never is. A detail that is
    not a known reason and does not pass every sanitize check stays generic,
    so a deployer echoing a secret can never reach the user or the log.
    """
    try:
        body = resp.json()
    except ValueError:
        return _FORBIDDEN_GENERIC, "unparsed"
    detail: Any = None
    if isinstance(body, dict):
        for field in ("detail", "message", "error"):
            value = body.get(field)
            if isinstance(value, dict):
                value = value.get("message") or value.get("error") or value.get("code")
            if isinstance(value, str) and value.strip():
                detail = value
                break
    if not isinstance(detail, str):
        return _FORBIDDEN_GENERIC, "no_detail"
    text = " ".join(detail.split())
    lowered = text.lower()
    if lowered in _FORBIDDEN_GENERIC_DETAILS:
        return _FORBIDDEN_GENERIC, "generic"
    for category, needles, wording in _FORBIDDEN_REASONS:
        if any(needle in lowered for needle in needles):
            return f"{_FORBIDDEN_GENERIC[:-1]}: {wording}.", category
    key = _key_or_none(ignore_switch=True)
    if (
        not 4 <= len(text) <= 200
        or not _SAFE_DETAIL_RE.fullmatch(text)
        or "://" in text or "www." in lowered or "@" in text
        or _SECRET_WORDS_RE.search(text)
        or _LONG_TOKEN_RE.search(text)
        or (key and key in text)
    ):
        return _FORBIDDEN_GENERIC, "unsafe_detail"
    if not text.endswith("."):
        text += "."
    return f"{_FORBIDDEN_GENERIC[:-1]}: {text}", "sanitized_detail"


# ── transport ────────────────────────────────────────────────────────
def _result_or_error(resp: httpx.Response, method: str, path: str, attempt: int) -> tuple[Any, AuremDeployError | None]:
    """(parsed JSON, None) on success; (None, retryable error) on a 5xx; raises for any other failure."""
    code = resp.status_code
    if code >= 500:
        logger.warning("aurem-deploy %s %s: HTTP %d (attempt %d)", method, path, code, attempt + 1)
        return None, AuremDeployError(f"Aurem Deploy had an internal error (HTTP {code}).", code)
    if code == 403:
        message, reason = _forbidden_message(resp)
        # Category only: the raw detail could echo a secret.
        logger.warning("aurem-deploy %s %s: HTTP 403 reason=%s", method, path, reason)
        raise AuremDeployForbidden(message)
    if 300 <= code < 400:
        raise AuremDeployError(f"Aurem Deploy sent an unexpected redirect (HTTP {code}).", code)
    if code >= 400:
        raise AuremDeployError(f"Aurem Deploy rejected the request (HTTP {code}).", code)
    try:
        return resp.json(), None
    except ValueError:
        raise AuremDeployError("Aurem Deploy returned a response that is not JSON.", code) from None


async def _request(
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    retry: bool = False,
    auth: bool = True,
    ignore_switch: bool = False,
) -> Any:
    """One deployer call. Returns parsed JSON (dict or list)."""
    url = base_url() + path
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {_api_key(ignore_switch)}"
    attempts = 1 + (_MAX_RETRIES if retry else 0)
    last: AuremDeployError | None = None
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
        data, last = _result_or_error(resp, method, path, attempt)
        if last is None:
            return data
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


SEAT_PLANS = ("free", "starter", "pro", "team")


async def list_orgs(*, ignore_switch: bool = False) -> list[dict]:
    """GET /orgs. An enterprise key sees exactly its own org: the org check."""
    _api_key(ignore_switch)
    return _as_list(await _request("GET", "/orgs", retry=True, ignore_switch=ignore_switch), "orgs")


async def register_seat(org_id: str, external_user_id: str, plan: str) -> dict:
    """POST /orgs/{id}/seats. Idempotent upsert on the deployer; sent once."""
    oid = _check_id(org_id, "org id")
    uid = _check_id(external_user_id, "user id")
    if plan not in SEAT_PLANS:
        raise AuremDeployError("Invalid seat plan.")
    _api_key()
    return _as_dict(await _request(
        "POST", f"/orgs/{oid}/seats",
        json_body={"external_user_id": uid, "plan": plan}))


async def seat_usage(org_id: str, external_user_id: str) -> dict:
    oid = _check_id(org_id, "org id")
    uid = _check_id(external_user_id, "user id")
    _api_key()
    return _as_dict(await _request(
        "GET", f"/orgs/{oid}/seats/{uid}/usage", retry=True))


async def create_project(name: str, repo_url: str, branch: str = "main",
                         seat: str | None = None) -> dict:
    """POST /projects. Sent once, never retried (a repeat could duplicate)."""
    if not isinstance(name, str) or not 1 <= len(name) <= 64:
        raise AuremDeployError("Invalid project name.")
    if not isinstance(repo_url, str) or not isinstance(branch, str):
        raise AuremDeployError("Invalid repository or branch.")
    body: dict[str, Any] = {"name": name, "repo_url": repo_url, "branch": branch}
    if seat is not None:
        body["seat"] = _check_id(seat, "user id")
    _api_key()
    data = _as_dict(await _request("POST", "/projects", json_body=body))
    if not isinstance(data.get("id"), str) or not data["id"]:
        raise AuremDeployError("Aurem Deploy did not return a project id.")
    return data


async def trigger_deploy(project_id: str, sha: str | None = None) -> dict:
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


async def list_projects(*, ignore_switch: bool = False) -> list[dict]:
    """GET /projects. `ignore_switch` is only for the admin's read-only connection test."""
    _api_key(ignore_switch)
    return _as_list(await _request("GET", "/projects", retry=True, ignore_switch=ignore_switch), "projects")


async def get_deploy(deploy_id: str, project_id: str | None = None) -> dict:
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


# ── custom domains (enterprise API: every enterprise user, own project) ──
def _check_domain(value: Any) -> str:
    if not isinstance(value, str):
        raise AuremDeployError("Invalid domain.", 422)
    domain = value.strip().lower().rstrip(".")
    if len(domain) > 253 or not _DOMAIN_RE.fullmatch(domain):
        raise AuremDeployError("Enter a domain like app.example.com.", 422)
    return domain


async def list_project_domains(project_id: str) -> list[dict]:
    """GET /projects/{id}/domains on the hosting platform."""
    pid = _check_id(project_id, "project id")
    _api_key()
    data = await _request("GET", f"/projects/{pid}/domains", retry=True)
    return _as_list(data, "domains")


async def add_project_domain(project_id: str, domain: str) -> dict:
    """POST /projects/{id}/domains. Sent once, never retried."""
    pid = _check_id(project_id, "project id")
    checked = _check_domain(domain)
    _api_key()
    return _as_dict(await _request(
        "POST", f"/projects/{pid}/domains", json_body={"domain": checked}))


async def verify_project_domain(project_id: str, domain_id: str) -> dict:
    """POST /projects/{id}/domains/{domain_id}/verify (TXT check)."""
    pid = _check_id(project_id, "project id")
    did = _check_id(domain_id, "domain id")
    _api_key()
    return _as_dict(await _request(
        "POST", f"/projects/{pid}/domains/{did}/verify", json_body={}))


# ── project secrets (env vars): write-only from Ora's side ──────────
# Values are NEVER returned to the browser: list returns key names
# only (the service strips values), set/delete are one-shot writes.
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")


def _check_env_key(value: Any) -> str:
    if not isinstance(value, str) or not _ENV_KEY_RE.fullmatch(value.strip()):
        raise AuremDeployError(
            "Secret name must start with a letter or _ and use only letters, digits and _.", 422)
    return value.strip()


async def list_project_env(project_id: str) -> list[dict]:
    """GET /projects/{id}/env — caller MUST strip values before returning."""
    pid = _check_id(project_id, "project id")
    _api_key()
    data = await _request("GET", f"/projects/{pid}/env", retry=True)
    return _as_list(data, "vars")


async def set_project_env(project_id: str, key: str, value: str) -> None:
    """POST /projects/{id}/env (upsert one var). Sent once, never retried."""
    pid = _check_id(project_id, "project id")
    checked = _check_env_key(key)
    if not isinstance(value, str) or len(value) > 8192 or "\n" in value or "\r" in value:
        raise AuremDeployError("Secret value is too long or contains a newline.", 422)
    _api_key()
    await _request("POST", f"/projects/{pid}/env",
                   json_body={"key": checked, "value": value})


async def delete_project_env(project_id: str, key: str) -> None:
    """DELETE /projects/{id}/env/{key}. Sent once, never retried."""
    pid = _check_id(project_id, "project id")
    checked = _check_env_key(key)
    _api_key()
    await _request("DELETE", f"/projects/{pid}/env/{checked}")
