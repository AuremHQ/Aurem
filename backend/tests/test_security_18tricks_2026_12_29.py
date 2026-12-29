"""2026-12-29 — 18 hacker-tricks audit regression tests (Ora).

Each test pins a HOLE found in the audit so it cannot regress:
  • 2FA replay — TOTP code, mfa_pending token and backup code are
    each single-use, and 2fa-verify is rate-limited per user.
  • ReDoS — the explicit-file-path scan over a user prompt is linear.
  • RLS — Supabase-provisioned tables get row-level security enabled.
  • Unicode usernames — emails are NFKC-normalised, zero-width /
    format characters stripped, non-ASCII lookalikes rejected.
  • Cache poisoning / auth — a route-cache HIT for an admin route
    runs the SAME require_admin gate as a miss (MFA claim included).
  • Spoofed IP + JWT alg — shipped boilerplate templates do not
    trust the leftmost X-Forwarded-For hop and pin HS256.
  • Timing — the QA probe token compares in constant time.
"""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

os.environ.setdefault("JWT_SECRET", "ci-test-secret-32-chars-minimum!!")

import pyotp
import pytest
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent


# ── minimal async fake Mongo ────────────────────────────────────────

class _DupKey(Exception):
    code = 11000


def _matches(doc: dict, filt: dict) -> bool:
    for k, v in (filt or {}).items():
        if k == "$or":
            if not any(_matches(doc, sub) for sub in v):
                return False
            continue
        cur = doc.get(k)
        if isinstance(v, dict):
            for op, arg in v.items():
                if op == "$exists":
                    if (k in doc) != bool(arg):
                        return False
                elif op == "$lt":
                    if cur is None or not cur < arg:
                        return False
                elif op == "$gt":
                    if cur is None or not cur > arg:
                        return False
                else:  # pragma: no cover - fake only
                    raise AssertionError(f"unsupported op {op}")
        elif isinstance(cur, list):
            if v not in cur:
                return False
        elif cur != v:
            return False
    return True


class _Result:
    def __init__(self, modified=0):
        self.modified_count = modified
        self.matched_count = modified


class _Coll:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    async def find_one(self, filt, proj=None):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, filt):
                return dict(d)
        return None

    def _apply(self, doc, update):
        for k, v in (update.get("$set") or {}).items():
            doc[k] = v
        for k in (update.get("$unset") or {}):
            doc.pop(k, None)
        for k, v in (update.get("$pull") or {}).items():
            if isinstance(doc.get(k), list):
                doc[k] = [x for x in doc[k] if x != v]

    async def update_one(self, filt, update, upsert=False):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, filt):
                self._apply(d, update)
                return _Result(1)
        return _Result(0)

    async def find_one_and_update(self, filt, update, **kw):
        await asyncio.sleep(0)
        for d in self.docs:
            if _matches(d, filt):
                before = dict(d)
                self._apply(d, update)
                return before
        return None

    async def insert_one(self, doc):
        await asyncio.sleep(0)
        if any(d.get("_id") == doc.get("_id") for d in self.docs):
            raise _DupKey("duplicate key")
        self.docs.append(dict(doc))
        return _Result(1)


class _DB:
    def __init__(self, user):
        self.dev_users = _Coll([user])
        self.mfa_pending_claims = _Coll()


def _admin_user(secret, backup_hashes=None):
    return {
        "user_id": "u_admin",
        "email": "admin@example.com",
        "name": "Admin",
        "tier": "free",
        "tokens_remaining": 0,
        "is_admin": True,
        "is_unlimited": False,
        "mfa_enabled": True,
        "mfa_secret": secret,
        "mfa_backup_codes": list(backup_hashes or []),
    }


@pytest.fixture()
def mfa_env(monkeypatch):
    from services.mfa import generate_secret, generate_backup_codes, hash_backup_code
    import routers.auth as auth

    secret = generate_secret()
    backup_plain = generate_backup_codes(2)
    user = _admin_user(secret, [hash_backup_code(c) for c in backup_plain])
    db = _DB(user)
    monkeypatch.setattr(auth, "get_db", lambda: db)
    # Deterministic per-key limiter so the wiring is what is tested,
    # independent of RATE_LIMIT_DISABLED in the CI environment.
    counts: dict[str, int] = {}

    async def fake_limit(key, limit):
        counts[key] = counts.get(key, 0) + 1
        return counts[key] <= limit

    monkeypatch.setattr(auth, "check_rate_limit_async", fake_limit)
    return auth, db, secret, backup_plain, counts


def _pending(auth):
    return auth.create_mfa_pending_token("u_admin", "admin@example.com")


# ── 2FA replay ──────────────────────────────────────────────────────

async def test_totp_code_cannot_be_replayed(mfa_env):
    auth, db, secret, _bp, _c = mfa_env
    code = pyotp.TOTP(secret).now()
    body = auth.TwoFAVerifyBody(mfa_token=_pending(auth), code=code)
    out = await auth.login_2fa_verify(body)
    assert out["ok"] is True
    # Same code again (fresh pending token, as after a password
    # re-login) must be rejected inside its validity window.
    body2 = auth.TwoFAVerifyBody(mfa_token=_pending(auth), code=code)
    with pytest.raises(HTTPException) as ei:
        await auth.login_2fa_verify(body2)
    assert ei.value.status_code == 401


