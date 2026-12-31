"""
services/loop_safety.py — Iter 212m-115

Five production-safety primitives shared by Loop Mode + Finding Fix:

  1. validate_github_token()      — PAT pre-flight (fail-fast at start)
  2. acquire_loop_lock()          — concurrent-loop refusal per project
  3. release_loop_lock()          — clean up when loop terminates
  4. record_loop_failure()        — circuit-breaker counter
  5. is_loop_circuit_open()       — refuse-start when 3+ fails in 15 min
  6. github_request_with_retry()  — rate-limit-aware HTTP wrapper

Per-collection compound indexes ensure cross-project isolation:
  loop_locks         { project_id, user_id, loop_id, acquired_at }
                     unique index on (project_id, user_id) — at most ONE
                     active loop per project per user.
  loop_failures      { project_id, user_id, occurred_at, reason }
                     window-scan index.

Branch-per-fix (#5 of the founder's safety asks) lives in
services/github_api_writer.commit_files() via the new `target_branch`
parameter + the new commit_to_aurem_branch() helper.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

import httpx

from services.project_versions import record_version_on_merge

logger = logging.getLogger("aurem-dev.loop_safety")


# ─── 1 & 6. PAT pre-flight + rate-limit-aware GitHub HTTP ─────────────
async def validate_github_token(
    owner: str, repo: str, token: str,
) -> tuple[bool, Optional[str]]:
    """Hit GET /repos/{owner}/{repo} with the App installation token. Returns
    (ok, error_code). Fails-fast in <2 s instead of letting the loop
    crash at SHIP after Plan+Execute+Verify+Scan have spent tokens."""
    if not (owner and repo and token):
        return False, "missing_args"
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-loop-preflight",
    }
    try:
        # 2026-09-12 — root-cause fix: this preflight was a single-shot
        # call with zero retry, so ANY transient blip during Plan
        # immediately failed the whole loop run as "network_error"
        # (surfaced to the user as "GitHub is unreachable right now").
        # One quick retry (≤~1s added, well within the "fail fast in
        # <2s" budget this function documents) lets a single dropped
        # packet self-heal instead of aborting the run.
        from services.retry_guard import call_with_retry
        async def _preflight():
            async with httpx.AsyncClient(timeout=8.0) as cx:
                return await cx.get(f"https://api.github.com/repos/{owner}/{repo}",
                                    headers=headers)
        r = await call_with_retry(
            "github", _preflight,
            max_retries=1, base_delay=0.2, max_delay=1.0,
            retry_on=(httpx.TimeoutException, httpx.NetworkError),
        )
        if r.status_code == 200:
            return True, None
        if r.status_code == 401:
            return False, "github_rejected_401"
        if r.status_code == 403:
            # Could be rate-limited OR scope-missing.
            remaining = r.headers.get("x-ratelimit-remaining")
            if remaining == "0":
                return False, "github_rate_limited"
            return False, "github_rejected_403"
        if r.status_code == 404:
            return False, "repo_not_found_or_no_access"
        return False, f"github_status_{r.status_code}"
    except (httpx.TimeoutException, httpx.NetworkError) as e:
        logger.warning("GitHub preflight network err: %r", e)
        return False, "network_error"
    except Exception as e:                                # noqa: BLE001
        from services.retry_guard import BreakerOpenError
        if isinstance(e, BreakerOpenError):
            return False, "network_error"
        logger.exception("GitHub preflight unexpected err")
        return False, f"unexpected: {e}"


async def github_request_with_retry(
    method: str, url: str, *, headers: dict, json: Optional[dict] = None,
    params: Optional[dict] = None, max_retries: int = 2, timeout: float = 15.0,
) -> httpx.Response:
    """Wraps an httpx request with rate-limit-aware retry. If GitHub
    responds with 403 + x-ratelimit-remaining=0, we sleep until the
    `x-ratelimit-reset` epoch (capped at 30 s) and try once more. On
    a 5xx we exponential-backoff 2 s then 4 s."""
    # Iter 360 · Guard 17 — GitHub breaker: fast-fail when OPEN, record
    # 5xx/network outcomes (rate limits are NOT dependency failures).
    from services.retry_guard import get_breaker, BreakerOpenError
    br = get_breaker("github")
    if not br.allow():
        raise BreakerOpenError("github", br.retry_after_s())
    last_resp: Optional[httpx.Response] = None
    for attempt in range(max_retries + 1):
        try:
            async with httpx.AsyncClient(timeout=timeout) as cx:
                r = await cx.request(method, url, headers=headers,
                                     json=json, params=params)
        except (httpx.TimeoutException, httpx.NetworkError) as e:
            br.record_failure(repr(e))
            raise
        last_resp = r
        if r.status_code < 400:
            br.record_success()
            return r
        # Rate limit handling.
        if r.status_code == 403 and r.headers.get("x-ratelimit-remaining") == "0":
            if attempt >= max_retries:
                return r
            reset = int(r.headers.get("x-ratelimit-reset") or 0)
            wait = max(0, min(30, reset - int(time.time())))
            logger.warning("GH rate limited — sleeping %ds (attempt %d/%d)",
                           wait, attempt + 1, max_retries + 1)
            await asyncio.sleep(wait + 1)
            continue
        # Iter 212m-179 — SECONDARY (burst) limit: 403/429 arrives with a
        # Retry-After header while x-ratelimit-remaining is still > 0.
        # Honour the server-provided wait (capped) instead of failing.
        _ra = r.headers.get("retry-after")
        if r.status_code in (403, 429) and _ra and _ra.isdigit() \
                and attempt < max_retries:
            wait = min(60, int(_ra))
            logger.warning("GH SECONDARY limit — sleeping %ds "
                           "(attempt %d/%d)", wait, attempt + 1,
                           max_retries + 1)
            await asyncio.sleep(wait + 1)
            continue
        # 5xx — backoff retry.
        if 500 <= r.status_code < 600 and attempt < max_retries:
            backoff = 2 ** (attempt + 1)
            logger.warning("GH %d — backing off %ds (attempt %d/%d)",
                           r.status_code, backoff, attempt + 1, max_retries + 1)
            await asyncio.sleep(backoff)
            continue
        # Non-retryable.
        if r.status_code >= 500:
            br.record_failure(f"github_status_{r.status_code}")
        return r
    if last_resp is not None and last_resp.status_code >= 500:
        br.record_failure(f"github_status_{last_resp.status_code}")
    return last_resp  # type: ignore[return-value]


def _age_seconds(value, now_dt: datetime) -> float:
    """Age of a TTL timestamp field in seconds. Handles both the fixed
    BSON-Date type and legacy `time.time()` float rows written before
    the 2026-08-27 TTL fix, so in-flight/old rows don't crash this
    comparison during the rollout window. Also normalizes Mongo's
    naive-UTC datetime read-back (driver default `tz_aware=False`)
    against our tz-aware `now_dt`."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return now_dt.timestamp() - value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return (now_dt - value).total_seconds()


