"""Behavioral tests for the configured-founder ORA PIN resolver."""
import pytest

from routers.ora_chat import _resolve_ora_founder, _resolve_ora_pin_target


class FakeUsers:
    def __init__(self, row=None):
        self.row = row
        self.queries = []

    async def find_one(self, query, projection):
        self.queries.append((query, projection))
        return self.row


class FakeDB:
    def __init__(self, row=None):
        self.dev_users = FakeUsers(row)


@pytest.mark.asyncio
async def test_default_pin_resolution_uses_only_configured_founder_email(monkeypatch):
    from services import usage

    monkeypatch.setattr(usage, "founder_emails", lambda: {"owner@example.invalid"})
    db = FakeDB({"user_id": "owner", "email": "owner@example.invalid"})

    result = await _resolve_ora_founder(db)

    assert result == db.dev_users.row
    assert len(db.dev_users.queries) == 1
    assert db.dev_users.queries[0][0] == {"email": {"$in": ["owner@example.invalid"]}}


@pytest.mark.asyncio
async def test_pin_resolution_fails_closed_when_allowlist_is_empty(monkeypatch):
    from services import usage

    monkeypatch.setattr(usage, "founder_emails", lambda: set())
    db = FakeDB({"user_id": "stale", "email": "legacy@example.invalid"})

    assert await _resolve_ora_founder(db) is None
    assert db.dev_users.queries == []


@pytest.mark.asyncio
async def test_identifier_cannot_select_non_allowlisted_legacy_admin(monkeypatch):
    from services import usage

    monkeypatch.setattr(usage, "founder_emails", lambda: {"owner@example.invalid"})
    db = FakeDB({"user_id": "stale", "email": "legacy@example.invalid"})

    result = await _resolve_ora_pin_target(db, "legacy@example.invalid")

    assert result is None
    assert db.dev_users.queries == []


@pytest.mark.asyncio
async def test_identifier_is_normalized_and_must_be_allowlisted(monkeypatch):
    from services import usage

    monkeypatch.setattr(usage, "founder_emails", lambda: {"owner@example.invalid"})
    db = FakeDB({"user_id": "owner", "email": "owner@example.invalid"})

    result = await _resolve_ora_pin_target(db, " OWNER@EXAMPLE.INVALID ")

    assert result == db.dev_users.row
    assert db.dev_users.queries[0][0] == {"email": {"$in": ["owner@example.invalid"]}}
