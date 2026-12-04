"""tests/test_harness_link.py

ORA harness link endpoint — TDD tests, written FIRST (red) against
stubs that do not exist yet:

* ``backend/services/harness_link.py`` — record_approval /
  check_approval (does NOT exist yet; importing it must fail).
* ``backend/routers/harness.py`` — POST /api/harness/link-status and
  POST /api/harness/link-approve (do NOT exist yet; TestClient gets
  404 on base).

Contract (see ~/workspace/tmp/ora-endpoint/COORDINATOR.md):
* link-status: server-to-server, auth is the {bin, token} pair
  (same as /verify). Request {bin, token, nonce?} -> 200
  {"approved": bool}. Invalid identity -> 401 (no oracle).
* link-approve: signed-in browser user (JWT via current_dev).
  Request {nonce} -> 200 {"ok": true}. Invalid nonce -> 400.
  Not signed in -> 401. Re-approving the same nonce is idempotent.
* Storage: Mongo collection ``harness_link_approvals``:
  {nonce_hash, user_id, approved_at, expires_at}, where nonce_hash
  is the SHA-256 of the nonce (the raw nonce is NEVER stored) and
  expires_at = approved_at + 600s (10 min, matching the harness
  nonce TTL).

Fake-DB caveat (SCOUT.md): every _FakeColl._match returns False for
dict filter values, so a Mongo query like {"expires_at": {"$gt": now}}
can NEVER match in the fakes. These tests therefore pin the contract
that the service fetches by EQUALITY (nonce_hash / user_id) and
compares expiry in Python: a live approval must return True (an
equality fetch finds it) and an expired one False (Python expiry
comparison rejects it). A $gt-query implementation would fail the
live-approval tests in the fakes.

Pattern: copied from test_regression_iter2026_74_harness_telemetry.py
(fake in-memory _FakeDB/_FakeColl + TestClient on a standalone
FastAPI app, patch require_db, patch current_dev for link-approve,
patch the rate limiter with AsyncMock). The _FakeColl here is the
telemetry one (update_one with upsert=True + $setOnInsert +
create_index); the Phase B download fake lacks upsert support.
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.asyncio

_LINK_TTL_SECONDS = 600
# A realistic harness nonce: URL-safe base64 chars only.
_NONCE = "dGVzdC1ub25jZS1BYkMxMjMtdHh5eg"
_NONCE_HASH = hashlib.sha256(_NONCE.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- fake DB
# Copy of the telemetry test's _FakeColl (supports update_one with
# upsert=True + $setOnInsert + create_index).


class _UpdateResult:
    def __init__(self, matched_count=0, modified_count=0, upserted_id=None):
        self.matched_count = matched_count
        self.modified_count = modified_count
        self.upserted_id = upserted_id


class _FakeColl:
    def __init__(self, docs=None):
        self.docs = docs or []
        self.created_indexes = []

    def _match(self, d, filt):
        for k, v in (filt or {}).items():
            if isinstance(v, dict):
                return False
            if d.get(k) != v:
                return False
        return True

    async def find_one(self, filt=None, projection=None):
        for d in self.docs:
            if self._match(d, filt):
                return dict(d)
        return None

    async def insert_one(self, doc):
        self.docs.append(dict(doc))

    async def update_one(self, filt, update, upsert=False):
        for d in self.docs:
            if self._match(d, filt):
                d.update(update.get("$set", {}))
                return _UpdateResult(matched_count=1, modified_count=1)
        if upsert:
            new_doc = dict(filt)
            new_doc.update(update.get("$setOnInsert", {}))
            new_doc.update(update.get("$set", {}))
            self.docs.append(new_doc)
            return _UpdateResult(matched_count=0, upserted_id=len(self.docs))
        return _UpdateResult(matched_count=0)

    async def update_many(self, filt, update):
        n = 0
        for d in self.docs:
            if self._match(d, filt):
                d.update(update.get("$set", {}))
                n += 1
        return _UpdateResult(matched_count=n, modified_count=n)

    async def create_index(self, keys, **kwargs):
        self.created_indexes.append((keys, kwargs))
        if isinstance(keys, str):
            return f"{keys}_1"
        return "_".join(f"{k}_{v}" for k, v in keys)

    async def count_documents(self, filt=None):
        return sum(1 for d in self.docs if self._match(d, filt))


class _FakeDB:
    def __init__(self):
        self.dev_users = _FakeColl()
        self.harness_tokens = _FakeColl()
        self.harness_link_approvals = _FakeColl()

    def __getitem__(self, name):
        return getattr(self, name)


async def _issue_token(db, user_id):
    from services import harness_auth
    await db.dev_users.insert_one({"user_id": user_id, "tier": "free"})
    return await harness_auth.issue_harness_token(db, user_id=user_id)


def _seed_approval(db, user_id, nonce, age_seconds=0):
    """Insert an approval record directly into the fake DB, bypassing
    the service — so tests can set up live AND expired approvals.
    age_seconds=0 -> live; age_seconds=1200 -> expired 600s ago."""
    approved_at = time.time() - age_seconds
    db.harness_link_approvals.docs.append({
        "nonce_hash": hashlib.sha256(nonce.encode("utf-8")).hexdigest(),
        "user_id": user_id,
        "approved_at": approved_at,
        "expires_at": approved_at + _LINK_TTL_SECONDS,
    })


def _as_epoch(value):
    """Normalize an expires_at/approved_at that may be stored as an
    epoch float/int or as a datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return float(value)