# ─── 2 & 3. Concurrent-loop lock ─────────────────────────────────────
async def acquire_loop_lock(
    db, project_id: str, user_id: str, loop_id: str,
) -> tuple[bool, Optional[dict]]:
    """Try to take the {project_id, user_id} lock for this loop_id.
    Returns (True, None) on success. Returns (False, existing_lock)
    if another loop_id already owns the lock.

    Stale locks (>15 min old) are forcibly released — covers the case
    where a backend process crashed without releasing.
    """
    if db is None:
        return True, None
    now_dt = datetime.now(timezone.utc)
    STALE_S = 15 * 60
    # 2026-08-26 — grace period for the "ghost sweep" below. A lock is
    # written synchronously by this function, but its matching
    # loop_sessions doc is only persisted later, inside the engine's
    # (async, fire-and-forget) `_do_plan()`. A crash/restart in that
    # narrow window leaves a lock with NO session doc at all — the
    # existing ghost-sweep only handled a session that reached a
    # *terminal* state, not "never created". 2 min is comfortably
    # longer than that window ever legitimately takes.
    NO_SESSION_GRACE_S = 120
    # 2026-08-27 — TTL fix: `acquired_at` is now a real BSON Date (was
    # `time.time()` float, which the `loop_locks.acquired_at` TTL index
    # can never expire — MongoDB's TTL monitor only acts on Date/Date[]
    # fields). Query below uses a datetime cutoff to match.
    try:
        await db.loop_locks.delete_many({
            "project_id": project_id,
            "user_id":    user_id,
            "acquired_at": {"$lt": now_dt - timedelta(seconds=STALE_S)},
        })
    except Exception as e:                                # noqa: BLE001
        logger.debug("loop_lock stale sweep failed: %r", e)
    # Iter 212m-145 — also sweep locks whose `loop_id` points to a
    # loop that has ALREADY terminated in loop_sessions. This handles
    # the worker-crash / cancel-fallback scenario where the engine
    # never got a chance to call release_loop_lock — instead of making
    # the user wait 15 min for stale_s, we detect the ghost lock and
    # free the project immediately.
    try:
        existing = await db.loop_locks.find_one(
            {"project_id": project_id, "user_id": user_id},
            {"_id": 0},
        )
        if existing and existing.get("loop_id"):
            sess = await db.loop_sessions.find_one(
                {"loop_id": existing["loop_id"]},
                {"_id": 0, "state": 1},
            )
            if sess and (sess.get("state") or "") in (
                # 2026-08-27 · I1 fix — "expired" was missing here, so
                # a loop that timed out via the 60s awaiting-confirm
                # sweep wasn't recognized as terminal by THIS immediate
                # ghost-sweep (it still self-healed after STALE_S=15min,
                # but not promptly). Belt-and-suspenders alongside the
                # loop_engine.py sweep fix above.
                "aborted", "failed", "completed", "expired",
            ):
                await db.loop_locks.delete_one(
                    {"project_id": project_id, "user_id": user_id,
                     "loop_id": existing["loop_id"]},
                )
                logger.info(
                    "[loop_safety] swept ghost lock for terminated "
                    "loop %s (state=%s)",
                    existing["loop_id"], sess.get("state"),
                )
            elif (sess is None
                  and _age_seconds(existing.get("acquired_at"), now_dt)
                      > NO_SESSION_GRACE_S):
                # The engine never got far enough to persist a session
                # doc at all (crash/restart right after lock acquire) —
                # same "abandoned lock" outcome, just never caught by
                # the state check above.
                await db.loop_locks.delete_one(
                    {"project_id": project_id, "user_id": user_id,
                     "loop_id": existing["loop_id"]},
                )
                logger.info(
                    "[loop_safety] swept ghost lock for loop %s — no "
                    "loop_sessions doc ever created (acquired %.0fs ago)",
                    existing["loop_id"],
                    _age_seconds(existing.get("acquired_at"), now_dt),
                )
    except Exception as e:                                # noqa: BLE001
        logger.debug("loop_lock ghost sweep failed: %r", e)
    try:
        await db.loop_locks.insert_one({
            "project_id":  project_id,
            "user_id":     user_id,
            "loop_id":     loop_id,
            "acquired_at": now_dt,
        })
        return True, None
    except Exception:
        existing = await db.loop_locks.find_one(
            {"project_id": project_id, "user_id": user_id},
            {"_id": 0},
        )
        return False, existing


async def release_loop_lock(
    db, project_id: str, user_id: str, loop_id: str,
) -> None:
    if db is None:
        return
    try:
        await db.loop_locks.delete_one({
            "project_id": project_id,
            "user_id":    user_id,
            "loop_id":    loop_id,
        })
    except Exception as e:                                # noqa: BLE001
        logger.warning("loop_lock release failed: %r", e)


