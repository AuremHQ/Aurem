"""
services/aurem_deploy_validate.py - the pure validators and cleaners behind Aurem Deploy.

Everything that is checked or cleaned before it reaches the deployer (repo URL, branch, project
name), the browser (live URL, step text, the public view of a deploy record) or Mongo lives here.
No I/O. services/aurem_deploy_service.py re-exports these names, so callers keep importing them
from there.
"""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from typing import Any
from urllib.parse import urlsplit

MAX_STEPS = 30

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
    """Deterministic, so a project created just before a crash can be found again.

    The deployer only accepts DNS-label names (^[a-z0-9][a-z0-9-]{0,63}$) and
    Ora ids are p_<10 hex>, so the underscore becomes a hyphen: ora-p-<hex>.
    Lowercasing / swapping "_" for "-" is lossy when the id already contains
    "-" or uppercase (a-b vs a_b, AB vs ab would collide), and a 60-char id
    would push the label past 63 chars, so those ids get a hash suffix of the
    exact id instead. Clean lowercase ids keep the plain name, so adoption by
    name stays deterministic and unchanged for ids that were already valid.
    """
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError("invalid project id")
    slug = project_id.lower().replace("_", "-")
    name = f"ora-{slug}"
    lossy = (project_id != project_id.lower() or "-" in project_id
             or slug.startswith("-") or slug.endswith("-"))
    if not lossy and len(name) <= 63:
        return name
    digest = hashlib.sha256(project_id.encode()).hexdigest()[:10]
    base = slug.strip("-")[:48].rstrip("-")  # "ora-" + 48 + "-" + 10 <= 63
    return f"ora-{base}-{digest}" if base else f"ora-{digest}"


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