def _harness_app(db):
    from routers import harness as h_mod
    app = FastAPI()
    app.include_router(h_mod.router, prefix="/api")
    return app, h_mod


def _fake_current_dev(user_id="u1"):
    async def _fake(authorization=None):  # noqa: ARG001 - mirrors real signature
        return {"user_id": user_id, "tier": "free"}
    return _fake


# ------------------------------------------------------- link-status tests
# 1-11 in the task list.


class TestLinkStatusEndpoint:
    async def test_1_valid_identity_approved_nonce_returns_true(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        _seed_approval(db, "u1", _NONCE)
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token,
                                     "nonce": _NONCE})
        assert resp.status_code == 200
        assert resp.json() == {"approved": True}

    async def test_2_valid_identity_no_approval_returns_false(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token,
                                     "nonce": _NONCE})
        assert resp.status_code == 200
        assert resp.json() == {"approved": False}

    async def test_3_valid_identity_expired_approval_returns_false(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        _seed_approval(db, "u1", _NONCE, age_seconds=1200)
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token,
                                     "nonce": _NONCE})
        assert resp.status_code == 200
        assert resp.json() == {"approved": False}

    async def test_4_unknown_token_returns_401(self):
        db = _FakeDB()
        await _issue_token(db, "u1")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": "hlt_no_such_token",
                                     "nonce": _NONCE})
        assert resp.status_code == 401
        assert resp.json().get("approved") is not True

    async def test_5_wrong_bin_returns_401(self):
        db = _FakeDB()
        token_u1 = await _issue_token(db, "u1")
        await _issue_token(db, "u2")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            # Token belongs to u1, bin claims u2 — IDOR, must fail.
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u2", "token": token_u1,
                                     "nonce": _NONCE})
        assert resp.status_code == 401
        assert resp.json().get("approved") is not True

    async def test_6_revoked_token_returns_401(self):
        from services import harness_auth as ha
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        await ha.revoke_harness_token(db, user_id="u1")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token,
                                     "nonce": _NONCE})
        assert resp.status_code == 401
        assert resp.json().get("approved") is not True

    async def test_7_no_nonce_any_unexpired_approval_returns_true(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        # Approval for a DIFFERENT nonce — no-nonce check is "any
        # unexpired approval for this user", not nonce-bound.
        _seed_approval(db, "u1", "some-other-nonce-AAAA")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token})
        assert resp.status_code == 200
        assert resp.json() == {"approved": True}

    async def test_8_no_nonce_no_approvals_returns_false(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token})
        assert resp.status_code == 200
        assert resp.json() == {"approved": False}

    async def test_9_no_nonce_only_expired_approvals_returns_false(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        _seed_approval(db, "u1", "some-other-nonce-AAAA", age_seconds=1200)
        _seed_approval(db, "u1", "another-old-nonce-BBBB", age_seconds=3600)
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token})
        assert resp.status_code == 200
        assert resp.json() == {"approved": False}

    async def test_10_rate_limit_exceeded_returns_429(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=False)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-status",
                               json={"bin": "u1", "token": token,
                                     "nonce": _NONCE})
        assert resp.status_code == 429
        assert resp.json().get("approved") is not True

    async def test_11_missing_bin_or_token_is_not_approved(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        app, h_mod = _harness_app(db)
        bad_bodies = [
            {"bin": "u1"},                       # token missing
            {"token": token},                    # bin missing
            {},                                  # both missing
            {"bin": "", "token": token},         # empty bin
            {"bin": "u1", "token": ""},          # empty token
            {"bin": "   ", "token": token},      # blank bin
            {"bin": "u1", "token": "   "},       # blank token
        ]
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            for body in bad_bodies:
                resp = client.post("/api/harness/link-status", json=body)
                # 422 (pydantic validation) or 401 (fail-closed auth)
                # are both acceptable — 200/approved must never happen.
                assert resp.status_code in (401, 422), body
                assert resp.json().get("approved") is not True, body


# ------------------------------------------------------ link-approve tests
# 12-16 in the task list. current_dev is patched like the download
# test's _fake_current_dev — EXCEPT test 14, which deliberately uses
# the REAL current_dev with no Authorization header (must 401).
# NOTE for W3: routers/harness.py must import current_dev at module
# level (``from cto_services.auth import current_dev``) so that
# patch.object(h_mod, "current_dev", ...) hits it; on base the
# attribute does not exist yet, so the patch uses create=True.


class TestLinkApproveEndpoint:
    async def test_12_signed_in_valid_nonce_returns_ok_and_stores_hash(self):
        db = _FakeDB()
        await _issue_token(db, "u1")
        app, h_mod = _harness_app(db)
        before = time.time()
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)), \
             patch.object(h_mod, "current_dev", _fake_current_dev("u1"),
                          create=True):
            client = TestClient(app)
            resp = client.post("/api/harness/link-approve",
                               json={"nonce": _NONCE},
                               headers={"Authorization": "Bearer <redacted>"})
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        # Exactly one record, keyed by hash — never the raw nonce.
        matches = [d for d in db.harness_link_approvals.docs
                   if d.get("nonce_hash") == _NONCE_HASH]
        assert len(matches) == 1
        record = matches[0]
        assert record["user_id"] == "u1"
        assert "nonce" not in record
        assert _NONCE not in json.dumps(record, default=str)
        assert abs(_as_epoch(record["expires_at"]) - (before + _LINK_TTL_SECONDS)) < 15
        assert abs(_as_epoch(record["approved_at"]) - before) < 15

    async def test_13a_empty_nonce_returns_400(self):
        db = _FakeDB()
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)), \
             patch.object(h_mod, "current_dev", _fake_current_dev("u1"),
                          create=True):
            client = TestClient(app)
            resp = client.post("/api/harness/link-approve",
                               json={"nonce": ""},
                               headers={"Authorization": "Bearer <redacted>"})
        assert resp.status_code == 400
        assert db.harness_link_approvals.docs == []

    async def test_13b_nonce_with_bad_characters_returns_400(self):
        db = _FakeDB()
        app, h_mod = _harness_app(db)
        bad_nonces = ["a b/c?d", "nonce with spaces", "a=b&c", "x\ny",
                      "ünïcode-nonce", "a/b", "a+b", "a.b", "a:b"]
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)), \
             patch.object(h_mod, "current_dev", _fake_current_dev("u1"),
                          create=True):
            client = TestClient(app)
            for bad in bad_nonces:
                resp = client.post("/api/harness/link-approve",
                                   json={"nonce": bad},
                                   headers={"Authorization": "Bearer <redacted>"})
                assert resp.status_code == 400, bad
        assert db.harness_link_approvals.docs == []

    async def test_13c_nonce_too_long_returns_400(self):
        db = _FakeDB()
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)), \
             patch.object(h_mod, "current_dev", _fake_current_dev("u1"),
                          create=True):
            client = TestClient(app)
            resp = client.post("/api/harness/link-approve",
                               json={"nonce": "A" * 257},
                               headers={"Authorization": "Bearer <redacted>"})
            assert resp.status_code == 400
            assert db.harness_link_approvals.docs == []
            # Exactly 256 chars is the documented ceiling — allowed.
            resp = client.post("/api/harness/link-approve",
                               json={"nonce": "A" * 256},
                               headers={"Authorization": "Bearer <redacted>"})
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}
            assert len(db.harness_link_approvals.docs) == 1

    async def test_14_not_signed_in_returns_401(self):
        # Deliberately NO current_dev patch and NO Authorization
        # header: the REAL current_dev must reject this with 401.
        db = _FakeDB()
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)):
            client = TestClient(app)
            resp = client.post("/api/harness/link-approve",
                               json={"nonce": _NONCE})
        assert resp.status_code == 401
        assert db.harness_link_approvals.docs == []

    async def test_15_reapprove_same_nonce_is_idempotent_single_record(self):
        db = _FakeDB()
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)), \
             patch.object(h_mod, "current_dev", _fake_current_dev("u1"),
                          create=True):
            client = TestClient(app)
            headers = {"Authorization": "Bearer <redacted>"}
            resp1 = client.post("/api/harness/link-approve",
                                json={"nonce": _NONCE}, headers=headers)
            resp2 = client.post("/api/harness/link-approve",
                                json={"nonce": _NONCE}, headers=headers)
        assert resp1.status_code == 200
        assert resp1.json() == {"ok": True}
        assert resp2.status_code == 200
        assert resp2.json() == {"ok": True}
        matches = [d for d in db.harness_link_approvals.docs
                   if d.get("nonce_hash") == _NONCE_HASH]
        assert len(matches) == 1, db.harness_link_approvals.docs

    async def test_16_end_to_end_approve_then_link_status_returns_true(self):
        db = _FakeDB()
        token = await _issue_token(db, "u1")
        app, h_mod = _harness_app(db)
        with patch.object(h_mod, "require_db", lambda: db), \
             patch.object(h_mod, "check_rate_limit_async",
                          AsyncMock(return_value=True)), \
             patch.object(h_mod, "current_dev", _fake_current_dev("u1"),
                          create=True):
            client = TestClient(app)
            approve = client.post(
                "/api/harness/link-approve", json={"nonce": _NONCE},
                headers={"Authorization": "Bearer <redacted>"})
            assert approve.status_code == 200
            assert approve.json() == {"ok": True}
            status = client.post(
                "/api/harness/link-status",
                json={"bin": "u1", "token": token, "nonce": _NONCE})
        assert status.status_code == 200
        assert status.json() == {"approved": True}