async def ensure_loop_lock_index(db) -> None:
    """Create the unique compound index. Idempotent. Called once on
    backend boot."""
    if db is None:
        return
    try:
        await db.loop_locks.create_index(
            [("project_id", 1), ("user_id", 1)],
            unique=True, name="uq_active_loop_per_project_user",
        )
    except Exception as e:                                # noqa: BLE001
        logger.warning("loop_lock index create failed: %r", e)


# ─── 4 & 5. Circuit breaker (3 fails / 15 min) ────────────────────────
FAIL_WINDOW_S = 15 * 60
FAIL_THRESHOLD = 3


async def record_loop_failure(
    db, project_id: str, user_id: str, phase: str, reason: str,
) -> None:
    if db is None:
        return
    try:
        await db.loop_failures.insert_one({
            "project_id":  project_id,
            "user_id":     user_id,
            "phase":       phase,
            "reason":      (reason or "")[:500],
            # 2026-08-27 — TTL fix: real BSON Date (was `time.time()`
            # float — the `loop_failures.occurred_at` TTL index never
            # expired those rows).
            "occurred_at": datetime.now(timezone.utc),
        })
    except Exception as e:                                # noqa: BLE001
        logger.warning("loop_failures insert failed: %r", e)


async def is_loop_circuit_open(
    db, project_id: str, user_id: str,
) -> tuple[bool, int, Optional[int]]:
    """Returns (circuit_open, recent_fail_count, retry_after_seconds).
    Circuit is OPEN (refuse new starts) when >=FAIL_THRESHOLD failures
    happened in the last FAIL_WINDOW_S seconds."""
    if db is None:
        return False, 0, None
    now_dt = datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(seconds=FAIL_WINDOW_S)
    try:
        recent = await db.loop_failures.find({
            "project_id":  project_id,
            "user_id":     user_id,
            "occurred_at": {"$gte": cutoff},
        }, {"_id": 0, "occurred_at": 1}).to_list(length=FAIL_THRESHOLD + 5)
    except Exception as e:                                # noqa: BLE001
        logger.warning("loop_failures query failed: %r", e)
        return False, 0, None
    count = len(recent)
    if count >= FAIL_THRESHOLD:
        oldest = min(_age_seconds(r["occurred_at"], now_dt) for r in recent)
        retry_after = max(1, int(FAIL_WINDOW_S - oldest))
        return True, count, retry_after
    return False, count, None


# ─── Branch-per-fix utilities ────────────────────────────────────────
def aurem_branch_name(kind: str, identifier: str) -> str:
    """TRULY deterministic branch name — same (kind, identifier) in ⇒
    same branch name out, every time, no exceptions.

    2026-09-17 fix (Bug 1 — runaway duplicate PRs, 389 open on one
    connected repo). This used to append `int(time.time())`, so the
    docstring claimed "deterministic" but every run of the SAME fix
    (same rule_id, same file) minted a BRAND NEW branch name, which
    meant a brand new PR every time instead of updating the existing
    one — with no reaper, they never stopped accumulating. Removing
    the timestamp is the root fix: `create_or_reuse_branch()` already
    handles "branch already exists" as a safe no-op (422 → ok), so a
    second run of the identical fix now pushes a new commit onto the
    SAME branch/PR instead of forking a new one. Callers that need
    per-file uniqueness (e.g. `finding_fix_applier`) must fold the
    file path into `identifier` themselves — this function only
    guarantees "same identifier ⇒ same name", it doesn't invent
    uniqueness on its own.
    Examples:
      aurem_branch_name("fix", "secret_aws") → "aurem/fix-secret_aws"
      aurem_branch_name("loop", "abc12345")  → "aurem/loop-abc12345"
    """
    import re
    safe = re.sub(r"[^a-zA-Z0-9_-]", "-", identifier or "x")[:40].strip("-") or "x"
    return f"aurem/{kind}-{safe}"


async def find_open_pr_for_branch(
    *, owner: str, repo: str, head_branch: str, token: str,
) -> Optional[dict]:
    """Look up the open PR (if any) whose head is `head_branch`.
    Returns the raw GitHub PR dict, or None if there isn't one (or
    the lookup failed — a lookup failure must never be confused with
    "confirmed no PR exists", so callers should treat None as "fall
    back to creating one" either way, same as before this existed)."""
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-pr-helper",
    }
    try:
        r = await github_request_with_retry(
            "GET", f"https://api.github.com/repos/{owner}/{repo}/pulls",
            headers=headers,
            params={"state": "open", "head": f"{owner}:{head_branch}"},
        )
        if r.status_code == 200:
            prs = r.json() or []
            return prs[0] if prs else None
        logger.warning(
            "find_open_pr_for_branch(%s/%s head=%s) HTTP %s",
            owner, repo, head_branch, r.status_code,
        )
    except Exception as e:                                   # noqa: BLE001
        logger.warning("find_open_pr_for_branch failed: %r", e)
    return None


async def add_pr_comment(
    *, owner: str, repo: str, pr_number: int, body: str, token: str,
) -> tuple[bool, Optional[str]]:
    """Post a comment on a PR/issue. Best-effort — a comment failure
    must never block a fix that already landed a real commit."""
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-pr-helper",
    }
    r = await github_request_with_retry(
        "POST",
        f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_number}/comments",
        headers=headers, json={"body": body[:65000]},
    )
    if r.status_code in (200, 201):
        return True, None
    return False, f"comment_status_{r.status_code}"


