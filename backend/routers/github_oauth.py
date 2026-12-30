"""
routers/github_oauth.py — AUREM Dev
OAuth + repo-list endpoints. Mounted under /api/aurem-dev/github/oauth/*
so it does not collide with the legacy /github/{status,push} surface.
"""
# arch: allow-http — OAuth token exchange with github.com API (iter 212m-225)
from __future__ import annotations
import logging
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from services.http import ext_client
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from cto_services.auth import LINK_TOKEN_TTL_SECONDS, create_link_token, create_token, current_dev, resolve_github_nav_user
from cto_services.db import get_db
import services.github_app as _ga
from services.github_oauth import auth_url, exchange, gh_user, gh_repos, IDENTITY_SCOPES
from services.usage import is_founder_email
from routers.github_funnel import track_server_side as _funnel_track  # 2026-08-01

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/github/oauth", tags=["GitHub OAuth"])
# Iter 2026-10-24 — shared with routers/github_app.py's own state TTL so
# the `gha:` state we mint below (after the account-switch step) expires
# on the exact same schedule a normal /github/app/install state would.
_GHA_STATE_TTL_SECONDS = 15 * 60


# ---------------------------------------------------------------------------
# FIX #2 (2026-11-18) -- OAuth open redirect (session-token theft).
# The OAuth callbacks redirect to {origin}/oauth-finish with the session
# JWT in the URL fragment. The origin used to come straight from the
# Origin / Referer / X-Forwarded-Host request headers, so an attacker site
# could have the token delivered to its own origin. Only origins the app
# itself trusts may now be used for a redirect; anything else falls back
# to the app own default URL. Trusted origins come from the app own
# configuration: APP_URL / FRONTEND_URL (the app public URL -- in the
# Emergent preview this is the preview pod own URL) and ALLOWED_ORIGINS
# (the same setting backend/main.py uses for CORS), plus the production
# site https://auremcto.com (and www) and localhost for local development
# (http://localhost:3000 and :5173) -- the same defaults main.py uses for
# its CORS allowlist. X-Forwarded-Host is never trusted: it is
# attacker-controlled.
_TRUSTED_REDIRECT_ORIGIN_DEFAULTS = (
    "https://auremcto.com",
    "https://www.auremcto.com",
    "http://localhost:3000",
    "http://localhost:5173",
)


def _trusted_redirect_origins():
    """Origins the app trusts for OAuth redirects, from its own config."""
    origins = set(_TRUSTED_REDIRECT_ORIGIN_DEFAULTS)
    for env_name in ("APP_URL", "FRONTEND_URL", "ALLOWED_ORIGINS"):
        for value in (os.getenv(env_name) or "").split(","):
            normalised = _normalize_origin(value)
            if normalised:
                origins.add(normalised)
    return origins


def _normalize_origin(value):
    """Normalise an origin string to scheme://host[:port], or None."""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(str(value).strip())
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if not parsed.netloc or parsed.username or parsed.password:
            return None
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        netloc = host
        if parsed.port:
            netloc = f"{host}:{parsed.port}"
        return f"{parsed.scheme.lower()}://{netloc}"
    except Exception:
        return None


def _is_trusted_redirect_origin(value):
    """True when value is exactly one of the trusted redirect origins."""
    normalised = _normalize_origin(value)
    return normalised is not None and normalised in _trusted_redirect_origins()


def _default_frontend_url():
    """The app own default frontend URL (no trusted origin presented)."""
    for env_name in ("APP_URL", "FRONTEND_URL"):
        default = _normalize_origin(os.getenv(env_name) or "")
        if default:
            return default
    return "https://auremcto.com"


def _safe_redirect_origin(value):
    """Return value when it is a trusted origin, else the app default."""
    normalised = _normalize_origin(value)
    if normalised and normalised in _trusted_redirect_origins():
        return normalised
    return _default_frontend_url()


def _request_origin(req: Request) -> Optional[str]:
    """Return the request origin, but only when it is a trusted origin.

    FIX #2 (OAuth open redirect): Origin / Referer headers are
    attacker-controlled, so they are only honoured when they name one of
    the app own trusted redirect origins (see _trusted_redirect_origins).
    X-Forwarded-Host is never trusted. Returns None when no trusted origin
    was presented; callers fall back to the app own default URL.
    """
    candidates = []
    origin = req.headers.get("origin")
    if origin:
        candidates.append(origin)
    ref = req.headers.get("referer") or req.headers.get("referrer")
    if ref:
        from urllib.parse import urlparse
        parsed = urlparse(ref)
        if parsed.scheme and parsed.netloc:
            candidates.append(f"{parsed.scheme}://{parsed.netloc}")
    for candidate in candidates:
        trusted = _normalize_origin(candidate)
        if trusted and trusted in _trusted_redirect_origins():
            return trusted
    return None


