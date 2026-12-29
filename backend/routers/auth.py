"""
routers/auth.py — AUREM Dev
Developer signup, login, token endpoints.
"""
# arch: allow-http — Google + GitHub OAuth token endpoints (iter 212m-225)
from __future__ import annotations
import asyncio
import re
import secrets
import time
import uuid
import os
import logging
from datetime import datetime, timezone
from typing import Optional

import bcrypt
from fastapi import APIRouter, HTTPException, Header, Request
from pydantic import BaseModel

from cto_services.auth import (
    create_token, current_dev, create_mfa_pending_token,
    consume_mfa_pending_token, require_admin,
    create_context_bridge_token, CONTEXT_BRIDGE_SCOPE,
    CONTEXT_BRIDGE_TOKEN_TTL_S,
)
from cto_services.db import get_db
from services.usage import is_founder_email, normalize_email
from services.mfa import (
    verify_code_counter, matched_backup_hash,
    claim_totp_counter, claim_backup_hash,
)
from services.rate_limiter import check_rate_limit_async, client_ip_from_request

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["Auth"])


# Iter 212m-48 — brute-force protection on /auth/login.
# All knobs are env-tunable so the lockout can be tightened/loosened
# in prod without a code change.
_LOGIN_RATE_PER_MIN  = int(os.getenv("LOGIN_RATE_PER_MIN", "10"))
_LOGIN_FAIL_LIMIT    = int(os.getenv("LOGIN_FAIL_LIMIT", "5"))
_LOGIN_LOCKOUT_MIN   = int(os.getenv("LOGIN_LOCKOUT_MIN", "15"))
# 2026-09-29 · quality-gate.yml "invariants" job evidence — Layer 1
# (services.rate_limiter, in-memory) already honours RATE_LIMIT_DISABLED=1,
# but this Mongo-persisted lockout (Layer 2) never checked it. CI boots
# the backend as a SEPARATE process from pytest (conftest's per-test
# in-memory bucket reset can't reach it), so many test files logging in
# with wrong creds from the one shared runner IP (127.0.0.1) accumulate
# real login_attempts rows and, after 5, 429-lock EVERY later test's
# login for 15 minutes regardless of RATE_LIMIT_DISABLED — cascading
# into ~70 unrelated FAILED/ERROR results. See test_regression_iter1_login_lockout_respects_rate_limit_disabled.
_RATE_LIMIT_DISABLED = os.getenv("RATE_LIMIT_DISABLED", "0") == "1"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def _enforce_login_guard(db, client_ip: str) -> None:
    """Iter 212m-48 — combined per-IP rate-limit + sliding-window
    failed-attempts lockout for /auth/login. Called BEFORE the
    email/password check so an attacker can't differentiate
    "valid-but-locked" from "invalid creds" via timing.

    Two layers:
      (1) In-memory sliding window: LOGIN_RATE_PER_MIN (default 10) hits
          per IP per minute → 429. Keeps cost cheap and survives a
          process restart only as long as the bucket lives.
      (2) Mongo-persisted lockout: LOGIN_FAIL_LIMIT (default 5) failed
          attempts inside LOGIN_LOCKOUT_MIN (default 15) minutes → 429
          for the remainder of the window. Survives restarts.
    """
    # Layer 1 — burst rate limit
    if not await check_rate_limit_async(f"login-ip:{client_ip}", _LOGIN_RATE_PER_MIN):
        raise HTTPException(
            429,
            f"Too many login attempts from this IP. "
            f"Slow down — limit is {_LOGIN_RATE_PER_MIN} per minute.",
        )
    # Layer 2 — persisted lockout window
    if _RATE_LIMIT_DISABLED or db is None:
        return
    row = await db.login_attempts.find_one({"_id": f"ip:{client_ip}"})
    if not row:
        return
    fails: list = list(row.get("failed_at") or [])
    cutoff = _now_utc()
    # Mongo can hand back naive datetimes for legacy rows written before
    # we standardised on tz-aware UTC. Normalise both sides of the
    # subtraction so the lockout window comparison never raises.
    def _as_aware(ts):
        if isinstance(ts, datetime):
            return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        return None
    # Drop entries older than the lockout window so the counter
    # auto-resets after `_LOGIN_LOCKOUT_MIN` of quiet behaviour.
    fresh = []
    for ts in fails:
        aware = _as_aware(ts)
        if aware is None:
            continue
        if (cutoff - aware).total_seconds() <= _LOGIN_LOCKOUT_MIN * 60:
            fresh.append(aware)
    if len(fresh) >= _LOGIN_FAIL_LIMIT:
        oldest = min(fresh)
        retry_in = int(
            (_LOGIN_LOCKOUT_MIN * 60) - (cutoff - oldest).total_seconds(),
        )
        retry_in = max(retry_in, 30)
        raise HTTPException(
            429,
            f"Too many failed logins from this IP. "
            f"Try again in ~{retry_in // 60 + 1} minute(s).",
        )


async def _record_login_failure(db, client_ip: str, email: str) -> None:
    """Append a failed-attempt timestamp to both the IP-keyed lockout
    row and (best-effort) the user row. We do NOT store the password
    attempt — only timestamps + email — so this log is safe to expose
    via admin tooling later."""
    if db is None:
        return
    now = _now_utc()
    try:
        await db.login_attempts.update_one(
            {"_id": f"ip:{client_ip}"},
            {
                "$push": {"failed_at": {"$each": [now], "$slice": -50}},
                "$set":  {"last_email": email, "last_failed_at": now},
            },
            upsert=True,
        )
    except Exception as _e:
        logger.warning("login_attempts IP update failed: %r", _e)
    try:
        await db.dev_users.update_one(
            {"email": email},
            {"$inc": {"failed_logins": 1}, "$set": {"last_failed_at": now}},
        )
    except Exception as _e:
        logger.warning("dev_users failed_logins update failed: %r", _e)
    # 2026-09-28 MASTER TASK Part B — unified admin audit feed
    # (GET /admin/audit/actions). "system" as actor since a failed
    # login by definition has no authenticated identity yet.
    from services.admin_audit_log import record_event
    await record_event(db, actor="system", action="login",
                        target=email, result="failed")