# ------------------------------------------------------- service unit tests
# 17-18 in the task list. Direct calls to services.harness_link —
# no HTTP. Imported inside each test so the red state is a per-test
# ImportError (module does not exist yet), not a collection error.


class TestHarnessLinkService:
    async def test_17_record_approval_stores_hash_not_raw_nonce(self):
        from services import harness_link as hl
        db = _FakeDB()
        before = time.time()
        record = await hl.record_approval(db, "u1", _NONCE)
        assert isinstance(record, dict)
        assert record["nonce_hash"] == _NONCE_HASH
        assert record["user_id"] == "u1"
        assert "nonce" not in record
        assert _NONCE not in json.dumps(record, default=str)
        assert abs(_as_epoch(record["expires_at"]) - (before + _LINK_TTL_SECONDS)) < 15
        assert abs(_as_epoch(record["approved_at"]) - before) < 15
        # And the record actually landed in the collection.
        stored = [d for d in db.harness_link_approvals.docs
                  if d.get("nonce_hash") == _NONCE_HASH]
        assert len(stored) == 1
        assert stored[0]["user_id"] == "u1"

    async def test_18a_check_approval_true_for_live_approval(self):
        from services import harness_link as hl
        db = _FakeDB()
        await hl.record_approval(db, "u1", _NONCE)
        assert await hl.check_approval(db, "u1", _NONCE) is True
        # No-nonce form: any unexpired approval for the user.
        assert await hl.check_approval(db, "u1") is True

    async def test_18b_check_approval_false_after_expiry(self):
        from services import harness_link as hl
        db = _FakeDB()
        # Inject an expired record directly (service must compare
        # expiry in Python — see the fake-DB caveat in the docstring).
        _seed_approval(db, "u1", _NONCE, age_seconds=1200)
        assert await hl.check_approval(db, "u1", _NONCE) is False
        assert await hl.check_approval(db, "u1") is False

    async def test_18c_check_approval_false_for_unknown_nonce(self):
        from services import harness_link as hl
        db = _FakeDB()
        await hl.record_approval(db, "u1", _NONCE)
        assert await hl.check_approval(db, "u1", "never-approved-nonce") is False
        assert await hl.check_approval(db, "u1", None) is True  # no-nonce: user HAS one

    async def test_18d_check_approval_false_for_different_user(self):
        from services import harness_link as hl
        db = _FakeDB()
        await hl.record_approval(db, "u1", _NONCE)
        assert await hl.check_approval(db, "u2", _NONCE) is False
        assert await hl.check_approval(db, "u2") is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
