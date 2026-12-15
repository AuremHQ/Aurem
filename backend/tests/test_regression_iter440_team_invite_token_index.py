"""iter440: team_members.invite_token is looked up on every invite
preview and accept (routers/team_management.py: find_one by invite_token,
two call sites) but no index led with it, so each lookup scanned the
whole collection. Audit 2026-12-14; first_scan_results was already fixed
by iter438 and is not repeated here.
"""
import pytest

from scripts.init_prod_collections import _BOOTSTRAP_SPEC, init_prod_collections
from tests.test_regression_iter438_query_index_gaps import _FakeDB


@pytest.mark.asyncio
async def test_team_members_invite_token_indexed():
    db = _FakeDB()
    await init_prod_collections(db)
    assert "invite_token" in db["team_members"].leading_fields()


def test_invite_token_index_is_sparse_and_not_unique():
    """Accepted/legacy rows have no invite_token (it is $unset on accept),
    so the index must be sparse; unique could break prod if old rows
    share a value, so it is deliberately NOT unique here."""
    specs = dict(_BOOTSTRAP_SPEC)["team_members"]
    match = [opts for keys, opts in specs if keys == [("invite_token", 1)]]
    assert match, "no (invite_token, 1) index in the bootstrap spec"
    assert match[0].get("sparse") is True
    assert not match[0].get("unique")


@pytest.mark.asyncio
async def test_bootstrap_is_idempotent_for_team_members():
    db = _FakeDB()
    await init_prod_collections(db)
    await init_prod_collections(db)
    assert "invite_token" in db["team_members"].leading_fields()
