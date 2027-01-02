"""Feature-flag cache must be shared across workers when Redis is configured."""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from services import feature_flags


class _Redis:
    def __init__(self, value=None):
        self.value = value
        self.deleted = []
        self.writes = []

    async def get(self, key):
        return self.value

    async def set(self, key, value, ex):
        self.writes.append((key, value, ex))

    async def delete(self, key):
        self.deleted.append(key)


@pytest.mark.asyncio
async def test_shared_redis_value_wins_over_stale_process_cache(monkeypatch):
    feature_flags._reset_for_tests()
    redis = _Redis(json.dumps({"rollout": {"flag": "rollout", "enabled": True}}))
    async def _client():
        return redis
    monkeypatch.setattr(feature_flags, "_ensure_redis", _client)
    feature_flags._cache = {"rollout": {"flag": "rollout", "enabled": False}}
    feature_flags._cache_ts = time.monotonic()

    flags = await feature_flags._load_flags()

    assert flags["rollout"]["enabled"] is True


@pytest.mark.asyncio
async def test_invalidate_cache_deletes_shared_redis_key(monkeypatch):
    feature_flags._reset_for_tests()
    redis = _Redis()
    async def _client():
        return redis
    monkeypatch.setattr(feature_flags, "_ensure_redis", _client)

    feature_flags._cache = {"rollout": {"enabled": True}}
    feature_flags._cache_ts = time.monotonic()
    feature_flags.invalidate_cache()
    await asyncio.sleep(0)

    assert feature_flags._cache == {}
    assert redis.deleted == [feature_flags._REDIS_KEY]


@pytest.mark.asyncio
async def test_redis_reconnect_is_suppressed_during_failure_cooldown(monkeypatch):
    feature_flags._reset_for_tests()
    monkeypatch.setenv("REDIS_URL", "redis://example.invalid:6379")
    feature_flags._REDIS_RETRY_AFTER = time.monotonic() + 30

    assert await feature_flags._ensure_redis() is None
    # No client is created or pinged while the cooldown is active.
    assert feature_flags._REDIS_CLIENT is None


@pytest.mark.asyncio
async def test_redis_command_failure_opens_circuit_breaker():
    feature_flags._reset_for_tests()
    redis = _Redis()
    feature_flags._REDIS_CLIENT = redis
    feature_flags._REDIS_OK = True

    await feature_flags._disable_redis(redis, RuntimeError("rate limited"))

    assert feature_flags._REDIS_CLIENT is None
    assert feature_flags._REDIS_OK is False
    assert feature_flags._REDIS_RETRY_AFTER > time.monotonic()


@pytest.mark.asyncio
async def test_shared_redis_miss_bypasses_stale_local_cache(monkeypatch):
    feature_flags._reset_for_tests()
    redis = _Redis(value=None)
    async def _client():
        return redis
    mongo_flags = {"rollout": {"flag": "rollout", "enabled": True}}
    read_mongo = AsyncMock(return_value=mongo_flags)
    monkeypatch.setattr(feature_flags, "_ensure_redis", _client)
    monkeypatch.setattr(feature_flags, "_read_mongo_flags", read_mongo)
    feature_flags._cache = {"rollout": {"flag": "rollout", "enabled": False}}
    feature_flags._cache_ts = time.monotonic()

    flags = await feature_flags._load_flags()

    read_mongo.assert_awaited_once()
    assert flags["rollout"]["enabled"] is True
    assert redis.writes


@pytest.mark.asyncio
async def test_shared_redis_miss_does_not_fall_back_to_stale_cache_on_db_error(monkeypatch):
    feature_flags._reset_for_tests()
    redis = _Redis(value=None)
    async def _client():
        return redis
    async def _db_error():
        raise RuntimeError("Mongo unavailable")
    monkeypatch.setattr(feature_flags, "_ensure_redis", _client)
    monkeypatch.setattr(feature_flags, "_read_mongo_flags", _db_error)
    feature_flags._cache = {"rollout": {"flag": "rollout", "enabled": True}}
    feature_flags._cache_ts = time.monotonic()

    with pytest.raises(RuntimeError, match="Mongo unavailable"):
        await feature_flags._load_flags()