async def _clear_login_failures(db, client_ip: str, email: str) -> None:
    """Reset the lockout counters on a successful login so the user
    isn't penalised for stale failures from the same IP."""
    if db is None:
        return
    try:
        await db.login_attempts.delete_one({"_id": f"ip:{client_ip}"})
    except Exception:
        pass
    try:
        await db.dev_users.update_one(
            {"email": email},
            {"$set": {"failed_logins": 0}},
        )
    except Exception:
        pass
    # 2026-09-28 MASTER TASK Part B — unified admin audit feed. Only
    # reachable after bcrypt.checkpw succeeded (see /auth/login), so
    # this is a genuine successful password verification — even for
    # accounts that still have an MFA step ahead of them.
    from services.admin_audit_log import record_event
    await record_event(db, actor=email, action="login",
                        target=email, result="success")


def _email_ci(email: str) -> dict:
    """Case-insensitive exact-match Mongo filter for an email."""
    return {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}}


# Deliberately simple RFC-5321-shaped check (local@domain.tld), not a
# full RFC-5322 grammar — good enough to catch "not-an-email"/missing
# "@"/missing TLD without rejecting real-world edge-case addresses.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _validate_email_format(email: str) -> None:
    """2026-09-26 bug fix — signup used to accept ANY string as an
    email (Pydantic's `email: str` has no format constraint), so
    "not-an-email" silently became a real account. Onboarding spec
    Step 1 requires bad email format to be rejected with a clear
    error, not accepted."""
    if not email.isascii() or not _EMAIL_RE.match(email):
        raise HTTPException(400, "Please enter a valid email address.")


def _validate_phone_optional(phone: Optional[str]) -> Optional[str]:
    """Validate + normalize an OPTIONAL signup phone number.

    Returns None when nothing was provided (phone is never required —
    founder decision, 2026-08-25). When a value IS provided, it must be
    a real, dialable number (via the `phonenumbers` library — Google's
    libphonenumber port, not a hand-rolled regex) and is normalized to
    E.164 (e.g. "+14155552671") for consistent storage/display.
    """
    phone = (phone or "").strip()
    if not phone:
        return None
    import phonenumbers
    try:
        parsed = phonenumbers.parse(phone, None)
    except phonenumbers.NumberParseException:
        raise HTTPException(
            400,
            "That phone number doesn't look valid — please include the "
            "country code, or leave it blank.",
        )
    if not phonenumbers.is_valid_number(parsed):
        raise HTTPException(
            400,
            "That phone number doesn't look valid — please double-check "
            "it, or leave it blank.",
        )
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


@router.get("/robot-guide")
async def robot_guide_public() -> dict:
    """Public — custom ORA robot welcome messages for /signup + /login.

    Admin edits these via PUT /admin/robot-guide (Iter 212m-187). Empty
    string means "use the built-in default" on the frontend.
    """
    db = get_db()
    doc = {}
    if db is not None:
        doc = await db.ui_settings.find_one(
            {"_id": "robot_guide"}, {"_id": 0}) or {}
    return {
        "signup_message": doc.get("signup_message") or "",
        "login_message":  doc.get("login_message") or "",
    }


# 2026-11-16 — closed set of recognized signup-attribution sources.
# An unrecognized value is dropped (stored as None), never stored as
# free text — same provenance-tagging discipline as
# services/harness_releases.py's own _VALID_SOURCES.
_VALID_SIGNUP_SOURCES = frozenset({"harness_homepage"})


class SignupBody(BaseModel):
    email: str
    password: str
    name: Optional[str] = None
    # 2026-08-25 — OPTIONAL phone number. Founder decision: never
    # required/blocking on signup; used only if the user chooses to
    # provide it, so support can follow up beyond email if they get
    # stuck. See memory/code_quality_ledger.md for the privacy-policy
    # flag tied to this field.
    phone: Optional[str] = None
    # Iter 365 · signup abuse guards — Phase 2.
    # `honeypot` is a hidden field in the signup form; humans leave it
    # blank, bots fill it. `form_age_ms` is how many ms elapsed
    # between page-render and form-submit — scripts submit in <2s.
    honeypot:    Optional[str] = None
    form_age_ms: Optional[int] = None
    # 2026-11-16 — attribution tag for signups originating from a
    # specific marketing surface (currently only the /harness page's
    # own form, via Signup.jsx's isHarness flag). Closed set
    # (_VALID_SIGNUP_SOURCES below) — an unrecognized value is
    # silently dropped rather than stored as free text, same
    # provenance-tagging pattern as harness release `source`.
    source: Optional[str] = None


class LoginBody(BaseModel):
    email: str
    password: str


class ForgotPasswordBody(BaseModel):
    email: str


class ResetPasswordBody(BaseModel):
    token: str
    new_password: str


class ChangePasswordBody(BaseModel):
    current_password: str
    new_password: str


class TwoFAVerifyBody(BaseModel):
    """Iter 212m-20 — payload for /auth/login/2fa-verify. Exactly one
    of `code` / `backup_code` must be supplied."""
    mfa_token: str
    code: Optional[str] = None
    backup_code: Optional[str] = None


