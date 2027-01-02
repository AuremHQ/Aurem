"""
services/feature_flags.py — MongoDB-backed feature flags with shared cache.

Mongo remains the source of truth. When REDIS_URL is configured, Redis is
the shared 60-second cache across workers/pods. Local memory is only a
best-effort fallback when Redis is unavailable; cache invalidation clears
the shared key so every pod observes admin changes on its next request.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)

_CACHE_TTL = 60
_REDIS_KEY = "aurem:feature_flags:v1"
_cache: dict = {}
_cache_ts: float = 0.0
_REDIS_CLIENT = None
_REDIS_OK = False
_REDIS_RETRY_AFTER = 0.0
_REDIS_RETRY_COOLDOWN = 30.0


async def _ensure_redis():
    """Return a live Redis client, or None when Redis is unavailable."""
    global _REDIS_CLIENT, _REDIS_OK, _REDIS_RETRY_AFTER
    url = (os.getenv("REDIS_URL") or "").strip()
    if not url:
        return None
    if _REDIS_CLIENT is not None and _REDIS_OK:
        return _REDIS_CLIENT
    if time.monotonic() < _REDIS_RETRY_AFTER:
        return None
    client = None
    try:
        from redis import asyncio as aioredis
        client = aioredis.from_url(
            url, encoding="utf-8", decode_responses=True,
            socket_connect_timeout=2.0, socket_timeout=2.0,
            retry_on_timeout=False, health_check_interval=30,
        )
        await client.ping()
        _REDIS_CLIENT = client
        _REDIS_OK = True
        _REDIS_RETRY_AFTER = 0.0
        return client
    except Exception as exc:
        _REDIS_CLIENT = None
        _REDIS_OK = False
        _REDIS_RETRY_AFTER = time.monotonic() + _REDIS_RETRY_COOLDOWN
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
        logger.debug("feature_flags Redis unavailable: %s", type(exc).__name__)
        return None


async def _disable_redis(client, exc: Exception) -> None:
    """Open a short circuit after a Redis command failure.

    A shared-cache outage must not cause every feature-flag check to
    retry a network command on the request path. Mongo + bounded local
    cache remain the fallback while Redis cools down.
    """
    global _REDIS_CLIENT, _REDIS_OK, _REDIS_RETRY_AFTER
    if _REDIS_CLIENT is client:
        _REDIS_CLIENT = None
        _REDIS_OK = False
        _REDIS_RETRY_AFTER = time.monotonic() + _REDIS_RETRY_COOLDOWN
    try:
        await client.aclose()
    except Exception:
        pass
    logger.warning("feature_flags Redis command failed; cooling down: %s",
                   type(exc).__name__)


async def _read_mongo_flags() -> dict:
    from cto_services.db import get_db
    db = get_db()
    if db is None:
        raise RuntimeError("feature flags database unavailable")
    # Motor databases expose arbitrary collection attributes dynamically.
    # Some lightweight test doubles do not; for those, an absent collection
    # is equivalent to an unseeded flag store (all flags default OFF), not a
    # database read failure. Real cursor/network errors still propagate.
    try:
        collection = db.feature_flags
    except AttributeError:
        logger.debug("feature_flags collection not present on database stub")
        return {}
    flags: dict = {}
    async for doc in collection.find({}, {"_id": 0}):
        flags[doc["flag"]] = doc
    return flags


async def _load_flags() -> dict:
    global _cache, _cache_ts

    # Redis is checked before the local cache so a delete from another pod
    # cannot be masked by this worker's still-warm process-local value.
    client = await _ensure_redis()
    redis_available = client is not None
    if client is not None:
        try:
            raw = await client.get(_REDIS_KEY)
            if raw:
                flags = json.loads(raw)
                if isinstance(flags, dict):
                    _cache = flags
                    _cache_ts = time.monotonic()
                    return flags
            # A successful Redis miss means another worker invalidated the
            # shared key. Do not serve this worker's warm local value.
        except Exception as exc:
            await _disable_redis(client, exc)
            client = None
            redis_available = False

    now = time.monotonic()
    if not redis_available and _cache and (now - _cache_ts) < _CACHE_TTL:
        return _cache

    try:
        flags = await _read_mongo_flags()
    except Exception:
        # A cache miss plus DB outage is not equivalent to "all flags off".
        # Keep last-known-good data only within its normal bounded TTL.
        if not redis_available and _cache and (now - _cache_ts) < _CACHE_TTL:
            return _cache
        raise

    _cache = flags
    _cache_ts = now
    if client is not None:
        try:
            await client.set(_REDIS_KEY, json.dumps(flags, default=str), ex=_CACHE_TTL)
        except Exception as exc:
            await _disable_redis(client, exc)
    return flags


async def is_enabled(
    flag: str,
    user_id: Optional[str] = None,
    tier: Optional[str] = None,
) -> bool:
    """Return True if the flag is enabled for this user/tier."""
    flags = await _load_flags()
    doc = flags.get(flag)
    if doc is None or not doc.get("enabled", False):
        return False
    if user_id and user_id in (doc.get("user_allowlist") or []):
        return True
    tier_list = doc.get("tier_allowlist") or []
    if tier_list and (tier or "free") not in tier_list:
        return False
    pct = doc.get("rollout_pct")
    if pct is None:
        return True
    pct = max(0, min(100, int(pct)))
    if pct >= 100:
        return True
    if pct <= 0 or not user_id:
        return pct >= 100
    bucket = int(hashlib.sha1(f"{user_id}:{flag}".encode()).hexdigest(), 16) % 100
    return bucket < pct


async def get_all_flags() -> list[dict]:
    """Return all flags for the admin UI."""
    return list((await _load_flags()).values())


async def _invalidate_shared_cache() -> None:
    client = await _ensure_redis()
    if client is None:
        return
    try:
        await client.delete(_REDIS_KEY)
    except Exception as exc:
        await _disable_redis(client, exc)


def invalidate_cache() -> None:
    """Invalidate this worker immediately and Redis asynchronously.

    Existing call sites intentionally remain synchronous. With Redis
    configured, every other worker checks the shared key before using its
    local fallback, so the delete propagates across pods on the next read.
    """
    global _cache, _cache_ts
    _cache = {}
    _cache_ts = 0.0
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_invalidate_shared_cache())


def _reset_for_tests() -> None:
    global _cache, _cache_ts, _REDIS_CLIENT, _REDIS_OK, _REDIS_RETRY_AFTER
    _cache = {}
    _cache_ts = 0.0
    _REDIS_CLIENT = None
    _REDIS_OK = False
    _REDIS_RETRY_AFTER = 0.0