async def create_or_reuse_branch(
    *, owner: str, repo: str, base_branch: str, new_branch: str, token: str,
) -> tuple[bool, Optional[str]]:
    """Create `new_branch` off the tip of `base_branch`. Returns
    (ok, error). If the branch already exists (e.g. retry), returns
    (True, None) — caller can safely push to it."""
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-branch-helper",
    }
    base_url = f"https://api.github.com/repos/{owner}/{repo}"
    # Resolve base SHA.
    r = await github_request_with_retry(
        "GET", f"{base_url}/git/refs/heads/{base_branch}", headers=headers,
    )
    if r.status_code != 200:
        return False, f"base_ref_status_{r.status_code}"
    base_sha = (r.json() or {}).get("object", {}).get("sha")
    if not base_sha:
        return False, "base_sha_missing"
    # Create the new ref.
    r2 = await github_request_with_retry(
        "POST", f"{base_url}/git/refs", headers=headers,
        json={"ref": f"refs/heads/{new_branch}", "sha": base_sha},
    )
    if r2.status_code in (200, 201):
        return True, None
    if r2.status_code == 422:                              # already exists
        return True, None
    return False, f"create_branch_status_{r2.status_code}"


async def open_draft_pr(
    *, owner: str, repo: str, head_branch: str, base_branch: str,
    title: str, body: str, token: str,
) -> tuple[Optional[str], Optional[str]]:
    """Open a draft PR head → base. Returns (html_url, error)."""
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-pr-helper",
    }
    r = await github_request_with_retry(
        "POST", f"https://api.github.com/repos/{owner}/{repo}/pulls",
        headers=headers,
        json={"title": title[:255], "body": body[:65000],
              "head":  head_branch,  "base":  base_branch,
              "draft": True},
    )
    if r.status_code in (200, 201):
        return (r.json() or {}).get("html_url"), None
    return None, f"pr_status_{r.status_code}"


async def open_or_reuse_pr(
    *, owner: str, repo: str, head_branch: str, base_branch: str,
    title: str, body: str, token: str,
    update_comment: Optional[str] = None,
) -> dict:
    """2026-09-18 fix (Bug 1 round 2) — THE one place every PR-opening
    call site in this codebase must go through from now on. The
    original round-1 fix (deterministic `aurem_branch_name` +
    "look before you create") only landed inside
    `finding_fix_applier.py` itself — nothing stopped a 2nd, 3rd, 4th
    call site (`loop_engine.py` ship-via-PR, `services/seo/visibility_apply.py
    apply.py`, `services/visual_bugfix_pr.py`) from independently
    calling `open_draft_pr()` with no reuse check at all, which is
    exactly how the 371 real duplicate PRs (confirmed: "Visibility
    Kit x5" traced to `seo/visibility_apply.py`'s branch name including a
    live timestamp) kept accumulating even after round 1 shipped.
    Centralizing here means a FUTURE 5th call site gets the dedup
    behaviour for free instead of needing its own copy-pasted guard
    that's one missed review away from being forgotten again.

    Looks for an existing OPEN PR on `head_branch` first; if found,
    reuses it as-is (never re-titles/re-bodies someone's existing PR)
    and optionally posts `update_comment` so the new commit doesn't
    land silently. Only calls `open_draft_pr` when no open PR exists.

    Returns {"ok", "pr_url", "pr_number", "reused", "error"}. Never
    raises — a PR-open/reuse failure must never lose an
    already-landed commit, callers should treat `ok=False` as
    "commit succeeded, PR step soft-failed" same as before this
    existed.
    """
    try:
        existing = await find_open_pr_for_branch(
            owner=owner, repo=repo, head_branch=head_branch, token=token,
        )
    except Exception as e:                                # noqa: BLE001
        logger.warning("open_or_reuse_pr: existing-PR lookup failed: %r", e)
        existing = None
    if existing:
        pr_number = existing.get("number")
        if update_comment:
            ok_comment, comment_err = await add_pr_comment(
                owner=owner, repo=repo, pr_number=pr_number,
                body=update_comment, token=token,
            )
            if not ok_comment:
                logger.warning(
                    "open_or_reuse_pr: update comment soft-failed on "
                    "existing PR #%s: %s", pr_number, comment_err,
                )
        return {
            "ok": True, "pr_url": existing.get("html_url"),
            "pr_number": pr_number, "reused": True, "error": None,
        }
    pr_url, pr_err = await open_draft_pr(
        owner=owner, repo=repo, head_branch=head_branch,
        base_branch=base_branch, title=title, body=body, token=token,
    )
    if not pr_url:
        return {
            "ok": False, "pr_url": None, "pr_number": None,
            "reused": False, "error": pr_err,
        }
    pr_number = (
        int(pr_url.rsplit("/", 1)[-1]) if "/pull/" in pr_url else None
    )
    return {
        "ok": True, "pr_url": pr_url, "pr_number": pr_number,
        "reused": False, "error": None,
    }


# ─── Overnight T7 (Wave 2 · ship-via-PR) — additional primitives ───
# Everything below is NEW (2026-08-28), additive only. Existing
# `aurem/fix-*` branches (finding_fix_applier) and the `aurem_branch_name()`
# helper above are UNTOUCHED — ship-via-PR uses its own namespace,
# `auremcto/ship-{slug}`, so the two systems can never collide.

SHIP_BRANCH_PREFIX = "auremcto/"


def ship_branch_name(slug: str) -> str:
    """TRULY deterministic ship-PR branch name — same `slug` in ⇒
    same branch name out, every time. Always under the `auremcto/`
    namespace so delete_ship_branch()'s guard applies.

    2026-09-18 fix (Bug 1 round 2 — 371 duplicate PRs, real repo).
    This used to append `int(time.time())`, so the docstring claimed
    "deterministic" while every call — even with the IDENTICAL
    `slug` — minted a brand-new branch name. Combined with the two
    call sites that keyed `slug` on something that's ALSO always
    unique per call (`loop_engine.py` passed `self.loop_id`;
    `visibility/apply.py` passed a date-stamped string), this is the
    confirmed root cause of the reported "Visibility Kit x5" and
    Loop-Mode ship-via-PR duplicate PRs — `create_or_reuse_branch`'s
    existing "branch already exists → ok, no-op" behaviour never got
    a chance to fire, because no two calls ever produced the same
    branch name to begin with. Callers must now pass a slug that's
    STABLE across repeated runs of "the same ongoing piece of work"
    (e.g. `project_id`, not a fresh loop/run id) — see
    `open_or_reuse_pr()` below, which is the other half of this fix.
    """
    import re
    safe = re.sub(r"[^a-zA-Z0-9_-]", "-", slug or "x")[:40].strip("-") or "x"
    return f"{SHIP_BRANCH_PREFIX}ship-{safe}"