@router.post("/signup")
async def signup(body: SignupBody, request: Request) -> dict:
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    email = normalize_email(body.email)
    _validate_email_format(email)
    # Iter 365 · signup abuse guards (honeypot / timing / disposable /
    # per-IP rate-limit). Founder emails bypass every guard. Raises
    # HTTPException on any signal — we do NOT insert into dev_users
    # if the request is refused.
    from services.signup_guards import enforce_signup_guards, emit_funnel_event, sanitize_display_name
    client_ip = client_ip_from_request(request)
    await enforce_signup_guards(
        db,
        email=email,
        ip=client_ip,
        honeypot=body.honeypot,
        form_age_ms=body.form_age_ms,
    )
    # Iter 212m-70 — projection: signup only needs the existence check
    # plus the email field for the duplicate-message logic.  No need
    # to pull password_hash / failed_logins / tokens_remaining etc.
    existing = await db.dev_users.find_one(
        _email_ci(email), {"_id": 0, "email": 1},
    )
    if existing:
        raise HTTPException(409, "Email already registered")
    phone = _validate_phone_optional(body.phone)
    hashed = bcrypt.hashpw(body.password.encode(), bcrypt.gensalt()).decode()
    user_id = uuid.uuid4().hex
    # Founder allow-list: anyone on the list signs up directly into the
    # `founder` tier with admin rights so first-time onboarding doesn't
    # require a manual DB update.
    is_founder = is_founder_email(email)
    tier = "founder" if is_founder else "free"
    # Q1 (2026-02) — derived from the single USD source of truth
    # (config/quota_limits.py), NOT a second independent hardcoded
    # number. This is the legacy display-only `tokens_remaining`
    # wallet (services/usage.py's PLAN_LIMITS/get_usage is the real
    # gate) — kept in sync so a fresh signup's response doesn't show
    # a stale "1000" while /usage/me already reports 250000.
    from config.quota_limits import FREE_LIFETIME_TOKEN_DISPLAY
    starting_tokens = 10**9 if is_founder else FREE_LIFETIME_TOKEN_DISPLAY
    # Iter 212m-222 — `created_at` MUST be a float (epoch seconds).
    # The admin /users window filters do numeric $gte comparisons
    # (`now - 86400`) so a `datetime` here means BSON type-order
    # comparison kicks in and users either match every window or none.
    # A retro-compat isoformat string is also stashed on the response
    # so existing frontend code that expects an ISO string still works.
    _now_ts = time.time()
    created_at = _now_ts
    created_iso = datetime.now(timezone.utc).isoformat()
    await db.dev_users.insert_one({
        "user_id": user_id,
        "email": email,
        "name": sanitize_display_name(body.name) or email.split("@")[0],
        "password": hashed,
        # Optional — None when not provided. Never blocks signup.
        "phone": phone,
        "tier": tier,
        "tokens_remaining": starting_tokens,
        "is_admin": is_founder,
        "is_unlimited": is_founder,
        # Iter 212m-30 — `created_at` powers the 3-day chat-bg tint and
        # the founder-offer `days_since_signup` check.
        # Iter 212m-222 — stored as float epoch (was datetime) so the
        # admin /users window filter matches this row.
        "created_at": created_at,
        # Iter 365 — signup abuse audit trail. IP used by the per-IP
        # rate-limiter on subsequent /signup calls.
        "signup_ip":  client_ip,
        # Track 3 (item #31) — email verification gate. Founders are
        # auto-verified so their signup UX isn't blocked; everyone else
        # starts unverified.
        "email_verified":       bool(is_founder),
        # Iter 390 — Developer-only rollout. Every new signup defaults
        # to "developer" so /choose-track is no longer needed. Legacy
        # backfill in main.py::_backfill_dev_users_track remains as a
        # safety net for any null rows that predate this default.
        "track":              "developer",
        "track_updated_at":   _now_ts,
        # 2026-11-16 — harness-homepage attribution (see
        # _VALID_SIGNUP_SOURCES above). None for every other signup
        # path, unchanged from before this field existed.
        "signup_source": body.source if body.source in _VALID_SIGNUP_SOURCES else None,
    })
    # Track 3 — fire verification email as a background task so the
    # signup response returns immediately. Skipped for founders (they
    # are auto-verified above). Errors are best-effort and NEVER crash
    # the signup response.
    if not is_founder:
        try:
            from services.verification_email import send_verification_email
            from services.bg_safe import safe_bg
            import asyncio
            _safe_send = safe_bg(send_verification_email)
            asyncio.create_task(_safe_send(
                db,
                {"user_id": user_id, "email": email,
                 "name": sanitize_display_name(body.name) or email.split("@")[0]},
            ))
        except Exception as e:                          # noqa: BLE001
            logger.warning("verification email dispatch failed: %r", e)
    # Iter 365 · Phase 3 — funnel event so /admin/funnel can compute
    # signup→first_chat and signup→first_ship conversion rates.
    await emit_funnel_event(
        db, user_id=user_id, event_type="signup_completed",
        metadata={"tier": tier, "is_founder": is_founder,
                  "signup_ip": client_ip},
    )
    token = create_token(user_id, email, is_admin=is_founder)
    return {
        "ok": True,
        "token": token,
        "user_id": user_id,
        "email": email,
        "name": sanitize_display_name(body.name) or email.split("@")[0],
        "tier": tier,
        "tokens_remaining": starting_tokens,
        "is_admin": is_founder,
        "is_unlimited": is_founder,
        "created_at": created_iso,
        "email_verified": bool(is_founder),
    }


@router.post("/login")
async def login(body: LoginBody, request: Request) -> dict:
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    # Iter 212m-48 — brute-force protection. Enforce BEFORE the email
    # lookup so an attacker can't probe for valid emails by timing.
    client_ip = client_ip_from_request(request)
    await _enforce_login_guard(db, client_ip)
    email = normalize_email(body.email)
    user = await db.dev_users.find_one(_email_ci(email), {"_id": 0})
    if not user:
        await _record_login_failure(db, client_ip, email)
        raise HTTPException(401, "Invalid credentials")
    # OAuth-only accounts have no password — block password sign-in for
    # them with a clear message so they go through the GitHub button.
    if not user.get("password"):
        raise HTTPException(
            401,
            "This account uses GitHub sign-in. Use 'Continue with GitHub'.",
        )
    if not bcrypt.checkpw(body.password.encode(), user["password"].encode()):
        await _record_login_failure(db, client_ip, email)
        raise HTTPException(401, "Invalid credentials")
    # Iter 212m-48 — password check passed. Clear the lockout state for
    # this IP / user so a stale string of failures doesn't carry over.
    await _clear_login_failures(db, client_ip, email)
    # Auto-promote whoever matches ADMIN_EMAIL or ADMIN_EMAILS env var
    # (cheap, idempotent). ADMIN_EMAIL kept for backward compat — single
    # address. Iter 181 — ADMIN_EMAILS added as a comma-separated list so
    # we can grant multiple QA / staff accounts admin without rotating
    # the legacy var and breaking existing setups.
    admin_email  = os.environ.get("ADMIN_EMAIL", "").lower().strip()
    admin_emails = {
        e.strip().lower()
        for e in os.environ.get("ADMIN_EMAILS", "").split(",")
        if e.strip()
    }
    user_email_lc = user["email"].lower()
    # Founder allow-list takes precedence over admin email — founder implies
    # admin + unlimited tokens. Idempotent: writes only when the DB row is
    # missing the founder bits.
    is_founder = is_founder_email(user["email"])
    is_admin = bool(user.get("is_admin")) or is_founder or (
        admin_email and user_email_lc == admin_email
    ) or (user_email_lc in admin_emails)
    promote: dict = {}
    if is_admin and not user.get("is_admin"):
        promote["is_admin"] = True
    if is_founder:
        if user.get("tier") != "founder":
            promote["tier"] = "founder"
        if not user.get("is_unlimited"):
            promote["is_unlimited"] = True
    if promote:
        await db.dev_users.update_one(
            {"user_id": user["user_id"]}, {"$set": promote},
        )
        user.update(promote)

    # Iter 212m-20 — Admin 2FA gate.
    # Any admin account with `mfa_enabled=True` cannot complete login
    # in a single round-trip. Instead we issue a short-lived
    # `mfa_pending` token; the client must call /auth/login/2fa-verify
    # with the 6-digit TOTP code (or a backup code) to swap it for a
    # real session JWT. Non-admin accounts are unaffected.
    if is_admin and user.get("mfa_enabled") and user.get("mfa_secret"):
        mfa_token = create_mfa_pending_token(user["user_id"], user["email"])
        return {
            "ok":           True,
            "mfa_required": True,
            "mfa_token":    mfa_token,
            "email":        user["email"],
        }

    return _issue_session(user, is_admin, is_founder)


