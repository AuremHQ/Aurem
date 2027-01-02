"""Legacy admin flags must never become live privileged identity."""

import pytest


class _Users:
    def __init__(self, row):
        self.row = row

    async def find_one(self, *args, **kwargs):
        return dict(self.row)


class _DB:
    def __init__(self, row):
        self.dev_users = _Users(row)


@pytest.mark.asyncio
async def test_current_dev_strips_legacy_admin_flags_for_non_founder(monkeypatch):
    from cto_services import auth
    from cto_services import db as db_module

    row = {
        "user_id": "legacy-admin",
        "email": "legacy-admin@example.com",
        "is_admin": True,
        "is_founder": True,
        "is_unlimited": False,
        "tier": "founder",
    }
    monkeypatch.setattr(auth.jwt, "decode", lambda *a, **k: dict(row))
    monkeypatch.setattr(db_module, "get_db", lambda: _DB(row))
    monkeypatch.setattr(auth, "_touch_presence", lambda *_: None)

    result = await auth.current_dev("Bearer test-token")

    assert result["is_admin"] is False
    assert result["is_founder"] is False
    assert result["tier"] == "free"


@pytest.mark.asyncio
async def test_current_dev_recognizes_only_configured_founder_email(monkeypatch):
    from cto_services import auth
    from cto_services import db as db_module

    monkeypatch.setenv("FOUNDER_EMAILS", "owner@example.com")
    row = {
        "user_id": "owner",
        "email": "owner@example.com",
        "is_admin": False,
        "is_founder": False,
        "is_unlimited": True,
        "tier": "founder",
    }
    monkeypatch.setattr(auth.jwt, "decode", lambda *a, **k: dict(row))
    monkeypatch.setattr(db_module, "get_db", lambda: _DB(row))
    monkeypatch.setattr(auth, "_touch_presence", lambda *_: None)

    result = await auth.current_dev("Bearer test-token")

    assert result["is_admin"] is True
    assert result["is_founder"] is True
