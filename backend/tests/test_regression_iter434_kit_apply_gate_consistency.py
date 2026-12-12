"""Iter 434 - "Apply Visibility Kit" button never worked.

Root cause (code-verified 2026-12-12):
  * GET .../state computed `apply_enabled` from the kit_apply_enabled FLAG
    alone (seeded OFF), while POST .../apply uses the fuller gate
    (flag / live proof / founder / preview) - so the UI disabled the
    button even where the server would have accepted the click.
  * apply never passed the user's tier to the gate, so the documented
    "founder default ON" rule was dead code in production, and a founder
    with a live URL but no Kit marker yet hit a chicken-and-egg: Apply
    needs a marker, the marker needs Apply.
Fix: one gate for both endpoints, tier resolved from the account, founder's
first apply counts as the proof run, state never does a network fetch.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi import HTTPException

import routers.visibility as V
from services.seo.kit_engine import kit_apply_enabled

LIVE = {"project_id": "p1", "user_id": "u1", "live_url": "https://acme.test"}


def _db(proofs=None):
    db = MagicMock()
    db.kit_live_proofs.insert_one = AsyncMock()
    db.kit_live_proofs.find_one = AsyncMock(return_value=proofs)
    return db


async def _404(url):
    return 404, ""


@pytest.fixture(autouse=True)
def _prod(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")


@pytest.mark.asyncio
async def test_founder_with_live_url_but_no_marker_yet_can_apply():
    with patch("services.feature_flags.is_enabled", new=AsyncMock(return_value=False)):
        r = await kit_apply_enabled(_db(), user_id="u1", tier="founder",
                                    project=LIVE, http_get=_404)
    assert r["enabled"] is True
    assert r["reason"] == "founder_first_apply_is_proof"


@pytest.mark.asyncio
async def test_non_founder_with_live_url_and_no_marker_stays_disabled():
    with patch("services.feature_flags.is_enabled", new=AsyncMock(return_value=False)):
        r = await kit_apply_enabled(_db(), user_id="u1", tier="pro",
                                    project=LIVE, http_get=_404)
    assert r["enabled"] is False


@pytest.mark.asyncio
async def test_check_live_false_never_touches_the_network():
    async def _boom(url):
        raise AssertionError("network fetch on a state read")

    with patch("services.feature_flags.is_enabled", new=AsyncMock(return_value=False)):
        r = await kit_apply_enabled(_db(), user_id="u1", tier="pro",
                                    project=LIVE, http_get=_boom, check_live=False)
    assert r["enabled"] is False


@pytest.mark.asyncio
async def test_check_live_false_honours_a_recorded_proof():
    with patch("services.feature_flags.is_enabled", new=AsyncMock(return_value=False)):
        r = await kit_apply_enabled(_db(proofs={"project_id": "p1"}), user_id="u1",
                                    tier="pro", project=LIVE, check_live=False)
    assert r["enabled"] is True
    assert r["reason"] == "recorded_live_proof"


@pytest.mark.asyncio
async def test_proof_of_another_project_does_not_unlock_this_one():
    db = _db(proofs=None)   # find_one is filtered by project_id -> no row
    with patch("services.feature_flags.is_enabled", new=AsyncMock(return_value=False)):
        r = await kit_apply_enabled(db, user_id="u1", tier="pro",
                                    project=LIVE, check_live=False)
    assert r["enabled"] is False
    assert db.kit_live_proofs.find_one.call_args.args[0] == {"project_id": "p1"}


# -- router: state and apply must agree --------------------------------------

class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def sort(self, *a, **k):
        return self

    async def to_list(self, n):
        return list(self.rows)

    def __aiter__(self):
        async def g():
            for r in self.rows:
                yield r
        return g()


def _router_db(tier="free", is_founder=False, proof=None):
    db = MagicMock()
    db.cto_projects.find_one = AsyncMock(return_value=dict(LIVE))
    db.visibility_items.find = lambda *a, **k: _Cur([
        {"key": "llms_txt", "name": "n", "what_why": "w", "weight": 10,
         "mode": "auto", "sort": 1}])
    db.visibility_state.find = lambda *a, **k: _Cur([])
    db.visibility_bot_policies.find_one = AsyncMock(return_value=None)
    db.dev_users.find_one = AsyncMock(
        return_value={"tier": tier, "is_founder": is_founder})
    db.kit_live_proofs.find_one = AsyncMock(return_value=proof)
    return db


@pytest.fixture
def wired(monkeypatch):
    async def _dev(_a):
        return {"user_id": "u1"}

    async def _perm(user, *a, **k):
        return {"effective_account_id": "u1"}

    monkeypatch.setattr(V, "current_dev", _dev)
    monkeypatch.setattr(V, "check_permission", _perm)
    monkeypatch.setattr("services.feature_flags.is_enabled",
                        AsyncMock(return_value=False))
    return monkeypatch


@pytest.mark.asyncio
async def test_state_enables_apply_for_founder(wired):
    db = _router_db(is_founder=True)
    wired.setattr(V, "get_db", lambda: db)
    out = await V.get_state("p1", authorization="t")
    assert out["apply_enabled"] is True
    assert out["apply_disabled_reason"] is None


@pytest.mark.asyncio
async def test_state_stays_disabled_for_free_user_with_reason(wired):
    db = _router_db(tier="free")
    wired.setattr(V, "get_db", lambda: db)
    out = await V.get_state("p1", authorization="t")
    assert out["apply_enabled"] is False
    assert out["apply_disabled_reason"]


@pytest.mark.asyncio
async def test_gate_resolves_the_account_tier_itself_when_not_given():
    db = _db()
    db.dev_users.find_one = AsyncMock(return_value={"tier": "free", "is_founder": True})
    with patch("services.feature_flags.is_enabled", new=AsyncMock(return_value=False)):
        r = await kit_apply_enabled(db, user_id="u1", project=LIVE, http_get=_404)
    assert r["enabled"] is True
    assert r["reason"] == "founder_first_apply_is_proof"


@pytest.mark.asyncio
async def test_gate_tier_lookup_failure_degrades_to_not_founder():
    db = _db()
    db.dev_users.find_one = AsyncMock(side_effect=RuntimeError("db down"))
    with patch("services.feature_flags.is_enabled", new=AsyncMock(return_value=False)):
        r = await kit_apply_enabled(db, user_id="u1", project=LIVE, http_get=_404)
    assert r["enabled"] is False


@pytest.mark.asyncio
async def test_state_and_apply_agree_for_a_free_user(wired):
    db = _router_db(tier="free")
    wired.setattr(V, "get_db", lambda: db)
    state = await V.get_state("p1", authorization="t")
    assert state["apply_enabled"] is False
    with patch("services.seo.kit_live.verify_kit_live",
               new=AsyncMock(return_value={"live": False})), \
            pytest.raises(HTTPException) as e:
        await V.apply_kit("p1", V.ApplyBody(items=["llms_txt"]), authorization="t")
    assert e.value.status_code == 403
