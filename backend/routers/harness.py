"""
routers/harness.py — Aurem Loop harness, Phase A.

Builds `POST /api/harness/verify` (external client contract — see
below) and `GET /api/harness/page-status` / `GET /api/harness/content`
/ `GET /api/harness/release-status` / `POST /api/harness/waitlist`
(public page-content + Phase B readiness delivery, 2026-11-10/11). No
billing, no telemetry ingestion, no cloud-run endpoint — those are
separate, later phases and are deliberately not touched here.

Mounted with a bare prefix (no internal APIRouter(prefix=...)) under
`app.include_router(harness_router, prefix="/api")` in main.py, same
pattern as the existing `/api/stripe/webhook` compat shim
(routers/stripe_webhook_compat.py) — so the final path is exactly
`/api/harness/verify`, matching the real, already-shipped harness
client's hardcoded URL (confirmed directly from
github.com/AuremHQ/aurem-loop, main branch, loop.py:160:
`VERIFY_URL_DEFAULT = "https://auremcto.com/api/harness/verify"`).
There is deliberately no `/aurem-dev` segment here — that would break
an external client we cannot change.

This endpoint is called by an unauthenticated external client (the
downloaded harness binary) — it has no Authorization header and no
JWT. Its own credential is the {bin, token} pair in the body, verified
by services.harness_auth. It must never require current_dev/JWT auth.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from cto_services.auth import current_dev
from cto_services.db import require_db
from services.feature_flags import is_enabled
from services.harness_auth import check_harness_token, verify_harness_identity
from services.harness_content_repo import fetch_harness_page_content
from services.harness_link import check_approval, record_approval
from services.harness_releases import get_latest_release, get_release_artifact_bytes
from services.rate_limiter import check_rate_limit_async, client_ip_from_request
from services.wsp_kit_stats import fetch_wsp_kit_live_stats

logger = logging.getLogger("aurem-dev.harness")

router = APIRouter()

_VERIFY_RATE_LIMIT_PER_MINUTE = 10
_LINK_STATUS_RATE_LIMIT_PER_MINUTE = 10
_LINK_APPROVE_RATE_LIMIT_PER_MINUTE = 10
# Nonces are URL-safe base64 (harness-minted, 24 random bytes):
# letters, digits, "-" and "_" only. Validated in the handler, not
# by pydantic, so an invalid nonce is a 400, not a 422.
_NONCE_RX = re.compile(r"^[A-Za-z0-9_-]+$")
_NONCE_MAX_LENGTH = 256
_EMAIL_RX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Same ceiling routers/support.py's public ticket form uses — generous
# for a real human, blocks scripted abuse of a zero-identity-proof form.
_WAITLIST_RATE_PER_IP_MIN = 5


class HarnessPageStatusResponse(BaseModel):
    harness_page_enabled: bool


# 2026-11-09 — public (no-auth) flag read, so the homepage's "Aurem
# Loop" promo section and the /harness page itself can both work for
# anonymous/signed-out visitors. Previously the ONLY place
# `harness_page_enabled` was exposed was the authenticated /auth/me
# response (routers/auth.py) — a signed-out visitor never calls that
# successfully, so pageFlags.js's `isHarnessPageEnabled()` silently
# stayed at its hardcoded default (false) for them regardless of the
# real admin-set flag value ("the pre-login flag gap"). This reads
# the SAME services.feature_flags "harness_page" doc `/auth/me` does
# — single source of truth, no second flag system to drift out of
# sync. `is_enabled()` with no user_id is already safe/correct for an
# anonymous caller (see services/feature_flags.py's own anonymous-
# canary-bucket handling) and has its own 60s process-local cache, so
# this adds no extra Mongo load under traffic.
@router.get("/harness/page-status", response_model=HarnessPageStatusResponse)
async def harness_page_status() -> HarnessPageStatusResponse:
    enabled = await is_enabled("harness_page")
    return HarnessPageStatusResponse(harness_page_enabled=enabled)


# 2026-11-10 — Phase A page content. Public (no-auth), same visibility
# pattern as page-status above: this does NOT itself check the
# harness_page flag (the caller — HarnessPage.jsx / seo-prerender.mjs
# — already gates the fetch on page-status being true first), so this
# stays a dumb, cheap content+stats read with no flag-logic duplicated
# here. `content` is fetched from the private AuremHQ/aurem-loop repo
# (services/harness_content_repo.py); `live_stats` overlays real-time
# stars/forks for the wsp-kit repo (services/wsp_kit_stats.py) — the
# two are intentionally separate fetches/caches so a GitHub outage on
# one never blocks the other.
@router.get("/harness/content")
async def harness_content() -> dict:
    content, live_stats = await asyncio.gather(
        fetch_harness_page_content(), fetch_wsp_kit_live_stats(),
    )
    return {"content": content, "live_stats": live_stats}


# 2026-11-10 — Phase B readiness check. Public (no-auth): version,
# artifact_sha256, changelog, mandatory, size_bytes and published_at
# are not secrets, and exposing them lets the website show "Download
# available" state WITHOUT a login. This is the one and only switch
# between Phase A ("not available yet" banner + waitlist) and Phase B
# (real download section) on the frontend — there is no separate
# feature flag for it. D1 (hosting a real package) is not approved as
# of this writing (see routers/admin_harness.py's own docstring), so
# get_latest_release() correctly returns None and `available` stays
# false until an admin explicitly publishes a real release. This
# endpoint itself never returns artifact bytes — two separate routes
# do: POST /aurem-dev/harness/download (routers/harness_downloads.py,
# login required, per-user identity.json injected into the zip) for
# the website's own download button, and GET /harness/download-public
# below (no login, no identity injection) for the one-line installer
# script — a deliberate, acknowledged trade-off documented in the
# installer script's own header comment, not an oversight.
_RELEASE_PLATFORM = "windows"


@router.get("/harness/release-status")
async def harness_release_status() -> dict:
    db = require_db()
    release = await get_latest_release(db, platform=_RELEASE_PLATFORM)
    if not release:
        return {"available": False}
    return {
        "available": True,
        "version": release["version"],
        "platform": release["platform"],
        "sha256": release["artifact_sha256"],
        "changelog": release.get("changelog") or [],
        "mandatory": release.get("mandatory", False),
        "size_bytes": release.get("size_bytes"),
        # sha256 / size_bytes describe the stored base artifact. The
        # signed-in zip is personalized per installation (identity.json
        # injected), so the file a user actually downloads has a
        # different size and SHA-256; its hash and size are returned
        # with that download in its X-Aurem-Package-SHA256 /
        # X-Aurem-Package-Size-Bytes response headers. The attached
        # .exe, by contrast, is served verbatim and matches exe_sha256.
        "zip_download_personalized": True,
        "base_package_sha256": release["artifact_sha256"],
        "base_package_size_bytes": release.get("size_bytes"),
        "published_at": release.get("published_at"),
        "exe_available": bool(release.get("exe_sha256")),
        "exe_sha256": release.get("exe_sha256"),
        "exe_size_bytes": release.get("exe_size_bytes"),
    }


_INSTALLER_DOWNLOAD_RATE_PER_MINUTE = 5


# 2026-11-17 — the one-line PowerShell installer
# (frontend/public/install-aurem-loop.ps1) runs as `irm ... | iex`
# with no Authorization header by design (a public one-liner can't
# carry a secret), so it can't call the authenticated
# /aurem-dev/harness/download route. This serves the SAME base
# artifact bytes get_latest_release() already points at — no
# identity.json injection (there's no per-user identity for an
# anonymous caller; the harness runs in free/no-identity mode, same
# as a /harness/verify call with no bin/token). `{version}` in the
# path must match the ACTUALLY-latest published release — this never
# serves an older, possibly-superseded version just because the
# caller's URL asked for one, so a stale pinned installer script
# fails closed (404) instead of silently re-installing an old build.
@router.get("/harness/download-public/{version}")
async def harness_download_public(version: str, request: Request) -> Response:
    client_ip = client_ip_from_request(request)
    if not await check_rate_limit_async(
        f"harness_download_public:{client_ip}", _INSTALLER_DOWNLOAD_RATE_PER_MINUTE,
    ):
        raise HTTPException(429, "Too many download attempts, try again shortly")

    db = require_db()
    release = await get_latest_release(db, platform=_RELEASE_PLATFORM)
    if not release or release["version"] != version:
        raise HTTPException(404, "No matching published release")

    artifact_bytes = await get_release_artifact_bytes(db, release_id=release["release_id"])
    if not artifact_bytes:
        logger.error(
            "harness_download_public: release %s has no stored artifact",
            release["release_id"],
        )
        raise HTTPException(503, "Release artifact temporarily unavailable")

    filename = f"aurem-loop-{release['version']}.zip"
    return Response(
        content=artifact_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Aurem-Package-SHA256": release["artifact_sha256"],
        },
    )


class HarnessWaitlistRequest(BaseModel):
    email: str = Field(..., max_length=254)


# 2026-11-11 — real on-page waitlist (Fix 2). Previously "Join the
# waitlist" was a mailto-only link — did nothing in a browser with no
# mail client configured, which is most browsers in a sandboxed/clean
# test environment. Public, no-auth, per-IP rate-limited exactly like
# routers/support.py's `/tickets/public` (same zero-identity-proof
# shape). Upserts on email so a visitor double-clicking submit, or
# re-joining later, never creates duplicate rows — `joined_at` is
# left untouched on a repeat submit (first-join date is what matters
# for the eventual "email the waitlist when download goes live" step).
@router.post("/harness/waitlist")
async def harness_waitlist_join(body: HarnessWaitlistRequest, request: Request) -> dict:
    email = (body.email or "").strip().lower()
    if not email or not _EMAIL_RX.match(email):
        raise HTTPException(400, "Please enter a valid email address.")

    client_ip = client_ip_from_request(request)
    if not await check_rate_limit_async(
        f"harness-waitlist-ip:{client_ip}", _WAITLIST_RATE_PER_IP_MIN,
    ):
        raise HTTPException(429, "Too many requests from this network. Try again in a minute.")

    db = require_db()
    await db.harness_waitlist.update_one(
        {"email": email},
        {
            "$setOnInsert": {"email": email, "joined_at": time.time(), "source": "harness_page"},
            "$set": {"last_submitted_at": time.time()},
        },
        upsert=True,
    )
    return {"ok": True}


class HarnessVerifyRequest(BaseModel):
    bin: str = Field(..., min_length=1, max_length=256)
    token: str = Field(..., min_length=1, max_length=512)
    harness_version: str = Field("", max_length=64)


class HarnessVerifyResponse(BaseModel):
    subscriber: bool
    plan: str | None = None


@router.post("/harness/verify", response_model=HarnessVerifyResponse)
async def harness_verify(body: HarnessVerifyRequest) -> HarnessVerifyResponse:
    """One hidden POST from the harness on every start: {bin, token,
    harness_version} -> {subscriber, plan}. harness_version is
    informational only — never used to refuse an older client here.

    Rate-limited per bin, not globally, so one noisy installation
    cannot 429 every other user."""
    allowed = await check_rate_limit_async(
        f"harness_verify:{body.bin}", _VERIFY_RATE_LIMIT_PER_MINUTE,
    )
    if not allowed:
        raise HTTPException(429, "Too many verify attempts, try again shortly")

    db = require_db()
    result = await verify_harness_identity(db, bin=body.bin, token=body.token)
    return HarnessVerifyResponse(**result)


class HarnessLinkStatusRequest(BaseModel):
    bin: str = Field(..., min_length=1, max_length=256)
    token: str = Field(..., min_length=1, max_length=512)
    nonce: str | None = Field(None, max_length=256)


class HarnessLinkStatusResponse(BaseModel):
    approved: bool


class HarnessLinkApproveRequest(BaseModel):
    # Deliberately no pydantic length/pattern constraint: nonce
    # validation lives in the handler so an invalid nonce is a 400.
    nonce: str


class HarnessLinkApproveResponse(BaseModel):
    ok: bool


# 2026-12-03 — "Sign in with ORA" link-status (server-to-server).
# Called by the harness binary, which has no JWT — its credential is
# the same {bin, token} pair /verify uses, checked by
# check_harness_token (any valid identity, free or paid). Invalid
# identity -> 401, which the harness treats as "not-approved" with
# no oracle. With a nonce, only that nonce's approval counts;
# without one, ANY unexpired approval for the user counts (the
# harness's poll flow). Never logs the token or the raw nonce.
@router.post("/harness/link-status", response_model=HarnessLinkStatusResponse)
async def harness_link_status(body: HarnessLinkStatusRequest) -> HarnessLinkStatusResponse:
    allowed = await check_rate_limit_async(
        f"harness_link_status:{body.bin}", _LINK_STATUS_RATE_LIMIT_PER_MINUTE,
    )
    if not allowed:
        raise HTTPException(429, "Too many link-status attempts, try again shortly")

    db = require_db()
    if not await check_harness_token(db, bin=body.bin, token=body.token):
        raise HTTPException(401, "Invalid harness identity")

    approved = await check_approval(db, user_id=body.bin, nonce=body.nonce)
    return HarnessLinkStatusResponse(approved=approved)


# 2026-12-03 — "Sign in with ORA" link-approve (browser user).
# The signed-in user clicks "Connect this PC" on /harness; the
# frontend then redirects to the harness's loopback return URL.
# JWT via current_dev (same pattern as harness_downloads.py) — the
# user proves account ownership, the nonce ties the approval to the
# harness that minted it. Nonce: non-empty, max 256 chars, URL-safe
# base64 chars only, else 400. Upsert is idempotent: re-approving
# the same nonce refreshes the 10-minute expiry, never duplicates.
# Rate-limited per user. Never logs the raw nonce.
@router.post("/harness/link-approve", response_model=HarnessLinkApproveResponse)
async def harness_link_approve(
    body: HarnessLinkApproveRequest,
    authorization: str | None = Header(None),
) -> HarnessLinkApproveResponse:
    user = await current_dev(authorization)
    user_id = user["user_id"]

    nonce = body.nonce or ""
    if (
        not nonce
        or len(nonce) > _NONCE_MAX_LENGTH
        or not _NONCE_RX.match(nonce)
    ):
        raise HTTPException(400, "Invalid nonce")

    if not await check_rate_limit_async(
        f"harness_link_approve:{user_id}", _LINK_APPROVE_RATE_LIMIT_PER_MINUTE,
    ):
        raise HTTPException(429, "Too many link-approve attempts, try again shortly")

    db = require_db()
    await record_approval(db, user_id=user_id, nonce=nonce)
    return HarnessLinkApproveResponse(ok=True)
