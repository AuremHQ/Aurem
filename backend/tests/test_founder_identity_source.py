"""Founder identity has one configured source of truth."""
import pytest
from services.usage import founder_emails, is_founder_email, normalize_email


def test_founder_allowlist_reads_only_configured_emails(monkeypatch):
    monkeypatch.setenv("FOUNDER_EMAILS", " Owner@Example.invalid,second@example.invalid ")
    assert founder_emails() == {"owner@example.invalid", "second@example.invalid"}
    assert is_founder_email("OWNER@example.invalid")
    assert not is_founder_email("not-configured@example.invalid")


def test_missing_founder_configuration_fails_closed(monkeypatch):
    monkeypatch.delenv("FOUNDER_EMAILS", raising=False)
    assert founder_emails() == set()
    assert not is_founder_email("teji.ss1986@gmail.com")


def test_normalize_email_remains_the_single_comparison_rule():
    assert normalize_email(" Owner@Example.invalid ") == "owner@example.invalid"


@pytest.mark.asyncio
async def test_canary_does_not_select_account_from_legacy_is_founder_flag(monkeypatch):
    """A stale DB flag cannot nominate an unconfigured account as Owner."""
    from services.ora_chat import canary

    class FakeUsers:
        def __init__(self):
            self.queries = []

        async def find_one(self, query, projection):
            self.queries.append(query)
            if "email" in query:
                return None
            return {"user_id": "stale-founder", "email": "legacy@example.invalid"}

    class FakeDB:
        def __init__(self):
            self.dev_users = FakeUsers()

    db = FakeDB()
    monkeypatch.setattr(canary, "get_db", lambda: db)
    monkeypatch.setattr("services.usage.founder_emails", lambda: {"configured@example.invalid"})

    with pytest.raises(RuntimeError, match="founder_not_configured"):
        await canary._founder_token()

    assert db.dev_users.queries == [
        {"email": {"$in": ["configured@example.invalid"]}},
    ]