def _issue_session(user: dict, is_admin: bool, is_founder: bool, mfa_verified: bool = False) -> dict:
    """Iter 212m-20 — shared response builder used by both the
    single-step /auth/login (non-2FA path) and the two-step
    /auth/login/2fa-verify endpoints.

    Admin Team S2 (AT1b) / D6 — `mfa_verified` is True ONLY on the call
    from `login_2fa_verify` after it actually checks a TOTP/backup code
    (see below); every other caller keeps the default `False`, so a
    plain password login (no 2FA enabled) never carries the `mfa` claim.
    """
    token = create_token(user["user_id"], user["email"], is_admin, mfa_verified=mfa_verified)
    return {
        "ok": True,
        "token": token,
        "user_id": user["user_id"],
        "email": user["email"],
        "name": user.get("name", user["email"].split("@")[0]),
        "tier": user.get("tier", "free"),
        "tokens_remaining": user.get("tokens_remaining", 0),
        "is_admin": is_admin,
        "is_unlimited": bool(user.get("is_unlimited") or is_founder),
    }


@router.post("/login/2fa-verify")
async def login_2fa_verify(body: TwoFAVerifyBody) -> dict:
    """Iter 212m-20 — second leg of the admin 2FA login flow. Trades a
    `mfa_pending` token + 6-digit TOTP code (or a backup code) for the
    real session JWT.

    2026-12-29 replay hardening (18-tricks audit): every factor is
    SINGLE-USE. The TOTP time-step counter is atomically claimed
    (a code cannot be replayed inside its ~90 s validity window),
    a backup code hash is burned with one atomic $pull (no
    concurrent double-spend), the mfa_pending token's jti is
    claimed on success (one pending token mints at most one
    session), and attempts are rate-limited per user — previously
    only the 300/min global IP ceiling applied, so a stolen
    password + pending token allowed ~300 TOTP guesses/minute.
    """
    if not body.code and not body.backup_code:
        raise HTTPException(400, "Provide either `code` or `backup_code`")
    payload = consume_mfa_pending_token(body.mfa_token)
    if not await check_rate_limit_async(
            f"2fa-verify:{payload['user_id']}", 5):
        raise HTTPException(429, "Too many 2FA attempts. Try again in a minute.")
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    user = await db.dev_users.find_one(
        {"user_id": payload["user_id"]}, {"_id": 0},
    )
    if not user:
        raise HTTPException(401, "User not found")
    if not user.get("mfa_enabled") or not user.get("mfa_secret"):
        # The user disabled 2FA between leg 1 and leg 2 — treat the
        # mfa_token as a normal session promotion.
        is_founder = is_founder_email(user["email"])
        is_admin = bool(user.get("is_admin")) or is_founder
        return _issue_session(user, is_admin, is_founder)

    ok = False
    if body.code:
        counter = verify_code_counter(user["mfa_secret"], body.code)
        if counter is not None:
            ok = await claim_totp_counter(db, user["user_id"], counter)
    elif body.backup_code:
        matched = matched_backup_hash(
            body.backup_code, list(user.get("mfa_backup_codes") or []))
        if matched is not None:
            ok = await claim_backup_hash(db, user["user_id"], matched)
    if not ok:
        raise HTTPException(401, "Invalid 2FA code")

    # Claim the pending token itself: a second success with the
    # same mfa_token (different factor, or a race) must not mint
    # another session. Duplicate _id = already claimed.
    jti = payload.get("jti")
    if jti:
        try:
            await db.mfa_pending_claims.insert_one({
                "_id": jti,
                "user_id": user["user_id"],
                "expires_at": datetime.fromtimestamp(
                    int(payload.get("exp") or time.time() + 300),
                    tz=timezone.utc),
            })
        except Exception as e:
            if getattr(e, "code", None) == 11000 or "duplicate" in str(e).lower():
                raise HTTPException(401, "Invalid 2FA code")
            raise HTTPException(503, "Could not verify 2FA — try again")

    is_founder = is_founder_email(user["email"])
    is_admin = bool(user.get("is_admin")) or is_founder
    # Admin Team S2 (AT1b) / D6 — a REAL TOTP/backup code was just
    # verified above (the `ok` check), so this session gets the `mfa`
    # claim. The leg-1/leg-2-disabled branch above does NOT verify
    # anything and correctly keeps the default `mfa_verified=False`.
    return _issue_session(user, is_admin, is_founder, mfa_verified=True)


# ── Part VII fix 4(b) — mint a short-lived context-bridge token ──────
# The browser extension used to send its full 7-day session JWT to
# POST /admin/ora/context-bridge. That endpoint now accepts ONLY a
# 15-minute `scope: "context_bridge"` token (see
# `cto_services.auth.require_context_bridge_token`), minted here from
# a valid session JWT. Admin-only via `require_admin` — the same gate
# the bridge endpoint itself sits behind — so a non-admin session can
# never mint one. Note for team-member admins: `require_admin` needs
# a route-registry entry for this route, and none exists yet, so in
# practice minting is Owner-only today (the extension's only user is
# the founder); a registry entry is the follow-up if team members
# ever need the bridge. The minted token preserves the session's
# `mfa` claim and is bound to the session's jti/iat, so logout and
# revoke-all-sessions kill it too (see `create_context_bridge_token`).
@router.post("/context-bridge-token")
async def mint_context_bridge_token(
    request: Request, authorization: Optional[str] = Header(None)
) -> dict:
    """Trade a valid admin session JWT for a 15-minute
    `scope: "context_bridge"` token. The session JWT itself is NOT
    accepted by the bridge endpoint any more."""
    user = await require_admin(authorization, request)
    if (
        user.get("mfa_pending")
        or user.get("link_token")
        or user.get("scope") == CONTEXT_BRIDGE_SCOPE
    ):
        raise HTTPException(
            401, "A session token is required to mint a context-bridge token"
        )
    session_jti = user.get("jti")
    session_iat = user.get("iat")
    if not session_jti or session_iat is None:
        # Pre-Iter-212m-55 session tokens carry no jti/iat; the bridge
        # token must bind to a parent session, so these cannot mint.
        # /auth/me re-signs with jti/iat — sign in again (or hit /me)
        # and minting works.
        raise HTTPException(
            401,
            "Session token is too old to mint a context-bridge token — sign in again",
        )
    token = create_context_bridge_token(
        user["user_id"],
        user["email"],
        session_jti,
        session_iat,
        is_admin=bool(user.get("is_admin")),
        mfa_verified=bool(user.get("mfa")),
    )
    return {
        "token": token,
        "scope": CONTEXT_BRIDGE_SCOPE,
        "expires_in": CONTEXT_BRIDGE_TOKEN_TTL_S,
    }


