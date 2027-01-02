"""Founder identity has one configured source of truth."""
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
