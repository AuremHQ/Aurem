"""
services/aurem_deploy_config.py - admin-managed Aurem Deploy settings.

An admin can store the deployer API URL + key and switch Deploy on or off for users from
the admin panel, instead of editing the server environment. Rules:

  * The environment is the stronger source: AUREM_DEPLOY_API_KEY / AUREM_DEPLOY_API_URL win
    over anything stored here, so ops can always pin the deployment.
  * The admin's `enabled` switch is a kill switch for both sources.
  * The key is encrypted at rest (Fernet; the key is derived with HKDF from
    AUREM_DEPLOY_CONFIG_KEY, or from JWT_SECRET when that is not set). Rotating that secret
    makes the stored key unreadable: it is then reported as such and never used, and the admin
    simply enters it again.
  * Nothing returned from here contains the key or its ciphertext - only the last four
    characters of an admin-stored key.
  * The URL is validated for the server-side requests it will receive: http(s) only, no
    credentials, and no link-local / metadata / multicast targets or numeric-host encodings.

The settings live in one document (`aurem_deploy_settings`, _id "global") and are cached for a
few seconds per process; saving invalidates the cache.
"""
from __future__ import annotations

import base64
import ipaddress
import logging
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from services import aurem_deploy_client as client

logger = logging.getLogger(__name__)