# ── 2026-08-19 SECURITY FOLLOW-UP — self-service password reset ────────
# Built after a security audit found a real founder password hardcoded
# in test files (no self-service rotation existed anywhere in the app).
# Same rate-limit/lockout conventions as /auth/login above.
_FORGOT_PW_RATE_PER_MIN = int(os.getenv("FORGOT_PW_RATE_PER_MIN", "3"))
_RESET_TOKEN_TTL_S = 3600


@router.post("/forgot-password")
async def forgot_password(body: ForgotPasswordBody, request: Request) -> dict:
    """Always returns the same generic response regardless of whether
    the email exists — avoids account-enumeration. Rate-limited per IP
    so it can't be used to spam an inbox or probe emails."""
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    client_ip = client_ip_from_request(request)
    if not await check_rate_limit_async(f"forgot-pw-ip:{client_ip}", _FORGOT_PW_RATE_PER_MIN):
        raise HTTPException(429, "Too many reset requests. Try again in a minute.")
    email = normalize_email(body.email)
    user = await db.dev_users.find_one(_email_ci(email), {"_id": 0, "user_id": 1, "email": 1, "password": 1})
    generic = {"ok": True, "message": "If that email exists, a reset link has been sent."}
    if not user or not user.get("password"):
        # No account, or an OAuth-only account with no password to reset.
        return generic
    token = secrets.token_urlsafe(32)
    await db.password_reset_tokens.update_one(
        {"user_id": user["user_id"]},
        {"$set": {
            "token": token, "email": user["email"],
            "expires_at": time.time() + _RESET_TOKEN_TTL_S,
            "used": False, "created_at": time.time(),
        }},
        upsert=True,
    )
    try:
        from services.password_reset_email import send_reset_email
        asyncio.create_task(send_reset_email(user["email"], token))
    except Exception as e:                                    # noqa: BLE001
        logger.warning("send_reset_email dispatch failed: %r", e)
    return generic


@router.post("/reset-password")
async def reset_password(body: ResetPasswordBody) -> dict:
    """2026-11-12 — SECURITY FIX (race-condition token reuse): token
    consumption is now a single atomic `find_one_and_update` gated on
    `{token, used: False, expires_at: {$gt: now}}` — the same pattern
    already proven correct in `github_app.py`'s OAuth-state claim.
    Previously this did a plain `find_one()` check, then a SEPARATE
    `update_one()` to burn the token afterwards — two concurrent
    requests with the same still-valid token could both pass the
    check before either burned it, so both could successfully reset
    the password (classic check-then-act / TOCTOU race). Only one
    concurrent request can win the atomic claim now; every losing
    request gets the exact same "Invalid or expired" error a truly
    dead token already produced — no new error surface, no behavior
    change for the normal single-request case.
    The expensive bcrypt hash is computed BEFORE the claim so expiry
    is rechecked as close as possible to the moment the token is
    actually burned and the password actually changes.
    """
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    if len(body.new_password) < 6:
        raise HTTPException(400, "New password must be at least 6 characters")
    # Cheap read-only probe so an obviously dead token never pays for
    # a bcrypt hash — this is cost control only; the atomic claim
    # below is the sole authority that actually prevents the race.
    probe = await db.password_reset_tokens.find_one({"token": body.token})
    if not probe or probe.get("used") or probe.get("expires_at", 0) < time.time():
        raise HTTPException(400, "Invalid or expired reset link. Request a new one.")
    hashed = bcrypt.hashpw(body.new_password.encode(), bcrypt.gensalt()).decode()
    row = await db.password_reset_tokens.find_one_and_update(
        {"token": body.token, "used": False, "expires_at": {"$gt": time.time()}},
        {"$set": {"used": True, "used_at": time.time()}},
    )
    if row is None:
        # Lost the race to a concurrent request, or the window closed
        # while hashing — same generic error either way (no account
        # enumeration, no "someone else just used this" leak).
        raise HTTPException(400, "Invalid or expired reset link. Request a new one.")
    await db.dev_users.update_one(
        {"user_id": row["user_id"]}, {"$set": {"password": hashed}},
    )
    return {"ok": True}


class MagicLoginExchangeBody(BaseModel):
    token: str


# 2026-08-20 — "Resume your setup" magic links (funnel_nudge_cron.py).
# Deliberately NOT the same TTL as password reset above — founder's
# call: this is a "resume where you left off" convenience link, not
# an account-security action, so 7 days > 1 hour is fine. Still:
# single-use, opaque random token, never the real session itself.
@router.post("/magic-login/exchange")
async def magic_login_exchange(body: MagicLoginExchangeBody) -> dict:
    """Consumes a magic-login token from a stage-nudge email and
    returns a real session, same shape as /auth/login. `used=True` is
    set the moment a VALID token is consumed — a forwarded/leaked
    link that's already been used can never authenticate again."""
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    row = await db.magic_login_tokens.find_one({"token": body.token})
    if not row:
        raise HTTPException(404, "invalid_link")
    if row.get("used"):
        raise HTTPException(410, "already_used")
    if row.get("expires_at", 0) < time.time():
        raise HTTPException(410, "expired")
    return await _consume_magic_token(db, row)


