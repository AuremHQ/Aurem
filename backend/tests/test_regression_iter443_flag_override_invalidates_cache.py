"""iter443: setting / removing a per-user feature-flag override wrote to
Mongo but never cleared services.feature_flags' 60s in-process cache, so
the admin's change was invisible for up to a minute (every other flag
writer already calls invalidate_cache)."""
import pytest
from fastapi import HTTPException

from routers import admin_bin
from services import feature_flags


class _Coll:
    def __init__(self):
        self.writes = []

    async def update_one(self, flt, upd, upsert=False):
        self.writes.append((flt, upd))


class _DB:
    def __init__(self):
        self.feature_flags = _Coll()


@pytest.fixture
def env(monkeypatch):
    db = _DB()
    import cto_services.db as cdb
    import services.admin_audit_log as audit

    async def _admin(_a):
        return {"user_id": "admin1", "email": "a@x.io"}

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(admin_bin, "_require_admin", _admin)
    monkeypatch.setattr(cdb, "get_db", lambda: db)
    monkeypatch.setattr(audit, "record_event", _noop)
    monkeypatch.setattr(feature_flags, "_cache", {"stale_flag": {"enabled": True}})
    monkeypatch.setattr(feature_flags, "_cache_ts", 10**9)
    return db


@pytest.mark.asyncio
async def test_set_override_clears_flag_cache(env):
    body = admin_bin.UserOverrideBody(bin_id="b1", value=True)
    out = await admin_bin.flag_user_override_set("my_flag", body, authorization="Bearer x")
    assert out["ok"] is True
    assert env.feature_flags.writes, "override was not written"
    assert feature_flags._cache == {} and feature_flags._cache_ts == 0.0


@pytest.mark.asyncio
async def test_remove_override_clears_flag_cache(env):
    out = await admin_bin.flag_user_override_remove("my_flag", "b1", authorization="Bearer x")
    assert out["removed"] is True
    assert feature_flags._cache == {} and feature_flags._cache_ts == 0.0


@pytest.mark.asyncio
async def test_db_unavailable_does_not_touch_cache(monkeypatch):
    import cto_services.db as cdb

    async def _admin(_a):
        return {"user_id": "admin1"}

    monkeypatch.setattr(admin_bin, "_require_admin", _admin)
    monkeypatch.setattr(cdb, "get_db", lambda: None)
    monkeypatch.setattr(feature_flags, "_cache", {"k": {}})
    monkeypatch.setattr(feature_flags, "_cache_ts", 10**9)
    with pytest.raises((AttributeError, TypeError, HTTPException)):
        await admin_bin.flag_user_override_set(
            "f", admin_bin.UserOverrideBody(bin_id="b", value=True), authorization="x")
    assert feature_flags._cache == {"k": {}}


@pytest.mark.asyncio
async def test_toggle_in_ops_config_still_clears_cache(monkeypatch):
    """Guard: the already-correct writer stays correct."""
    from routers import admin_ops_config as ops

    class _FF:
        async def find_one(self, f):
            return {"flag": "x", "enabled": False}

        async def update_one(self, *a, **k):
            return None

    class _D:
        feature_flags = _FF()

    async def _admin(_a):
        return {"user_id": "a"}

    async def _noop(*a, **k):
        return None

    import services.admin_audit_log as audit
    monkeypatch.setattr(ops, "_require_admin", _admin)
    monkeypatch.setattr(ops, "require_db", lambda: _D())
    monkeypatch.setattr(audit, "record_event", _noop)
    monkeypatch.setattr(feature_flags, "_cache", {"k": {}})
    monkeypatch.setattr(feature_flags, "_cache_ts", 10**9)
    await ops.toggle_feature_flag("x", authorization="Bearer t")
    assert feature_flags._cache_ts == 0.0