def _frontend_url(path: str, query: str, origin: Optional[str] = None) -> str:
    """Build a frontend URL for an OAuth redirect.

    FIX #2: origin is only honoured when it is a trusted redirect origin
    (see _safe_redirect_origin); anything else falls back to the app own
    default URL, so a forged Origin / Referer / X-Forwarded-Host header
    can never steer the redirect (and the session token in its fragment)
    to an attacker site.
    """
    base = _safe_redirect_origin(origin)
    if not base:
        raise HTTPException(500, "APP_URL not configured")
    return f"{base}{path}?{query}"


def _frontend_settings_url(query: str, origin: Optional[str] = None) -> str:
    return _frontend_url("/settings", query, origin=origin)


# 2026-11-11 — Fix 7: safe `?next=` redirect target, carried through
# oauth_states (never through the `state` value itself — that stays an
# opaque CSRF nonce per OAuth best practice). Mirrors the EXACT same
# validation Login.jsx/Signup.jsx already apply client-side (must be a
# same-origin relative path: starts with "/", not "//"), re-checked
# here server-side since a state row is untrusted input too. Also
# rejects backslashes (browsers sometimes normalize `\` to `/`, which
# is how `/\evil.com` style payloads bypass a naive `startswith` check).
def _safe_next(raw: Optional[str]) -> Optional[str]:
    if not raw or len(raw) > 2048:
        return None
    if "\\" in raw or not raw.startswith("/") or raw.startswith("//"):
        return None
    return raw