@router.post("/magic-login/refresh")
async def magic_login_refresh(body: MagicLoginExchangeBody) -> dict:
    """'Get a new one' — only for a token that's genuinely just time-
    expired, never for one already used (that stays permanently dead,
    same single-use guarantee as above). Possessing the original
    unguessable 32-byte token is itself proof of inbox access, so this
    mints + immediately consumes a fresh one for the same user/stage
    without a second email round-trip."""
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    old_row = await db.magic_login_tokens.find_one({"token": body.token})
    if not old_row:
        raise HTTPException(404, "invalid_link")
    if old_row.get("used"):
        raise HTTPException(410, "already_used")
    # 2026-11-12 SECURITY FIX — this used to burn `old_row` with a
    # plain unconditional update_one() right after a non-atomic
    # `.get("used")` check, so two concurrent /refresh calls for the
    # same old token could both pass the check and both mint their
    # own brand-new replacement token+session. The retire-the-old-
    # token step is now the same atomic claim used everywhere else
    # here: only one concurrent caller can win it.
    claimed_old = await db.magic_login_tokens.find_one_and_update(
        {"_id": old_row["_id"], "used": False},
        {"$set": {"used": True, "used_at": time.time()}},
    )
    if claimed_old is None:
        raise HTTPException(410, "already_used")
    from services.funnel_nudge_cron import create_magic_login_token
    new_token = await create_magic_login_token(
        db, claimed_old["user_id"], claimed_old["email"], claimed_old["stage"],
    )
    new_row = await db.magic_login_tokens.find_one({"token": new_token})
    return await _consume_magic_token(db, new_row)


async def _consume_magic_token(db, row: dict) -> dict:
    """2026-11-12 — SECURITY FIX (race-condition token reuse): this
    used to blindly `update_one({"_id": row["_id"]}, {"$set":
    {"used": True}})` with NO condition on the write itself — the
    docstring on the call sites already promised "single-use", but
    the actual write never verified it was still unused at the
    moment it ran. Two concurrent /magic-login/exchange (or /refresh)
    requests racing on the exact same row both passed their callers'
    earlier `.get("used")` read-only check, then both landed here and
    both "successfully" set used=True and both received a real
    session — a genuine single-use violation. The claim itself is now
    the atomic `find_one_and_update`: only the request that actually
    wins `{"_id": row["_id"], "used": False}` gets a session; every
    other concurrent caller gets the pre-existing `already_used`
    error a second click already produced today.
    """
    claimed = await db.magic_login_tokens.find_one_and_update(
        {"_id": row["_id"], "used": False},
        {"$set": {"used": True, "used_at": time.time()}},
    )
    if claimed is None:
        raise HTTPException(410, "already_used")
    user = await db.dev_users.find_one({"user_id": claimed["user_id"]}, {"_id": 0})
    if not user:
        raise HTTPException(404, "account_not_found")
    is_founder = is_founder_email(user.get("email", ""))
    is_admin = bool(user.get("is_admin")) or is_founder
    session = _issue_session(user, is_admin, is_founder)
    session["stage"] = claimed.get("stage")
    # Log the click the same way GET /onboarding/click does, so admin
    # visibility (emails-sent card, click-through stats) is identical
    # regardless of which link style a user actually clicked.
    try:
        now = datetime.now(timezone.utc)
        doc = await db.onboarding_emails.find_one(
            {"user_id": claimed["user_id"], "campaign": "funnel_stage_nudge",
             "stage": claimed.get("stage"), "sent_ok": True},
            sort=[("sent_at", -1)],
        )
        if doc:
            upd = {"$inc": {"click_count": 1}}
            if not doc.get("clicked_at"):
                upd["$set"] = {"clicked_at": now}
            await db.onboarding_emails.update_one({"_id": doc["_id"]}, upd)
    except Exception:
        pass
    return session


@router.post("/change-password")
async def change_password(
    body: ChangePasswordBody, authorization: Optional[str] = Header(None),
) -> dict:
    payload = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    if len(body.new_password) < 6:
        raise HTTPException(400, "New password must be at least 6 characters")
    user = await db.dev_users.find_one(
        {"user_id": payload["user_id"]}, {"_id": 0, "password": 1},
    )
    if not user or not user.get("password"):
        raise HTTPException(
            400,
            "This account signs in via GitHub/Google and has no password to change.",
        )
    if not bcrypt.checkpw(body.current_password.encode(), user["password"].encode()):
        raise HTTPException(401, "Current password is incorrect")
    hashed = bcrypt.hashpw(body.new_password.encode(), bcrypt.gensalt()).decode()
    await db.dev_users.update_one(
        {"user_id": payload["user_id"]}, {"$set": {"password": hashed}},
    )
    return {"ok": True}


class UpdatePhoneBody(BaseModel):
    phone: Optional[str] = None


@router.post("/update-phone")
async def update_phone(
    body: UpdatePhoneBody, authorization: Optional[str] = Header(None),
) -> dict:
    """2026-08-25 — Settings → Profile: add/change/clear the OPTIONAL
    phone number after signup (e.g. for OAuth users who had no signup
    form field for it). Never required — an empty/blank value clears
    the field back to None rather than erroring.
    """
    payload = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    phone = _validate_phone_optional(body.phone)
    await db.dev_users.update_one(
        {"user_id": payload["user_id"]}, {"$set": {"phone": phone}},
    )
    return {"ok": True, "phone": phone}