async def test_mfa_pending_token_is_single_use(mfa_env):
    auth, db, secret, backup_plain, _c = mfa_env
    token = _pending(auth)
    out = await auth.login_2fa_verify(
        auth.TwoFAVerifyBody(mfa_token=token, backup_code=backup_plain[0]))
    assert out["ok"] is True
    # Same pending token + a different, still-valid factor: rejected.
    code = pyotp.TOTP(secret).now()
    with pytest.raises(HTTPException) as ei:
        await auth.login_2fa_verify(
            auth.TwoFAVerifyBody(mfa_token=token, code=code))
    assert ei.value.status_code == 401


async def test_backup_code_concurrent_double_spend_rejected(mfa_env):
    auth, db, secret, backup_plain, _c = mfa_env
    async def attempt():
        try:
            out = await auth.login_2fa_verify(auth.TwoFAVerifyBody(
                mfa_token=_pending(auth), backup_code=backup_plain[0]))
            return out["ok"]
        except HTTPException:
            return False
    results = await asyncio.gather(attempt(), attempt())
    assert sorted(results) == [False, True]


async def test_2fa_verify_rate_limited_per_user(mfa_env):
    auth, db, secret, _bp, counts = mfa_env
    codes = []
    for _ in range(6):
        try:
            await auth.login_2fa_verify(auth.TwoFAVerifyBody(
                mfa_token=_pending(auth), code="000000"))
            codes.append(200)
        except HTTPException as e:
            codes.append(e.status_code)
    assert codes[:5] == [401] * 5
    assert codes[5] == 429
    assert any(k.startswith("2fa-verify:") for k in counts)


# ── ReDoS ───────────────────────────────────────────────────────────

def test_explicit_paths_scan_is_linear_and_correct():
    from services.local_tools import _explicit_paths_in_prompt
    assert _explicit_paths_in_prompt(
        "fix `frontend/src/index.js`, auth.py and my.file.py please"
    ) == {"frontend/src/index.js", "auth.py", "my.file.py"}
    evil = "a/" * 4000 + "!"
    start = time.monotonic()
    assert _explicit_paths_in_prompt(evil) == set()
    assert time.monotonic() - start < 2.0


def test_frontend_ship_file_scan_has_no_catastrophic_regex():
    src = (REPO / "frontend/src/components/MessageBubble.jsx").read_text()
    assert r"(?:[\w./_-]+\/)*" not in src


# ── RLS ─────────────────────────────────────────────────────────────

def test_supabase_tables_enable_row_level_security():
    from services.supabase_provisioner import translate_schema_to_sql
    sql = translate_schema_to_sql({
        "orders": {"properties": {"total": {"type": "number"}}},
        "notes": {"properties": {"body": {"type": "string"}}},
    })
    assert sql.count("ENABLE ROW LEVEL SECURITY") == 2
    assert 'ALTER TABLE "orders" ENABLE ROW LEVEL SECURITY' in sql


# ── Unicode usernames / emails ──────────────────────────────────────

def test_email_normalization_folds_unicode_lookalikes():
    from services.usage import normalize_email
    assert normalize_email("  Ａdmin@Example.COM ") == "admin@example.com"
    assert normalize_email("admin\u200b@example.com") == "admin@example.com"
    assert normalize_email("\u212aevin@example.com") == "kevin@example.com"


def test_email_validation_rejects_non_ascii_homoglyph():
    import routers.auth as auth
    from services.usage import normalize_email
    # Cyrillic 'а' — visually identical, different account.
    with pytest.raises(HTTPException):
        auth._validate_email_format(normalize_email("\u0430dmin@example.com"))


# ── Cache-hit admin gate ────────────────────────────────────────────

def test_route_cache_admin_hit_uses_full_admin_gate():
    src = (BACKEND / "main.py").read_text()
    mw = src.split("async def _route_cache_mw", 1)[1].split(
        "# ── Iter 386", 1)[0]
    assert "require_admin" in mw
    assert 'user.get("is_admin")' not in mw


# ── Shipped boilerplate: spoofed IP + JWT alg ───────────────────────

def test_boilerplate_templates_do_not_trust_leftmost_xff():
    for rel in (
        "backend/templates/stacks/nextjs-node/boilerplate/lib/auth.js",
        "backend/templates/stacks/vue-express/boilerplate/server/index.js",
        "backend/templates/stacks/react-fastapi/boilerplate/api/auth.py",
    ):
        src = (REPO / rel).read_text()
        assert "TRUST_PROXY" in src, rel


def test_boilerplate_templates_pin_jwt_algorithm():
    for rel in (
        "backend/templates/stacks/nextjs-node/boilerplate/app/api/auth/me/route.js",
        "backend/templates/stacks/nextjs-node/boilerplate/app/api/auth/refresh/route.js",
        "backend/templates/stacks/vue-express/boilerplate/server/index.js",
    ):
        src = (REPO / rel).read_text()
        assert "algorithms" in src and "HS256" in src, rel


# ── Timing ──────────────────────────────────────────────────────────

def test_qa_probe_token_compare_is_constant_time(monkeypatch):
    import routers.qa_probe as qp
    monkeypatch.setenv("AUREM_QA_TOKEN", "s3cret-token")
    assert qp._valid_probe_token("s3cret-token") is True
    assert qp._valid_probe_token("wrong") is False
    assert qp._valid_probe_token(None) is False
    src = (BACKEND / "routers/qa_probe.py").read_text()
    assert "compare_digest" in src