async def _gh_primary_email(token: str) -> Optional[str]:
    """GitHub's /user endpoint returns email=null when the user marked
    it private. Hit /user/emails (needs read:user / user:email scope
    which our SCOPES list already includes via read:user) to find the
    verified primary.

    2026-02-12 · Batch 8b — migrated to services.http.ext_client.
    Retains graceful-degrade contract: ANY failure (network,
    timeout, non-2xx from raise_for_status, ExternalCallError from
    the wrapper) is swallowed and returns None. Signup flow at
    line 357 depends on this — a raise here would 500 the OAuth
    callback and break login for users with private emails.
    """
    try:
        async with ext_client("github", timeout=httpx.Timeout(10.0)) as c:
            r = await c.get(
                "https://api.github.com/user/emails",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            r.raise_for_status()
            for row in r.json() or []:
                if row.get("primary") and row.get("verified"):
                    return row.get("email")
            for row in r.json() or []:
                if row.get("verified"):
                    return row.get("email")
    except Exception as e:
        logger.warning(f"[oauth] /user/emails fetch failed: {e!r}")
    return None


@router.post("/link-token")
async def mint_github_link_token(authorization: Optional[str] = Header(None)):
    """FIX #1 (2026-11-17) -- mint a single-use GitHub navigation link token.

    The frontend calls this with the session JWT in the Authorization
    header (the axios interceptor attaches it) and opens the popup with
    the returned token instead of the JWT, because a `window.open` /
    `<a href>` navigation cannot send an Authorization header and a
    session JWT must never appear in a URL (browser history, server
    logs, Referer). The token is a 5-minute, single-purpose, single-use
    JWT accepted only by the `?auth=` parameter of /github/oauth/connect
    and /github/app/install; it is rejected as a session token
    everywhere else.
    """
    user = await current_dev(authorization)
    return {
        "link_token": create_link_token(user["user_id"], user.get("email") or ""),
        "expires_in": LINK_TOKEN_TTL_SECONDS,
    }


@router.get("/connect")
async def connect(
    request: Request,
    authorization: Optional[str] = Header(None),
    auth: Optional[str] = Query(None),
    signup: Optional[str] = Query(None),
    intent: Optional[str] = Query(None),
    force_reauth: Optional[str] = Query(None),
    app_install: Optional[str] = Query(None),
    fs: Optional[str] = Query(default=None),    # 2026-08-01 funnel session_id
    fsrc: Optional[str] = Query(default=None),  # 2026-08-01 funnel source
    next: Optional[str] = Query(default=None),  # 2026-11-11 Fix 7 — post-auth return path
):
    """Kick off OAuth.

    Three modes:
      • **Connect** (default) — used by an already-logged-in user from
        Settings to attach GitHub to their existing AUREM account. JWT
        required (Authorization header or `?auth=` query for browser
        navigation).
      • **Signup** (`?signup=1`) — true OAuth-first auth from the /signup
        page. No JWT required. Callback either logs in the matching user
        or creates a new account from the GitHub identity.
      • **Login** (`?signup=1&intent=login`) — same OAuth-first auth, but
        originating from /login. On cancel we send the user back to
        /login (not /signup) — iter 113 UX fix.

    `?force_reauth=1` (Iter 212) — append `prompt=select_account` so
    GitHub re-shows the authorize page and lets the user switch accounts
    instead of silently returning the cached session. Used by the
    "Switch GitHub account" link in the Add-Project modal.

    `?app_install=1` (Iter 2026-10-24) — a lightweight, IDENTITY-ONLY
    reauth (always `prompt=select_account`, never writes anything to
    `dev_users.github`) used ONLY to force the browser's github.com
    session onto whichever account the user just picked BEFORE chaining
    into the real GitHub App install URL. Root-caused founder report:
    "Add repository" for a second project kept landing on the FIRST
    project's already-installed GitHub account's settings page — that is
    standard, unavoidable GitHub behavior when `/apps/<slug>/
    installations/new` is hit by an already-authenticated browser.
    GitHub has no query param to override it. The only lever available
    is switching the browser's *own* github.com session first, which
    this does via `prompt=select_account` on the ordinary OAuth
    authorize page. `useGitHubConnectStatus.js::startConnect()` now
    always routes through here instead of hitting `/github/app/install`
    directly, so every "Connect GitHub" click shows the account picker.
    See the `app_install_switch` branch in `/callback` for what happens
    after the user picks an account.

    `?fs=<session_id>&fsrc=<source>` (2026-08-01) — funnel telemetry
    hooks so the client `cta_click` event and the server-side
    `oauth_redirect`/`callback_received`/`linked` events all share a
    session_id. Both params are stored in `oauth_states` and re-read
    inside `/callback` so the whole flow is stitchable.
    """
    is_app_install = (app_install or "").lower() in ("1", "true", "yes")
    fr = is_app_install or (force_reauth or "").lower() in ("1", "true", "yes")
    origin = _request_origin(request)
    db = get_db()
    if signup in ("1", "true", "yes"):
        # Anonymous OAuth start — state nonce only, no user binding.
        # iter 113 — encode the originating page in the state prefix so
        # we know where to redirect on cancel. Auth behaviour is
        # identical for both prefixes.
        prefix = "login" if (intent or "").lower() == "login" else "signup"
        nonce = uuid.uuid4().hex
        state = f"{prefix}:{nonce}"
        if db is not None:
            await db.oauth_states.insert_one({
                "state":      state,
                "mode":       prefix,
                "user_id":    None,
                "ts":         time.time(),
                # Iter 212m-99 — capture the live origin so /callback
                # can redirect back to the same host the user started
                # on (preview pod, auremcto.com, aurem.dev, custom).
                "origin":     origin,
                # Iter 212j — tz-aware created_at for the 5-min TTL
                # check in /callback. Prevents replay of stale state
                # rows if a user opens the OAuth tab, leaves it for
                # hours, then completes auth.
                "created_at": datetime.now(timezone.utc),
                # 2026-08-01 — funnel stitching.
                "funnel_session": fs,
                "funnel_source":  fsrc or prefix,
                # 2026-11-11 — Fix 7: safe post-auth return path.
                "next": _safe_next(next),
            })
        # 2026-08-01 — server-side funnel event.
        await _funnel_track(
            "oauth_redirect", source=(fsrc or prefix),
            session_id=fs, meta={"mode": prefix},
        )
        # Iter 212m-187 — signup/login only needs identity (profile +
        # email), NOT repo access. Repo connect happens later via the
        # PAT wizard.
        return RedirectResponse(
            url=auth_url(state, force_reauth=fr, scopes=IDENTITY_SCOPES))

    # Connect mode — must be authenticated.
    # FIX #1 (2026-11-17) -- `auth` may carry a single-use link token
    # (minted via POST /github/oauth/link-token) instead of the session
    # JWT, which must never appear in a URL. Legacy session JWTs are
    # still accepted here until the remaining callers are migrated.
    user = await resolve_github_nav_user(authorization, auth)
    state = f"{user['user_id']}:{uuid.uuid4().hex}"
    mode = "app_install_switch" if is_app_install else "connect"
    if db is not None:
        await db.oauth_states.insert_one({
            "state":      state,
            "mode":       mode,
            "user_id":    user["user_id"],
            "ts":         time.time(),
            "origin":     origin,
            "created_at": datetime.now(timezone.utc),
            "funnel_session": fs,
            "funnel_source":  fsrc or mode,
        })
    # 2026-08-01 — server-side funnel event.
    # 2026-08-24 — dedupe fix: when `fs` is missing (unstitched popup
    # navigations, retries) the old code let track_server_side mint a
    # RANDOM srv:* session per hit, so one user retrying inflated
    # oauth_redirect above cta_click (observed 13 vs 11 in production).
    # Authenticated connects now fall back to a deterministic per-user
    # session id, so the (session_id, stage) dedupe actually dedupes.
    await _funnel_track(
        "oauth_redirect", source=(fsrc or mode),
        session_id=fs or f"srv:uid:{user['user_id']}",
        user_id=user["user_id"],
        meta={"mode": mode},
    )
    return RedirectResponse(url=auth_url(
        state, force_reauth=fr,
        scopes=IDENTITY_SCOPES if is_app_install else None,
    ))


@router.get("/callback")
async def callback(
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
    error_description: Optional[str] = Query(default=None),
):
    """GitHub redirects here after the user finishes the consent flow.

    Two non-success paths to handle gracefully (without 422):
      1. User clicked **Cancel** on GitHub → `?error=access_denied&...`
         (no `code` present). We redirect to the frontend with a friendly
         "github=cancelled" message instead of FastAPI's stock 422.
      2. Any other GitHub-side error → same friendly redirect.
    Success path: `?code=...&state=...` exchanges the code and continues.
    """
    # Iter 109/113 — user-cancelled the GitHub consent screen.
    if error or not code:
        logger.info("[oauth] callback non-success: error=%s code_present=%s state=%s",
                    error, bool(code), state)
        # 2026-08-01 — funnel event even on cancel/error so we can
        # measure abandonment rate on the GitHub consent screen.
        try:
            s_funnel = None
            db_f = get_db()
            if db_f is not None and state:
                s_funnel = await db_f.oauth_states.find_one({"state": state})
        except Exception:
            s_funnel = None
        await _funnel_track(
            "callback_received",
            source=(s_funnel or {}).get("funnel_source") or "unknown",
            session_id=(s_funnel or {}).get("funnel_session"),
            meta={"outcome": "error", "reason": error or "missing_code"},
        )
        # Iter 212m-99 — pull origin out of the state row so the
        # cancel-redirect lands on the same host the user started on.
        cancel_origin = None
        cancel_mode = None
        cancel_next = None
        try:
            db_tmp = get_db()
            if db_tmp is not None and state:
                s_tmp = await db_tmp.oauth_states.find_one({"state": state})
                cancel_origin = (s_tmp or {}).get("origin")
                cancel_mode = (s_tmp or {}).get("mode")
                cancel_next = (s_tmp or {}).get("next")
        except Exception:
            pass
        # Clean up the dangling state row so it can't be replayed.
        try:
            db = get_db()
            if db is not None and state:
                await db.oauth_states.delete_one({"state": state})
        except Exception:
            pass
        # Iter 2026-10-24 — the `app_install_switch` round-trip runs
        # INSIDE the GitHub-App-install popup, not a full /projects tab
        # — cancelling it here must close that same popup, not navigate
        # it to the full Projects page. Reuse the App-install flow's own
        # popup-closing bridge so useGitHubConnectStatus.js's existing
        # "popup closed = denied" handling applies unchanged.
        if cancel_mode == "app_install_switch":
            return RedirectResponse(
                url="/api/aurem-dev/github/app/installed?status=err&err=account_switch_cancelled"
            )
        # Decide where to send them based on the state prefix:
        #   "login:..."  → /login    (iter 113 — UX fix)
        #   "signup:..." → /signup
        #   any user-id prefix → /projects (iter 197 — connect flow
        #     starts on Projects page, errors should land back there
        #     so the user sees them in context and the PAT fallback
        #     auto-reveals via the `?github=…` useEffect)
        target_path = "/projects"
        if state and state.startswith("signup:"):
            target_path = "/signup"
        elif state and state.startswith("login:"):
            target_path = "/login"
        reason = error or "missing_code"
        # Keep the redirect URL short — frontend reads ?github=cancelled
        # 2026-11-11 — Fix 7: carry the return path through a cancelled
        # attempt too, so retrying from /login or /signup still comes
        # back to /harness (or wherever) instead of losing it.
        cancel_query = f"github=cancelled&reason={reason}"
        if cancel_next:
            from urllib.parse import quote_plus as _qp
            cancel_query += f"&next={_qp(cancel_next)}"
        return RedirectResponse(
            url=_frontend_url(target_path, cancel_query, origin=cancel_origin)
        )

    if not state or ":" not in state:
        # 2026-09-22 · Revenue Recovery audit — this branch and the two
        # below it (unknown state, expired state) previously raised with
        # ZERO funnel telemetry, making every one of these failures
        # invisible to /funnel/github/stats. That blind spot is exactly
        # what made "is OAuth actually the activation blocker?" unanswerable
        # from the dashboard — the funnel showed oauth_redirect counts but
        # no matching callback_received failures to explain the drop-off.
        await _funnel_track(
            "callback_received", source="unknown", session_id=None,
            meta={"outcome": "error", "reason": "invalid_state"},
        )
        raise HTTPException(400, "Invalid state")
    mode_or_user, _, _ = state.partition(":")

    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")

    # Verify state was actually issued by us
    s = await db.oauth_states.find_one({"state": state})
    if not s:
        await _funnel_track(
            "callback_received", source="unknown", session_id=None,
            meta={"outcome": "error", "reason": "unknown_state"},
        )
        raise HTTPException(400, "Unknown OAuth state")
    # Iter 212j — 5-minute TTL on OAuth state. Without this, a user
    # who opens the OAuth tab and finishes auth hours later could
    # complete the callback against a stale row (or, worse, an
    # attacker who steals an old state value could replay it). The
    # row is also deleted on success/error below so single-use is
    # guaranteed; this guards the time dimension.
    created_at = s.get("created_at")
    if isinstance(created_at, datetime):
        # Coerce naive datetimes to UTC for consistent comparison.
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - created_at > timedelta(minutes=5):
            await db.oauth_states.delete_one({"state": state})
            await _funnel_track(
                "callback_received",
                source=s.get("funnel_source") or "unknown",
                session_id=s.get("funnel_session"),
                meta={"outcome": "error", "reason": "state_expired"},
            )
            # Iter 2026-10-24 — this round-trip runs inside the small
            # App-install popup; a raw 400 JSON there just leaves the
            # user staring at it. Close the popup the same way a plain
            # cancel already does instead.
            if s.get("mode") == "app_install_switch":
                return RedirectResponse(
                    url="/api/aurem-dev/github/app/installed?status=err&err=account_switch_expired"
                )
            raise HTTPException(400, "OAuth state expired")
    flow = s.get("mode") or (
        "signup" if mode_or_user in ("signup", "login") else "connect"
    )
    # Iter 212m-99 — origin captured at /connect time; falls back to APP_URL.
    state_origin = s.get("origin")
    # 2026-08-01 — funnel stitching info pulled from state row.
    funnel_session = s.get("funnel_session")
    funnel_source  = s.get("funnel_source") or flow
    # Iter 113 — both `signup:` and `login:` prefixes use the same
    # OAuth-first auth path. The only difference is the cancel-redirect
    # target (handled above) and where the SUCCESS path sends them on
    # login (existing user → /dashboard either way, new user → /dashboard).

    # Exchange code → token → GitHub user (common to both flows).
    try:
        token = await exchange(code)
        info  = await gh_user(token)
    except Exception as e:
        logger.error(f"[oauth] callback failed: {e!r}")
        # 2026-08-01 — funnel event for exchange failures too.
        await _funnel_track(
            "callback_received", source=funnel_source,
            session_id=funnel_session,
            meta={"outcome": "exchange_error", "reason": str(e)[:200]},
        )
        await db.oauth_states.delete_one({"state": state})
        # Iter 2026-10-24 — same popup-bridge treatment as the cancel
        # and expired-state branches above: this flow never shows a
        # full page, so a failed exchange must close the popup too,
        # not bounce it to the full Settings app.
        if flow == "app_install_switch":
            return RedirectResponse(
                url="/api/aurem-dev/github/app/installed?status=err&err=account_switch_failed"
            )
        # Iter 197 — connect-flow exchange errors should land back on
        # /projects (where the user started) rather than /settings, so
        # the inline error banner + auto-revealed PAT fallback are
        # visible in context.
        err_path = "/projects" if flow == "connect" else "/settings"
        from urllib.parse import quote_plus
        return RedirectResponse(
            url=_frontend_url(err_path, f"github=error&msg={quote_plus(str(e))}",
                              origin=state_origin)
        )

    # 2026-08-01 — success side of callback_received.
    await _funnel_track(
        "callback_received", source=funnel_source,
        session_id=funnel_session,
        meta={"outcome": "success", "flow": flow},
    )

    await db.oauth_states.delete_one({"state": state})

    gh_login  = (info or {}).get("login") or ""
    gh_avatar = (info or {}).get("avatar_url") or ""
    gh_email  = (info or {}).get("email")
    # Iter 212m-218 — capture display name for git author identity.
    # GitHub's `/user` endpoint returns `name` as the user's public
    # profile name (may be null if the user never set one).
    gh_name   = (info or {}).get("name") or ""
    # Q2 (2026-02) — defense in depth: sanitize even provider-supplied
    # names (same single write-time fix as email/password signup).
    # Safe for the git-author-identity use above too — a legit git
    # author name never needs HTML tags.
    from services.signup_guards import sanitize_display_name
    gh_name   = sanitize_display_name(gh_name)

    # ── Signup / sign-in flow ─────────────────────────────────────────
    # 2026-11-11 — bug found while writing the real-success-path
    # regression test (test_regression_iter2026_70): `flow` above is
    # the LITERAL state-row `mode` ("signup" OR "login"), never just
    # "signup" — so a real login-intent success (`/connect?signup=1&
    # intent=login`, exactly what the "Continue with GitHub" button on
    # /login sends) was falling through to the unrelated
    # connect-existing-account branch below, corrupting a dev_users
    # update with the literal user_id "login" and redirecting to
    # /settings instead of minting a JWT and landing on /oauth-finish.
    # Iter 113's own docstring already promised "both signup: and
    # login: prefixes use the same OAuth-first auth path" — this
    # restores that for real.
    if flow in ("signup", "login"):
        # Pull a verified email if GitHub hid it on the public profile.
        if not gh_email:
            gh_email = await _gh_primary_email(token)
        # Find an existing AUREM account to log in.
        existing = None
        if gh_login:
            existing = await db.dev_users.find_one(
                {"github.login": gh_login}, {"_id": 0},
            )
        if not existing and gh_email:
            existing = await db.dev_users.find_one(
                {"email": {"$regex": f"^{re.escape(gh_email)}$",
                           "$options": "i"}},
                {"_id": 0},
            )

        if existing:
            user_id   = existing["user_id"]
            user_mail = existing.get("email") or gh_email or ""
            is_admin  = bool(existing.get("is_admin"))
            is_new_account = False  # Iter 156 — return-login, not signup
            await db.dev_users.update_one(
                {"user_id": user_id},
                {"$set": {"github": {
                    "id":           (info or {}).get("id"),   # iter 211
                    "access_token": token,
                    "login":        gh_login,
                    "name":         gh_name,                  # iter 212m-218
                    "email":        gh_email or "",           # iter 212m-218
                    "avatar_url":   gh_avatar,
                    "connected_at": time.time(),
                }}},
            )
        else:
            # Brand-new account, no password (GitHub-only sign-in).
            is_new_account = True  # Iter 156 — fire signup conversion downstream
            user_id   = uuid.uuid4().hex
            # If GitHub still hid the email, fall back to a stable
            # synthetic so the unique constraint never bites us.
            user_mail = gh_email or f"{gh_login or user_id}@users.noreply.github.com"
            is_founder = is_founder_email(user_mail)
            is_admin   = is_founder
            tier       = "founder" if is_founder else "free"
            # Q1 (2026-02) — same single source of truth as the other
            # two signup paths (routers/auth.py, routers/google_oauth.py).
            from config.quota_limits import FREE_LIFETIME_TOKEN_DISPLAY
            tokens     = 10**9 if is_founder else FREE_LIFETIME_TOKEN_DISPLAY
            # Iter 211 — capture github_id (immutable numeric ID).
            # `login` is the username and CAN change; `id` is forever.
            # Stored as the canonical dedupe key for future signups.
            gh_id_num = (info or {}).get("id")
            await db.dev_users.insert_one({
                "user_id":          user_id,
                "email":            user_mail,
                "name":             gh_login or user_mail.split("@")[0],
                "password":         None,            # OAuth-only user
                "auth_provider":    "github",
                "tier":             tier,
                "tokens_remaining": tokens,
                "is_admin":         is_admin,
                "is_unlimited":     is_admin,
                # Iter 212m-222 — CRITICAL: this path was silently
                # omitting created_at, so every GitHub-OAuth user was
                # invisible in the admin /users 24h/7d/30d windowed
                # filters (Mongo can't $gte on a missing field).
                # Explicit float epoch matches the writes in
                # /auth/signup and /auth/google/session.
                "created_at":       time.time(),
                # 2026-08-20 — same class of bug as the created_at fix
                # above, just for `email_verified`: it was never set,
                # so every GitHub-OAuth signup showed "email
                # unverified" forever (no way to fix it — OAuth users
                # never get our own verify email) and was silently
                # excluded from the First-50 promo. GitHub only
                # verifies when it actually hands us a real email
                # (`gh_email`) — the synthetic noreply fallback below
                # means GitHub hid it, so there's nothing to mark
                # verified in that case.
                "email_verified":   bool(gh_email),
                "github": {
                    "id":           gh_id_num,        # iter 211 — immutable
                    "access_token": token,
                    "login":        gh_login,
                    "name":         gh_name,          # iter 212m-218
                    "email":        gh_email or "",   # iter 212m-218
                    "avatar_url":   gh_avatar,
                    "connected_at": time.time(),
                },
                # Iter 390 — Developer-only default; see /signup handler.
                "track":              "developer",
                "track_updated_at":   time.time(),
            })

        jwt_token = create_token(user_id, user_mail, is_admin=is_admin)
        # 2026-09-28 MASTER TASK Part 5.2 — same audit-log gap as
        # google_oauth.py's callback: this signup/login path never
        # wrote a "login" event to admin_audit.
        try:
            from services.admin_audit_log import record_event
            await record_event(db, actor=user_mail, action="login", target=user_mail,
                                result="success", extra={"via": "github_oauth", "new_account": is_new_account})
        except Exception as e:
            logger.warning("[github-oauth] audit log write failed: %r", e)
        # 2026-08-01 — funnel `linked` event (terminal success for signup flow).
        await _funnel_track(
            "linked", source=funnel_source, session_id=funnel_session,
            user_id=user_id,
            meta={"flow": "signup", "new_account": is_new_account,
                  "gh_login": gh_login},
        )
        # Bounce the browser back to a tiny finish page that stashes
        # the token in localStorage and routes to /dashboard. Token
        # goes in the URL fragment (`#`) so it never hits server logs
        # or Referer headers.
        # Iter 212m-99 — use the origin captured at /connect time so
        # the JWT lands on the same domain the user started on
        # (auremcto.com vs aurem.dev vs preview pod).
        base = _safe_redirect_origin(state_origin)
        if not base:
            raise HTTPException(500, "APP_URL not configured")
        # 2026-11-11 — Fix 7: carry the validated return path through
        # to OAuthFinish.jsx, which now navigates there instead of
        # always hardcoding /dashboard. Percent-encoded since the
        # path could itself contain `&`/`=`/`?` which would otherwise
        # break the fragment's own `&`-delimited key=value parsing.
        finish_next = s.get("next")
        from urllib.parse import quote_plus as _qp_next
        return RedirectResponse(
            url=(
                f"{base}/oauth-finish"
                f"#token={jwt_token}"
                f"&login={gh_login}"
                # Iter 156 — `new=1` signals to OAuthFinish.jsx that
                # this redirect just minted a brand-new account, so
                # the page can fire the Google Ads signup conversion
                # exactly once (no double-fire for return logins).
                f"&new={'1' if is_new_account else '0'}"
                + (f"&next={_qp_next(finish_next)}" if finish_next else "")
            )
        )

    # ── Account-switch-then-install flow (Iter 2026-10-24) ────────────
    # Identity exchange above forced the browser's github.com session
    # onto whichever account the user just picked on the
    # `prompt=select_account` screen. Chain straight into the REAL
    # GitHub App install URL (same one `/github/app/install` would
    # have built) so `routers/github_app.py::install_callback` + the
    # existing `/github/app/installed` popup bridge finish the flow.
    # 2026-12-30: the verified GitHub identity/token IS persisted now
    # (same shape as the connect flow below). When the App is already
    # installed, GitHub drops callback state and the install never
    # links; /github/app/status discovery needs this token to ask
    # GitHub which existing installations the user can access.
    if flow == "app_install_switch":
        user_id = s.get("user_id") or mode_or_user
        if not user_id:
            raise HTTPException(400, "Invalid state")
        await db.dev_users.update_one(
            {"user_id": user_id},
            {"$set": {"github": {
                "id":           (info or {}).get("id"),
                "access_token": token,
                "login":        gh_login,
                "name":         gh_name,
                "email":        gh_email or "",
                "avatar_url":   gh_avatar,
                "connected_at": time.time(),
            }}},
        )
        gha_state = f"gha:{user_id}:{secrets.token_urlsafe(24)}"
        await db.oauth_states.insert_one({
            "state":       gha_state,
            "kind":        "github_app_install",
            "mode":        "github_app_install",
            "user_id":     user_id,
            "used":        False,
            "created_at":  datetime.now(timezone.utc),
            "expires_at":  datetime.now(timezone.utc).timestamp() + _GHA_STATE_TTL_SECONDS,
            "ts":          time.time(),
            "funnel_session": funnel_session,
        })
        await _funnel_track(
            "app_install_redirect", source="wizard_account_switch",
            session_id=funnel_session, user_id=user_id,
            meta={"state_prefix": "gha", "switched_to_gh_login": gh_login},
        )
        return RedirectResponse(url=_ga.install_url(state=gha_state), status_code=302)

    # ── Connect-existing-account flow (original behaviour) ────────────
    user_id = s.get("user_id") or mode_or_user
    if not user_id:
        raise HTTPException(400, "Invalid state")
    await db.dev_users.update_one(
        {"user_id": user_id},
        {"$set": {"github": {
            "access_token": token,
            "login":        gh_login,
            "name":         gh_name,          # iter 212m-218
            "email":        gh_email or "",   # iter 212m-218
            "avatar_url":   gh_avatar,
            "connected_at": time.time(),
        }}},
    )
    # 2026-08-01 — funnel `linked` event (terminal success for connect flow).
    await _funnel_track(
        "linked", source=funnel_source, session_id=funnel_session,
        user_id=user_id, meta={"flow": "connect", "gh_login": gh_login},
    )
    return RedirectResponse(
        url=_frontend_settings_url(f"github=connected&login={gh_login}",
                                    origin=state_origin)
    )


@router.get("/status")
async def status(authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        return {"ok": True, "connected": False}
    u = await db.dev_users.find_one(
        {"user_id": user["user_id"]}, {"_id": 0, "github": 1}
    )
    gh = (u or {}).get("github") or {}
    if not gh.get("access_token"):
        return {"ok": True, "connected": False}
    return {
        "ok": True,
        "connected": True,
        "login": gh.get("login"),
        "avatar_url": gh.get("avatar_url"),
        "connected_at": gh.get("connected_at"),
    }


@router.get("/repos")
async def repos(authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    db = get_db()
    if db is None:
        raise HTTPException(503, "Database not connected")
    u = await db.dev_users.find_one(
        {"user_id": user["user_id"]}, {"_id": 0, "github": 1}
    )
    token = ((u or {}).get("github") or {}).get("access_token")
    if not token:
        raise HTTPException(400, "GitHub not connected")
    try:
        data = await gh_repos(token)
    except httpx.HTTPStatusError as e:
        # 2026-09-09 — founder-reported production incident: a stale/
        # revoked OAuth token here previously raised an UNHANDLED
        # httpx.HTTPStatusError, propagating through the whole
        # FastAPI/Starlette stack as a raw 500 (full traceback logged
        # in prod) instead of a clean, actionable error. GitHub 401s
        # mean the token was revoked/expired — tell the client to
        # reconnect; anything else from GitHub's side is a clean 502.
        #
        # 2026-09-09b — CRITICAL follow-up (founder-reported): this was
        # first shipped as a plain `HTTPException(401, ...)`. The
        # frontend's GLOBAL axios interceptor (lib/api.js) treats ANY
        # 401 from ANY AUREM endpoint as "your AUREM session/JWT is
        # dead" — it wipes the shared localStorage token and hard-
        # navigates to /login. That 401 semantic is reserved for the
        # AUREM JWT itself; a revoked/expired GitHub OAuth token is an
        # unrelated, third-party credential problem and must NEVER
        # collide with it. Concretely: NewUserWizard calls this
        # endpoint automatically on mount for any account with a
        # stale legacy GitHub OAuth link — completely unprompted, the
        # instant the "Add repository" wizard opened — so that stale
        # link alone was enough to force-logout the ENTIRE browser
        # (every open tab shares the same localStorage) before the
        # user ever reached the "Continue with GitHub App" button.
        # 409 Conflict ("this specific external resource is in a bad
        # state") reports the same fact without colliding with the
        # app-wide 401-means-"log me out" contract.
        if e.response.status_code == 401:
            raise HTTPException(409, "Your GitHub connection expired — please reconnect.")
        raise HTTPException(502, "GitHub couldn't be reached right now. Please try again.")
    return {
        "ok": True,
        "repos": [
            {
                "name": r.get("name"),
                "full_name": r.get("full_name"),
                "private": r.get("private", False),
                "url": r.get("html_url"),
                "default_branch": r.get("default_branch", "main"),
                "updated_at": r.get("updated_at"),
            }
            for r in data
        ],
    }


@router.delete("/disconnect")
async def disconnect(authorization: Optional[str] = Header(None)) -> dict:
    user = await current_dev(authorization)
    db = get_db()
    if db is not None:
        await db.dev_users.update_one(
            {"user_id": user["user_id"]},
            {"$unset": {"github": ""}},
        )
    return {"ok": True}