@router.get("/me")
async def me(authorization: Optional[str] = Header(None)) -> dict:
    payload = await current_dev(authorization)
    db = get_db()
    user = None
    if db is not None:
        # 2026-08-19 — fetch `password` too so we can compute the
        # boolean `has_password` flag below (Change Password card needs
        # it), then strip the hash before it ever leaves this function.
        user = await db.dev_users.find_one(
            {"user_id": payload["user_id"]}, {"_id": 0}
        )
    # Iter 212m-30 — coerce datetime fields to ISO strings so the JSON
    # serialiser doesn't reject the response. `created_at` is read by
    # the frontend to compute the founder welcome tint. Some legacy
    # rows have an epoch float instead of a datetime — we leave those
    # numbers untouched; getChatBgTint() handles both shapes.
    if user:
        ts = user.get("created_at")
        if isinstance(ts, datetime):
            user["created_at"] = ts.isoformat()
        user["has_password"] = bool(user.get("password"))
        # Iter 337 — SECURITY: never ship auth secrets to the client.
        # Found live on prod: /auth/me returned the TOTP `mfa_secret`,
        # hashed `mfa_backup_codes` and the raw GitHub `access_token`.
        # The frontend uses none of them (grep-verified).
        # 2026-09-08 — Wave-1 baseline triage caught the SAME leak for
        # the transient enrollment-in-progress fields: `mfa_secret_pending`
        # (plaintext TOTP secret) and `mfa_backup_codes_pending` (bcrypt
        # hashes) — set by routers/mfa.py::enroll-start and left on the
        # user doc until enroll-verify/disable clears them. Live-verified
        # leaking on test_admin_001 (stale unfinished enrollment).
        for _secret_field in ("mfa_secret", "mfa_backup_codes", "password",
                               "mfa_secret_pending", "mfa_backup_codes_pending"):
            user.pop(_secret_field, None)
        gh = user.get("github")
        if isinstance(gh, dict):
            gh.pop("access_token", None)
    # Iter 212m-48 — auto-refresh the session token on every /auth/me
    # call. The frontend already hits this on app boot and on focus,
    # so active users glide indefinitely while idle / leaked tokens
    # die within the new 7-day window.
    # Admin Team S2 (AT1b) / D6 — preserve the INCOMING token's own
    # `mfa` claim across this refresh. Without this, a team member who
    # just completed 2FA login would lose admin access on the very
    # next /auth/me call (fired on every app focus), since a refresh
    # that always re-minted `mfa_verified=False` would silently drop
    # the claim their session already earned.
    fresh_token = create_token(
        payload["user_id"],
        payload.get("email", (user or {}).get("email", "")),
        is_admin=bool((user or {}).get("is_admin") or payload.get("is_admin")),
        mfa_verified=bool(payload.get("mfa")),
    )
    # 2026-08-27 · Phase E — workcard_chip_v2 flag (default OFF,
    # allowlist [test_admin_001]), same pattern as the existing
    # workcard_* flags. /auth/me is called on every app boot + focus,
    # so this is the one place every chip-rendering surface can read
    # it without a new endpoint.
    from services.feature_flags import is_enabled
    chip_v2_enabled = await is_enabled("workcard_chip_v2", user_id=payload["user_id"])
    # 2026-09-28 MASTER TASK R5/Part1#3,4 — same pattern, same reason:
    # /automations and the user-facing /analytics ("Insights") nav
    # item + route are now default-OFF (see feature_flags collection
    # for why). Admin-only /admin/analytics is unaffected — it's a
    # completely separate route/endpoint gated by is_admin, not this
    # flag.
    automations_page_enabled = await is_enabled("user_automations_page", user_id=payload["user_id"])
    analytics_page_enabled = await is_enabled("user_analytics_page", user_id=payload["user_id"])
    ship_wall_enabled = await is_enabled("public_ship_wall", user_id=payload["user_id"])
    # 2026-10 — C4 fix. PrMiniGuide / the pre-ship "What happens next"
    # card used to unconditionally say "we'll open a pull request",
    # regardless of this flag's real value — false in production,
    # where every ship commits straight to the base branch. Same
    # is_enabled() call that actually gates the ship behavior
    # (routers/loop.py), so the copy can never drift from reality
    # again without this value drifting with it.
    ship_via_pr_enabled = await is_enabled("ship_via_pr", user_id=payload["user_id"])
    # Part 2c B4 — Project Versions "Changes" page. Default OFF, same
    # pattern as every other page flag above; this task never turns
    # it on.
    project_versions_enabled = await is_enabled("project_versions", user_id=payload["user_id"])
    # Aurem Loop harness Phase B — /harness page + download. Default
    # OFF; D1 (hosting the real package) is not approved, so this
    # stays off until that happens regardless of this flag.
    harness_page_enabled = await is_enabled("harness_page", user_id=payload["user_id"])
    return {"ok": True, "user": user or payload, "token": fresh_token,
            "workcard_chip_v2_enabled": chip_v2_enabled,
            "automations_page_enabled": automations_page_enabled,
            "analytics_page_enabled": analytics_page_enabled,
            "ship_wall_enabled": ship_wall_enabled,
            "ship_via_pr_enabled": ship_via_pr_enabled,
            "project_versions_enabled": project_versions_enabled,
            "harness_page_enabled": harness_page_enabled}


@router.get("/tokens")
async def get_tokens(authorization: Optional[str] = Header(None)) -> dict:
    """Return the current wallet balance for the authenticated user
    (the ACCOUNT's balance — team members share the owner's wallet,
    they never carry their own)."""
    from services.team_permissions import check_permission
    payload = await current_dev(authorization)
    db = get_db()
    if db is None:
        return {"ok": True, "tokens_remaining": 0}
    ctx = await check_permission(payload, "billing", "read", db=db)
    u = await db.dev_users.find_one(
        {"user_id": ctx["effective_account_id"]}, {"_id": 0, "tokens_remaining": 1}
    )
    return {"ok": True, "tokens_remaining": int((u or {}).get("tokens_remaining", 0))}


@router.get("/me/funnel-stage")
async def my_funnel_stage(authorization: Optional[str] = Header(None)) -> dict:
    """2026-08-20 — powers the in-app "ORA Guide" mascot. Same stage
    waterfall as the email nudge cron (services/funnel_nudge_cron.py)
    but live, single-user, and with NO 24h stuck-gate — the mascot
    should react the instant a user lands on a stage, not a day later."""
    payload = await current_dev(authorization)
    db = get_db()
    if db is None:
        return {"ok": True, "stage": None}
    from services.funnel_nudge_cron import current_stage_for_user
    stage = await current_stage_for_user(db, payload["user_id"])
    return {"ok": True, "stage": stage}



# ── Iter 212m-235 — Track selection (Personal Track vs Developer Track).
# Users pick their track at signup and CAN switch later via Settings.
# Existing users are backfilled to "developer" via a startup task in
# main.py (see _backfill_dev_users_track).
_ALLOWED_TRACKS = ("developer", "personal")


class SetTrackBody(BaseModel):
    track: str


