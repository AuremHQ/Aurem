"""
services/seo/kit_gate.py — Visibility Kit 2.0: the Apply gate (split from kit_engine.py).

P0-1 / B1+B4: may this user apply the Kit right now? Decision order
(first match wins): (1) the `kit_apply_enabled` flag is ON (admin
flipped it after a real PR->merge->Live proof); (2) the project has
a live URL and verify_kit_live() succeeds — the proof is recorded
in `kit_live_proofs`, this function NEVER flips the flag itself;
(3) founder tier or preview/dev with no live URL to check — enabled
by default; (4) otherwise disabled, with the same reason string the
router already returns.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable, Optional

from services.seo.kit_live import _live_url_of, verify_kit_live


async def kit_apply_enabled(
    db,
    *,
    user_id: str,
    tier: str | None = None,
    project: dict | None = None,
    http_get: Optional[Callable[[str], Any]] = None,
    check_live: bool = True,
) -> dict:
    """P0-1 / B1+B4: may this user apply the Kit right now?

    Decision order (first match wins):
      1. The `kit_apply_enabled` flag is ON (admin flipped it after a
         real PR->merge->Live proof) -> enabled. The flag is the
         manual override and still the only way to enable Apply for a
         user whose project has no live URL to verify against.
      2. The project has a live URL and verify_kit_live() succeeds ->
         enabled, and the proof is recorded in `kit_live_proofs` (an
         audit row — this function NEVER flips the flag itself; flipping
         a kill-switch from a request path would hide the proof step).
      3. No live URL to check, and the caller is founder tier or the
         environment is preview/dev -> enabled (default ON). The first
         apply IS the proof run for these; production without a live
         URL stays OFF.
      (Iter 434) Founder tier with a live URL that has no Kit marker yet
         is enabled too: the first apply IS the proof run. `check_live=False`
         (GET /state) skips the network fetch and honours a recorded proof.
      4. Otherwise -> disabled, with the same reason string the router
         already returns, so clients see no behaviour change.
    """
    from services.feature_flags import is_enabled as _flag_enabled

    env = os.getenv("ENVIRONMENT", os.getenv("APP_ENV", "production"))
    if tier is None and db is not None:
        # Iter 434 - callers need not look the tier up themselves; the
        # lookup lives here so a request blocked earlier never pays for it.
        try:
            from services.personal_track_quotas import get_user_tier
            tier = await get_user_tier(db, user_id)
        except Exception:                                    # noqa: BLE001
            tier = None
    is_founder = (tier or "").lower() == "founder"
    if await _flag_enabled("kit_apply_enabled", user_id=user_id, tier=tier):
        return {"enabled": True, "reason": "flag_on", "live_proof": None}
    if project is not None and _live_url_of(project) and not check_live:
        # Iter 434 - read-only callers (GET /state) must not do a network
        # fetch on every page load: honour a proof already on record.
        recorded = None
        if db is not None:
            try:
                recorded = await db.kit_live_proofs.find_one(
                    {"project_id": project.get("project_id")})
            except Exception:                                # noqa: BLE001
                recorded = None
        if recorded:
            return {"enabled": True, "reason": "recorded_live_proof",
                    "live_proof": None}
    elif project is not None and _live_url_of(project):
        proof = await verify_kit_live(project, http_get=http_get)
        if proof["live"]:
            if db is not None:
                try:
                    await db.kit_live_proofs.insert_one({
                        "project_id": project.get("project_id"),
                        "user_id": user_id,
                        "live_url": proof["live_url"],
                        "marker_found": proof["marker_found"],
                        "checked": proof["checked"],
                        "verified_at": time.time(),
                    })
                except Exception:                            # noqa: BLE001
                    pass  # proof recording is audit-only; never block Apply
            return {"enabled": True, "reason": "live_proof", "live_proof": proof}
        if is_founder:
            # Iter 434 - the first apply IS the proof run for the founder;
            # requiring a marker first made Apply impossible to start.
            return {"enabled": True, "reason": "founder_first_apply_is_proof",
                    "live_proof": proof}
        return {"enabled": False, "reason": "apply_not_proven_live",
                "live_proof": proof}
    if is_founder or env in ("preview", "development", "dev"):
        return {"enabled": True, "reason": "founder_or_preview_default",
                "live_proof": None}
    return {"enabled": False, "reason": "apply_not_proven_live",
            "live_proof": None}