DOC_ID = "global"
CACHE_TTL_S = 15.0
MAX_URL_LEN = 200
_HKDF_INFO = b"aurem-deploy-config-v1"
_BLOCKED_HOSTS = frozenset({"metadata", "metadata.google.internal"})
_NUMERIC_HOST = re.compile(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*")
_KEY_RE = re.compile(r"[\x21\x23-\x7e]{8,512}")  # printable ASCII, no space, no double quote

_cache: dict[str, Any] = {"t": None, "snap": None}


class NoEncryptionSecret(RuntimeError):
    """Neither AUREM_DEPLOY_CONFIG_KEY nor JWT_SECRET is set: refuse to store a secret."""


# ── validation ───────────────────────────────────────────────────────
def _clean_url_text(url: Any) -> str:
    """The URL as plain text: a string, no control chars / backslash / inner spaces, sane length."""
    if not isinstance(url, str) or any(ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in url):
        raise ValueError("invalid url")
    url = url.strip(" ")
    if not url or len(url) > MAX_URL_LEN or " " in url:
        raise ValueError("invalid url")
    return url


def _http_host(url: str) -> str:
    """The lower-cased host of an http(s) URL with no credentials, query or fragment."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise ValueError("invalid url") from None
    host = (parts.hostname or "").lower()
    if (parts.scheme not in ("http", "https") or not host or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("invalid url")
    return host


def _check_host_allowed(host: str) -> None:
    """Refuse hosts a server-side request must never reach (metadata, link-local, multicast...)."""
    if host in _BLOCKED_HOSTS:
        raise ValueError("this address is not allowed")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if _NUMERIC_HOST.fullmatch(host):  # decimal / hex / octal / short forms of an IP
            raise ValueError("this address is not allowed") from None
        return
    mapped = getattr(ip, "ipv4_mapped", None)
    for addr in (ip, mapped) if mapped else (ip,):
        if addr.is_link_local or addr.is_unspecified or addr.is_multicast:
            raise ValueError("this address is not allowed")


def validate_api_url(url: Any) -> str:
    text = _clean_url_text(url)
    _check_host_allowed(_http_host(text))
    return text.rstrip("/")


def validate_api_key(key: Any) -> str:
    if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
        raise ValueError("invalid api key")
    return key


# ── encryption at rest ───────────────────────────────────────────────
def _fernet() -> Fernet:
    secret = (os.environ.get("AUREM_DEPLOY_CONFIG_KEY") or os.environ.get("JWT_SECRET") or "").strip()
    if not secret:
        raise NoEncryptionSecret("no secret available to derive an encryption key")
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(raw))


def encrypt_key(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt_key(token: Any) -> str | None:
    if not isinstance(token, str) or not token:
        return None
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, NoEncryptionSecret, ValueError):
        return None


def key_last4(plain: str) -> str:
    return plain[-4:]


# ── state ────────────────────────────────────────────────────────────
def invalidate() -> None:
    _cache["t"] = None
    _cache["snap"] = None


def _str_or_none(value: Any, limit: int = 120) -> str | None:
    return value[:limit] if isinstance(value, str) and value else None


def _stored_url(doc: dict) -> str | None:
    if not isinstance(doc.get("api_url"), str):
        return None
    try:
        return validate_api_url(doc["api_url"])
    except ValueError:
        return None


def _url_info(env_url: str, stored_url: str | None) -> tuple[str, str]:
    """(effective url, where it came from)."""
    if env_url:
        return env_url, "env"
    if stored_url:
        return stored_url, "admin"
    return client.DEFAULT_BASE_URL, "default"


def _availability_reason(*, source: str, enabled: bool, key_unreadable: bool) -> str:
    """Coarse reason for the UI: available|disabled|key_unreadable|not_configured.

    Never reveals which source holds the key. A stored key that no longer
    decrypts (and no env key to fall back on) is reported before the on/off
    switch, because re-entering the key is the action that fixes it; an env
    key wins over an unreadable stored one, so that case is just disabled.
    """
    if source != "none" and enabled:
        return "available"
    if source == "none" and key_unreadable:
        return "key_unreadable"
    if not enabled:
        return "disabled"
    return "not_configured"


def _snapshot(doc: dict, *, env_key: str, env_url: str, stored_key: str | None,
              stored_url: str | None, enabled: bool) -> dict:
    source = "env" if env_key else ("admin" if stored_key else "none")
    api_url, url_source = _url_info(env_url, stored_url)
    enc = doc.get("api_key_enc")
    key_unreadable = bool(isinstance(enc, str) and enc and stored_key is None)
    return {
        "configured": source != "none",
        "enabled": enabled,
        "available": source != "none" and enabled,
        "reason": _availability_reason(source=source, enabled=enabled,
                                       key_unreadable=key_unreadable),
        "source": source,
        "api_url": api_url,
        "url_source": url_source,
        "key_last4": key_last4(stored_key) if stored_key else None,
        "key_unreadable": key_unreadable,
        "updated_at": doc["updated_at"] if isinstance(doc.get("updated_at"), (int, float)) else None,
        "updated_by": _str_or_none(doc.get("updated_by")),
    }


async def _read(db) -> dict:
    doc = await db.aurem_deploy_settings.find_one({"_id": DOC_ID}) or {}
    stored_key = decrypt_key(doc.get("api_key_enc"))
    stored_url = _stored_url(doc)
    enabled = doc["enabled"] if isinstance(doc.get("enabled"), bool) else True
    client.set_runtime_config(api_key=stored_key, api_url=stored_url, enabled=enabled)
    return _snapshot(
        doc, env_key=(os.environ.get("AUREM_DEPLOY_API_KEY") or "").strip(),
        env_url=(os.environ.get("AUREM_DEPLOY_API_URL") or "").strip(),
        stored_key=stored_key, stored_url=stored_url, enabled=enabled)


async def load(db, *, force: bool = False) -> dict:
    """The effective settings. Also pushes the stored key/URL/switch into the client."""
    now = time.monotonic()
    if not force and _cache["snap"] is not None and _cache["t"] is not None and now - _cache["t"] < CACHE_TTL_S:
        return dict(_cache["snap"])
    snap = await _read(db)
    _cache["t"], _cache["snap"] = now, snap
    return dict(snap)


async def is_available(db) -> bool:
    return bool((await load(db))["available"])


async def availability(db) -> dict:
    """{available, reason} for the UI; reason is one coarse word, nothing else."""
    snap = await load(db)
    return {"available": bool(snap["available"]), "reason": snap["reason"]}


def _build_updates(api_url: Any, api_key: Any, enabled: Any) -> dict[str, Any]:
    """Validated fields to store (raises ValueError on bad input; nothing is written here)."""
    if api_url is None and api_key is None and enabled is None:
        raise ValueError("nothing to save")
    updates: dict[str, Any] = {}
    if api_url is not None:
        updates["api_url"] = validate_api_url(api_url)
    if api_key is not None:
        validate_api_key(api_key)
        updates["api_key_enc"] = encrypt_key(api_key)
        updates["key_last4"] = key_last4(api_key)
    if enabled is not None:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        updates["enabled"] = enabled
    return updates


async def save(db, *, admin_id: str, api_url: Any = None, api_key: Any = None, enabled: Any = None) -> dict:
    """Store what was provided; leave the rest as it is. Raises ValueError on bad input."""
    updates = _build_updates(api_url, api_key, enabled)
    updates["updated_at"] = time.time()
    updates["updated_by"] = str(admin_id)[:120]
    await db.aurem_deploy_settings.update_one({"_id": DOC_ID}, {"$set": updates}, upsert=True)
    changed = sorted(k for k in updates if k in ("api_url", "enabled")) + (["api_key"] if "api_key_enc" in updates else [])
    logger.info("aurem-deploy settings changed by admin=%s fields=%s", updates["updated_by"], changed)
    invalidate()
    return await load(db, force=True)


async def clear_key(db, *, admin_id: str) -> dict:
    """Remove the stored key and switch Deploy off."""
    await db.aurem_deploy_settings.update_one(
        {"_id": DOC_ID},
        {"$unset": {"api_key_enc": "", "key_last4": ""},
         "$set": {"enabled": False, "updated_at": time.time(), "updated_by": str(admin_id)[:120]}},
        upsert=True)
    logger.info("aurem-deploy stored key removed by admin=%s", str(admin_id)[:120])
    invalidate()
    return await load(db, force=True)