async def resolve_ship_read_branch(
    *, owner: str, repo: str, base_branch: str, project_id: str,
    token: str, ship_via_pr: bool,
) -> str:
    """Branch EXECUTE must read current file state from.

    2026-12-31 SPG live: ship landed on the project's deterministic
    ship branch with an open PR, but the next loop read `main`, so a
    cleanup task could not see (or patch) its own shipped state.
    When ship-via-PR is on and that branch has an open PR, read from
    it; otherwise the base branch. Lookup failure falls back to base
    (never guess a branch state)."""
    if not ship_via_pr or not project_id:
        return base_branch
    ship_branch = ship_branch_name(project_id)
    try:
        pr = await find_open_pr_for_branch(
            owner=owner, repo=repo, head_branch=ship_branch, token=token)
    except Exception:  # noqa: BLE001
        return base_branch
    return ship_branch if pr else base_branch


async def add_pr_label(
    *, owner: str, repo: str, pr_number: int, label: str, token: str,
) -> tuple[bool, Optional[str]]:
    """Attach a label to a PR/issue. Returns (ok, error). Best-effort —
    a label-attach failure must never block a ship that already
    landed a real commit + PR."""
    from services.retry_guard import BreakerOpenError
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-pr-helper",
    }
    try:
        r = await github_request_with_retry(
            "POST",
            f"https://api.github.com/repos/{owner}/{repo}/issues/{pr_number}/labels",
            headers=headers, json={"labels": [label]},
        )
    except (httpx.HTTPError, BreakerOpenError) as e:
        # Best-effort by contract (see docstring + kit_ship's
        # "logged, never fatal" comment): a transport failure or an
        # open GitHub breaker must surface as (False, err), never
        # raise into the ship path and abort a landed PR.
        return False, f"label_{type(e).__name__}: {e}"
    if r.status_code in (200, 201):
        return True, None
    return False, f"label_status_{r.status_code}"


# ─── Part B (2026-10) — user-chosen ship target ("Save to GitHub" modal) ──

def validate_branch_name(name: str) -> str | None:
    """Git ref-name rules, enforced server-side regardless of what the
    frontend already checked (never trust client-side validation
    alone for something that reaches a real GitHub write). Returns a
    human error string, or None if `name` is a valid branch name.

    Deliberately conservative — rejects a few technically-legal-but-
    weird ref shapes (leading/trailing dot, double dot, control
    chars, `~^:?*[\\`, trailing `/`, any `@{`) on top of the ones the
    task explicitly called out, since a half-valid ref name is a
    worse failure mode (a confusing GitHub 422) than a clear 400 here.
    """
    if not name or not name.strip():
        return "Branch name can't be empty."
    n = name.strip()
    if len(n) > 244:
        return "Branch name is too long (max 244 characters)."
    if ".." in n:
        return "Branch name can't contain '..'."
    if " " in n:
        return "Branch name can't contain spaces."
    if n.startswith("/") or n.endswith("/"):
        return "Branch name can't start or end with '/'."
    if n.endswith(".lock"):
        return "Branch name can't end with '.lock'."
    if n.startswith(".") or n.endswith("."):
        return "Branch name can't start or end with '.'."
    if n.startswith("-"):
        return "Branch name can't start with '-'."
    if "@{" in n:
        return "Branch name can't contain '@{'."
    if any(c in n for c in "~^:?*[\\") or any(ord(c) < 32 for c in n):
        return "Branch name contains characters GitHub doesn't allow."
    if n == "HEAD":
        return "Branch name can't be 'HEAD'."
    return None


async def list_repo_branches(
    owner: str, repo: str, token: str, *, max_pages: int = 3, per_page: int = 100,
) -> tuple[list[dict], bool]:
    """List branch names for `owner/repo`, capped at `max_pages *
    per_page` (default 300). Returns (branches, truncated) where each
    branch is `{"name": ..., "protected": bool}`. Never raises on a
    paging edge case — a partial list is better than a 500 for a
    read-only picker."""
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-branch-list",
    }
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        r = await github_request_with_retry(
            "GET", f"https://api.github.com/repos/{owner}/{repo}/branches",
            headers=headers, params={"per_page": per_page, "page": page},
        )
        if r.status_code != 200:
            break
        batch = r.json() or []
        out.extend({"name": b.get("name"), "protected": bool(b.get("protected"))}
                   for b in batch if b.get("name"))
        if len(batch) < per_page:
            return out, False
    return out, True