@router.post("/set-track")
async def set_track(
    body: SetTrackBody,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Set the caller's track. Called by:
      1. Signup flow — right after account creation, once per user.
      2. Settings → "Switch to Developer Mode" (or reverse) — any time.

    Idempotent — writing the same value twice is a no-op. The updated
    field surfaces on the next `/auth/me` call so the frontend can
    re-route without a session refresh.
    """
    payload = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    track = (body.track or "").strip().lower()
    if track not in _ALLOWED_TRACKS:
        raise HTTPException(
            400,
            {"reason": "invalid_track",
             "allowed": list(_ALLOWED_TRACKS)},
        )
    now = time.time()
    await db.dev_users.update_one(
        {"user_id": payload["user_id"]},
        {"$set": {"track": track, "track_updated_at": now}},
    )
    return {"ok": True, "track": track, "updated_at": now}


# ─────────────────────── Iter 307 · JWT revocation ────────────────────────
#
# `jti` and `iat` have been on every issued token since iter 212m-55 but
# were never consulted server-side — logout was purely a localStorage
# wipe. These endpoints close that loop. See services/token_revocation.py
# for the store design and hot-path cost measurements.

class RevokeAllBody(BaseModel):
    user_id: str
    reason: Optional[str] = None


@router.post("/logout")
async def logout(authorization: Optional[str] = Header(None)) -> dict:
    """Server-side revocation of the caller's current token.
    Adds this token's jti to `revoked_tokens` with a TTL matching the
    token's own `exp`, so every subsequent request that presents the
    same token is rejected in `current_dev` with 401.

    Idempotent — logging out twice with the same token is a no-op.

    Failure modes:
      - Missing / malformed Authorization header → 401 (via current_dev).
      - Already-expired token → 401 (via current_dev). Nothing to revoke.
      - DB unavailable → 503, so the caller retries. We do NOT silently
        clear localStorage and pretend — that would leave the server-side
        session live while the UI thinks it's out.
    """
    payload = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected — cannot revoke token")
    from services.token_revocation import revoke_jti
    jti = payload.get("jti")
    exp = payload.get("exp")
    if not jti or not exp:
        # Legacy tokens without jti/exp (pre-iter-212m-55) — can't be
        # per-token-revoked. Client should just drop the token; the
        # 7-day expiry caps blast radius.
        return {"ok": True, "revoked": False,
                "reason": "legacy_token_no_jti"}
    ok = await revoke_jti(
        db, jti=jti, exp=int(exp),
        user_id=payload.get("user_id"),
        reason="logout",
    )
    if not ok:
        raise HTTPException(503, "Revocation store write failed — retry")
    return {"ok": True, "revoked": True, "jti_last6": jti[-6:]}


@router.post("/revoke-all-sessions")
async def revoke_all_sessions(
    body: RevokeAllBody,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Admin-only: nuke every active session for a user by setting
    their `session_barrier_at = now`. All existing JWTs for that user
    (regardless of jti) start rejecting on the next request.

    O(1) write — no need to enumerate active tokens.

    Used by the founder when a specific user's device / credentials
    are suspected compromised. The user must log in again to get a
    fresh token issued after the barrier.

    Also allowed for a user to revoke THEIR OWN sessions (e.g. "log me
    out of all my devices" flow) — same endpoint, same body, matching
    user_id.
    """
    caller = await current_dev(authorization)
    target = body.user_id.strip()
    if not target:
        raise HTTPException(400, "user_id required")
    is_self  = caller.get("user_id") == target
    is_admin = caller.get("is_admin") or caller.get("tier") == "founder"
    if not (is_self or is_admin):
        raise HTTPException(403, "Only the account owner or an admin can revoke sessions")
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    from services.token_revocation import revoke_all_for_user
    modified = await revoke_all_for_user(
        db, user_id=target,
        reason=(body.reason or ("self" if is_self else "admin_nuke")),
    )
    return {"ok": True, "user_id": target,
            "sessions_nuked": modified,
            "actor": "self" if is_self else "admin"}



# ═════════════════════════════════════════════════════════════════════
# Iter 388t · GDPR/DSAR self-serve delete.
#
# `POST /auth/delete-me` — the current user's OWN account, hard-deleted.
# Cascade covers 15 collections, cancels active Stripe subscription
# immediately, and revokes GitHub App installations (see
# services/user_deletion.py for the shared helper).  Founder accounts
# cannot self-delete (they must contact support — deleting one would
# brick login + billing infra for every other user).
# ═════════════════════════════════════════════════════════════════════


class DeleteMeBody(BaseModel):
    email_confirmation: str


@router.post("/delete-me")
async def delete_me(
    body: DeleteMeBody,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Self-serve account deletion for GDPR / DSAR compliance.

    Body: {"email_confirmation": "<user's own email verbatim>"}

    - Requires the caller's JWT (`current_dev`).
    - Refuses if the caller is a founder (403).
    - Refuses if `email_confirmation` doesn't match the caller's
      registered email exactly (422).
    - On success:
        1. Cancels active Stripe subscription (immediate).
        2. Revokes every GitHub App installation the caller owns.
        3. Purges rows across 15 user-scoped Mongo collections.
        4. Emits an audit log line.
        5. Returns 200 with the deletion report.
      The caller's JWT is now dangling (their `dev_users` row is gone),
      so the client-side flow logs out immediately after this call.
    """
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")

    email = (user.get("email") or "").strip().lower()
    user_id = user.get("user_id")
    if not user_id or not email:
        raise HTTPException(400, "Malformed session — please sign in again")

    # Founder-block first — belt + suspenders alongside is_founder helper.
    from services.user_deletion import is_founder as _is_founder
    if await _is_founder(email):
        raise HTTPException(
            403,
            "Founder accounts cannot self-delete. Contact support if a "
            "genuine deletion is required — this refusal exists to "
            "prevent bricking the platform for other users.",
        )

    # Confirmation phrase must exactly match the caller's own email.
    typed = (body.email_confirmation or "").strip().lower()
    if typed != email:
        raise HTTPException(
            422,
            "email_confirmation does not match your account email. "
            "Type your email exactly to confirm.",
        )

    from services.user_deletion import cascade_delete_user_data
    report = await cascade_delete_user_data(db, user_id)

    logger.info(
        "user self-deleted user_id=%s email=%s stripe_cancelled=%s "
        "github_revoked=%d deletions=%s",
        user_id, email, report.get("stripe_cancelled"),
        len(report.get("github_revoked") or []),
        report.get("deletions"),
    )
    return {
        "ok":       True,
        "message":  "Your account and all associated data have been permanently deleted.",
        "report":   report,
    }


class OnboardingIntentBody(BaseModel):
    intent: str  # "has_repo" | "has_idea"


@router.post("/onboarding-intent")
async def set_onboarding_intent(
    body: OnboardingIntentBody, authorization: Optional[str] = Header(None),
) -> dict:
    """Onboarding Step 4 · S-A (2026-08-26) — one 2-choice click, asked
    at signup or on the connect screen: "Do you already have a repo,
    or starting from an idea?" One click, no form. Idempotent —
    overwrites on repeat calls (the UI should only show the prompt
    once, but a second call is harmless)."""
    if body.intent not in ("has_repo", "has_idea"):
        raise HTTPException(400, "intent must be 'has_repo' or 'has_idea'")
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "database unavailable")
    await db.dev_users.update_one(
        {"user_id": user["user_id"]},
        {"$set": {"onboarding_intent": body.intent}},
    )
    return {"ok": True, "onboarding_intent": body.intent}