async def resolve_ship_target(
    db, *, task_id: str, owner: str, repo: str, base_branch: str, token: str,
) -> tuple[str, str, str, str | None]:
    """Resolve the (owner, repo, branch) a task actually commits to.

    Reads the task doc's `ship_target` — set by `/cto/tasks/submit`
    when the user picked a repo/branch via the "Save to GitHub" modal
    (repo already checked against the caller's writable-repo list,
    branch name already passed `validate_branch_name`, both at submit
    time). Absent `ship_target` (older clients, or the user never
    opened the modal) falls back to today's default: a fresh
    `auremcto/ship-<task_id>` branch off `base_branch`, via the SAME
    `create_or_reuse_branch` either path uses — no separate branch-
    creation code for the two cases.

    Returns (owner, repo, branch, error). `error` is None on success;
    on failure the caller must fail the task with it and commit
    NOTHING — never silently fall back to `base_branch`.
    """
    ship_target = None
    if db is not None:
        try:
            row = await db.cto_tasks.find_one(
                {"task_id": task_id}, {"_id": 0, "ship_target": 1})
            ship_target = (row or {}).get("ship_target")
        except Exception:                                   # noqa: BLE001
            ship_target = None

    if not ship_target or not ship_target.get("branch"):
        branch = ship_branch_name(task_id)
        ok, err = await create_or_reuse_branch(
            owner=owner, repo=repo, base_branch=base_branch,
            new_branch=branch, token=token,
        )
        if not ok:
            return owner, repo, branch, (
                f"Couldn't create a ship branch off {base_branch} "
                f"({err}) — nothing was committed, {base_branch} is untouched."
            )
        return owner, repo, branch, None

    st_owner, st_repo = owner, repo
    if ship_target.get("repo"):
        parts = ship_target["repo"].split("/", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return owner, repo, "", f"Invalid repo in ship target: {ship_target.get('repo')!r}"
        st_owner, st_repo = parts

    branch = ship_target["branch"]
    if ship_target.get("create_branch", True):
        st_base = ship_target.get("base_branch") or base_branch
        ok, err = await create_or_reuse_branch(
            owner=st_owner, repo=st_repo, base_branch=st_base,
            new_branch=branch, token=token,
        )
        if not ok:
            return st_owner, st_repo, branch, (
                f"Couldn't create branch {branch} off {st_base} "
                f"({err}) — nothing was committed."
            )
    return st_owner, st_repo, branch, None


async def update_pr_body(
    *, owner: str, repo: str, pr_number: int, body: str, token: str,
) -> tuple[bool, Optional[str]]:
    """PATCH a PR's body in place (used by the shared-fix-batch flow
    to refresh the running fix table after each successful commit,
    instead of posting a new comment per fix). Returns (ok, error).
    Best-effort — a body-update failure must never block or undo a
    commit that already landed."""
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-pr-helper",
    }
    r = await github_request_with_retry(
        "PATCH", f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}",
        headers=headers, json={"body": body[:65000]},
    )
    if r.status_code == 200:
        return True, None
    return False, f"update_pr_body_status_{r.status_code}"


async def close_pr(
    *, owner: str, repo: str, pr_number: int, token: str,
) -> tuple[bool, Optional[str]]:
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-pr-helper",
    }
    r = await github_request_with_retry(
        "PATCH", f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}",
        headers=headers, json={"state": "closed"},
    )
    if r.status_code == 200:
        return True, None
    return False, f"close_pr_status_{r.status_code}"


# Rollback-gap fix (2026-08-28, hardened 2026-08-30 · T2/R10) — live PR
# merge-state check. The rollback endpoint needs this BEFORE deciding
# whether to revert a commit on the base branch (already merged — safe,
# history-preserving) or close+retract the still-open PR (never merged
# — nothing to revert on the base branch, closing+deleting the
# throwaway branch is correct).
#
# T2/R10 hardening: two prior gaps closed here —
#   1. The caller could not tell "confirmed unmerged" apart from
#      "lookup errored" — both collapsed to `merged: False`, which
#      pushed an errored lookup toward close+retract (wrong: it might
#      actually be merged). Now exposes `ok` so the caller can treat
#      a failed lookup as "couldn't verify", never as a confirmed
#      state either way.
#   2. `merge_commit_sha` (the REAL landed commit — required to revert
#      squash/rebase merges correctly) was fetched from GitHub but
#      discarded. Now returned.
async def get_pr_status(
    *, owner: str, repo: str, pr_number: int, token: str,
) -> dict:
    """Returns {"ok": bool, "merged": bool, "state": str,
    "merge_commit_sha": Optional[str]}.

    `ok=False` means the live lookup itself failed (network blip, non-
    200) — the caller must treat this as "couldn't verify", NOT as a
    confirmed "unmerged" result. Never raises."""
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-pr-helper",
    }
    try:
        r = await github_request_with_retry(
            "GET", f"https://api.github.com/repos/{owner}/{repo}/pulls/{pr_number}",
            headers=headers,
        )
        if r.status_code == 200:
            j = r.json() or {}
            return {
                "ok": True,
                "merged": bool(j.get("merged")),
                "state": j.get("state") or "unknown",
                "merge_commit_sha": j.get("merge_commit_sha"),
            }
        logger.warning("get_pr_status(%s/%s#%s) HTTP %s",
                        owner, repo, pr_number, r.status_code)
    except Exception as e:                                    # noqa: BLE001
        logger.warning("get_pr_status(%s/%s#%s) failed: %r", owner, repo, pr_number, e)
    return {"ok": False, "merged": False, "state": "unknown", "merge_commit_sha": None}


async def delete_ship_branch(
    *, owner: str, repo: str, branch: str, token: str,
) -> tuple[bool, Optional[str]]:
    """HARD namespace guard — only `auremcto/`-prefixed branches may
    ever be deleted through this function. Any other branch name is
    rejected + logged as GW_BLOCK, no GitHub call made. This is the
    one guard standing between "close an unmerged ship PR" and
    "accidentally delete `main`" or a legacy `aurem/fix-*` branch."""
    if not (branch or "").startswith(SHIP_BRANCH_PREFIX):
        logger.error(
            "GW_BLOCK delete_ship_branch refused non-%s branch: %r "
            "(owner=%s repo=%s)", SHIP_BRANCH_PREFIX, branch, owner, repo,
        )
        return False, "GW_BLOCK_non_namespaced_branch"
    headers = {
        "Authorization": f"token {token}",
        "Accept":        "application/vnd.github+json",
        "User-Agent":    "aurem-branch-helper",
    }
    r = await github_request_with_retry(
        "DELETE",
        f"https://api.github.com/repos/{owner}/{repo}/git/refs/heads/{branch}",
        headers=headers,
    )
    if r.status_code in (204, 200):
        return True, None
    if r.status_code == 422:                     # already gone
        return True, None
    return False, f"delete_branch_status_{r.status_code}"


async def close_and_retract(
    *, owner: str, repo: str, pr_number: Optional[int],
    branch: Optional[str], token: str,
) -> dict:
    """Shared close+delete helper for any unmerged ship-PR path —
    used by BOTH the new confirm_ship-via-PR flow AND
    finding_fix_applier's existing draft-PR flow (which previously
    had no revert mechanism at all). Closing an ALREADY-MERGED PR is
    a no-op here by design — that case uses the existing audited
    reverse-commit path (user_rollback → loop_rollback →
    revert_commit), never branch deletion, never force-push."""
    out = {"pr_closed": False, "branch_deleted": False, "errors": []}
    if pr_number:
        ok, err = await close_pr(owner=owner, repo=repo, pr_number=pr_number, token=token)
        out["pr_closed"] = ok
        if err:
            out["errors"].append(f"close_pr:{err}")
    if branch:
        ok, err = await delete_ship_branch(owner=owner, repo=repo, branch=branch, token=token)
        out["branch_deleted"] = ok
        if err:
            out["errors"].append(f"delete_branch:{err}")
    return out


async def dispatch_pull_request_webhook(db, *, payload: dict, action: str) -> dict:
    """Overnight T7 — label-dispatch for GitHub `pull_request` webhook
    events. Extracted as a standalone, unit-testable function (called
    from routers/github_app.py::install_webhook AFTER signature
    verification — this function itself does no auth, it's pure
    label-routing logic over an already-trusted payload).

    `aura:ship`                 → ship status on loop_outcomes,
                                   matched on ship_branch = head ref.
    `auremcto/visibility-kit-*` → its OWN collection
                                   (visibility_kit_pr_events) — kept
                                   deliberately separate from
                                   loop_outcomes so the two label
                                   families can never cross-write
                                   each other's state.
    anything else                → log only, no state write.

    Returns a dict describing what was written (for tests + logs).
    """
    pr = payload.get("pull_request") or {}
    labels = [(l.get("name") or "") for l in (pr.get("labels") or [])]
    _raw_head_ref = ((pr.get("head") or {}).get("ref")) or ""
    # A webhook payload's `head.ref` is attacker-shaped JSON (even once
    # signature-verified) — every branch below feeds it straight into a
    # Mongo equality filter. A non-string value (e.g. a crafted
    # `{"$ne": "x"}` object some JSON clients would accept) must never
    # reach that query, or it becomes a NoSQL operator-injection vector.
    head_ref = _raw_head_ref if isinstance(_raw_head_ref, str) else ""
    merged = bool(pr.get("merged"))
    pr_number = pr.get("number")
    is_ship_label = "aura:ship" in labels
    kit_labels = [l for l in labels if l.startswith("auremcto/visibility-kit-")]

    if is_ship_label and head_ref:
        new_status = (
            "merged" if (action == "closed" and merged)
            else "closed" if action == "closed"
            else "open"
        )
        await db.loop_outcomes.update_one(
            {"ship_branch": head_ref},
            {"$set": {"pr_status": new_status, "pr_status_updated_at": time.time()}},
        )
        # T2/R10 fix (2026-08-30) — self-heal the STALE pre-merge SHA.
        # `loop_sessions.context.commit.full_sha` was captured once at
        # ship time from the throwaway branch commit; it never reflects
        # what actually landed on the base branch after a squash/rebase
        # merge. GitHub's own `merge_commit_sha` (present on this
        # webhook payload for a merged PR) IS the real landed commit —
        # persist it now so a later rollback reverts the right diff
        # even without re-querying the PR live.
        if new_status == "merged":
            real_merge_sha = pr.get("merge_commit_sha")
            if real_merge_sha:
                await db.loop_sessions.update_one(
                    {"context.commit.pr_branch": head_ref},
                    {"$set": {
                        "context.commit.sha": real_merge_sha[:7],
                        "context.commit.full_sha": real_merge_sha,
                        "context.commit.merge_commit_sha": real_merge_sha,
                    }},
                )
                # R10 (2026-09-07) — the outcome row is what the one-click
                # user rollback reads (`loop_outcomes.commit_sha` was the
                # PRE-merge head). Persist the landed sha as `merged_sha`.
                await db.loop_outcomes.update_one(
                    {"ship_branch": head_ref},
                    {"$set": {"merged_sha": real_merge_sha,
                              "merged_at": time.time()}},
                )
            # ORA Brain Part 4, F2 — objective outcome signal: a
            # merged ship PR is a strong positive. loop_id (the same
            # identifier current_surface_context() falls back to as
            # task_id when a Loop run never set an explicit task_id)
            # is how the ORIGINAL brain_calls rows from this ship get
            # found again here, in a completely separate request.
            # user_id comes from loop_outcomes itself, never from the
            # (unauthenticated, GitHub-controlled) webhook payload —
            # cross-user isolation is enforced by attach_outcome_for_
            # task's own user_id filter.
            try:
                outcome_row = await db.loop_outcomes.find_one({"ship_branch": head_ref})
                loop_id = (outcome_row or {}).get("loop_id")
                owner_user_id = (outcome_row or {}).get("user_id")
                owner_project_id = (outcome_row or {}).get("project_id")
                # Part 2c B2 — Project Versions. user_id/project_id
                # come ONLY from this already-trusted loop_outcomes
                # row (never from the webhook payload itself).
                # Best-effort: record_version_on_merge never raises.
                if loop_id and owner_user_id and owner_project_id and real_merge_sha:
                    await record_version_on_merge(
                        db, user_id=owner_user_id, project_id=owner_project_id,
                        merged_sha=real_merge_sha, pr_url=pr.get("html_url") or "",
                        pr_number=pr_number, branch=head_ref, source="ship_pr",
                        summary=pr.get("title") or "", loop_id=loop_id,
                    )
                if loop_id and owner_user_id:
                    from services.brain_gateway import attach_outcome_for_task
                    await attach_outcome_for_task(
                        db, task_id=loop_id, outcome="pr_merged",
                        user_id=owner_user_id,
                    )
            except Exception as e:                            # noqa: BLE001
                logger.debug("brain outcome attach (pr_merged) skipped: %r", e)
        elif new_status == "closed":
            # R10 (d) — cancelled PR: nothing landed on the base branch, so
            # there is nothing to revert; just remove the throwaway branch.
            # delete_ship_branch() enforces the `auremcto/` namespace guard.
            deleted, derr = False, "no_token"
            try:
                outcome = await db.loop_outcomes.find_one({"ship_branch": head_ref})
                project = await db.cto_projects.find_one(
                    {"project_id": (outcome or {}).get("project_id")}) if outcome else None
                if project:
                    from services.pat_vault import get_repo_token
                    repo_full = (payload.get("repository") or {}).get("full_name") or ""
                    owner, _, repo = repo_full.partition("/")
                    token = await get_repo_token(project)
                    deleted, derr = await delete_ship_branch(
                        owner=owner, repo=repo, branch=head_ref, token=token)
            except Exception as e:                            # noqa: BLE001
                derr = repr(e)
            await db.loop_outcomes.update_one(
                {"ship_branch": head_ref},
                {"$set": {"branch_deleted": deleted, "branch_delete_error": derr,
                          "nothing_landed": True}},
            )
        try:
            await db.ship_pr_events.insert_one({
                "event": f"ship_pr_{new_status}", "pr_url": pr.get("html_url"),
                "pr_number": pr_number, "head_ref": head_ref, "ts": time.time(),
            })
        except Exception:
            pass
        return {"routed": "ship", "status": new_status, "head_ref": head_ref,
                "merged_sha": pr.get("merge_commit_sha") if new_status == "merged" else None}

    if kit_labels:
        await db.visibility_kit_pr_events.update_one(
            {"pr_number": pr_number,
             "repo_full_name": (payload.get("repository") or {}).get("full_name")},
            {"$set": {"labels": kit_labels, "action": action, "merged": merged,
                      "updated_at": time.time()}},
            upsert=True,
        )
        if action == "closed" and merged:
            from services.seo.kit_engine import promote_kit_pr_merged
            await promote_kit_pr_merged(db, pr_number=pr_number, branch=head_ref, merge_commit_sha=pr.get("merge_commit_sha"))
    return {"routed": "kit", "labels": kit_labels}

    # FIX_one_branch_for_all_fixes — shared fix-batch PRs. Deliberately
    # a SEPARATE branch from `aura:ship` above: a batch PR is never a
    # loop_outcomes row, and closing/merging one must never touch any
    # OTHER fix on the same batch (H3) — only the batch's own status
    # and its OWN finding_fixes rows.
    is_batch_label = "aura:fix-batch" in labels
    if is_batch_label and head_ref:
        new_status = (
            "merged" if (action == "closed" and merged)
            else "closed" if action == "closed"
            else "open"
        )
        batch = await db.fix_batches.find_one({"branch": head_ref})
        if batch:
            await db.fix_batches.update_one(
                {"batch_id": batch["batch_id"]},
                {"$set": {"status": new_status, "updated_at": time.time()}},
            )
            await db.finding_fixes.update_many(
                {"batch_id": batch["batch_id"]},
                {"$set": {"merged": new_status == "merged",
                          "batch_pr_status": new_status}},
            )
            # Part 2c B2 — Project Versions, the fix-batch door.
            # user_id/project_id come ONLY from this already-trusted
            # fix_batches row (never from the webhook payload).
            # Best-effort: record_version_on_merge never raises.
            if new_status == "merged":
                real_merge_sha = pr.get("merge_commit_sha")
                batch_user_id = batch.get("user_id")
                batch_project_id = batch.get("project_id")
                if batch_user_id and batch_project_id and real_merge_sha:
                    await record_version_on_merge(
                        db, user_id=batch_user_id, project_id=batch_project_id,
                        merged_sha=real_merge_sha, pr_url=pr.get("html_url") or "",
                        pr_number=pr_number, branch=head_ref, source="fix_batch",
                        summary=pr.get("title") or "", batch_id=batch["batch_id"],
                    )
            # ORA Brain Part 4 — objective outcome signal, same
            # fail-open try/except pattern as the aura:ship branch
            # above. Skipped silently (and noted here, not faked) if
            # brain_gateway's outcome helpers aren't present.
            if new_status in ("merged", "closed"):
                try:
                    from services.brain_gateway import attach_outcome_for_task
                    outcome = "pr_merged" if new_status == "merged" else "rolled_back"
                    await attach_outcome_for_task(
                        db, task_id=batch["batch_id"], outcome=outcome,
                        user_id=batch.get("user_id"),
                    )
                except ImportError:
                    logger.debug(
                        "brain_gateway outcome helpers not present — "
                        "skipping outcome attach for batch %s",
                        batch.get("batch_id"),
                    )
                except Exception as e:                        # noqa: BLE001
                    logger.debug("brain outcome attach (batch) skipped: %r", e)
        else:
            logger.info(
                "dispatch_pull_request_webhook: aura:fix-batch PR with "
                "no matching fix_batches row (branch=%s) — log only",
                head_ref,
            )
        return {"routed": "fix_batch", "status": new_status, "head_ref": head_ref,
                "batch_id": (batch or {}).get("batch_id")}

    logger.info("dispatch_pull_request_webhook: no matching label (labels=%s) "
                "— log-only, no state write", labels)
    return {"routed": "none", "labels": labels}
