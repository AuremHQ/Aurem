"""
services/rate_limiter.py — async rate limiter (Redis-shared + in-memory fallback).

Why hand-rolled? `slowapi`'s decorator collides with FastAPI's automatic
dependency injection when the function signature mixes Request, Pydantic
bodies, and BackgroundTasks (the decorator re-orders the params and
FastAPI then misinterprets them as query strings).

This module gives us:
  - `check_rate_limit(key, limit_per_minute)` — SYNC, in-memory only.
    Retained for tests + local dev + single-pod deployments.
  - `check_rate_limit_async(key, limit_per_minute)` — ASYNC, Redis-
    backed when `REDIS_URL` is set (shares state across ALL pods in
    the K8s deployment), falls back to the in-memory bucket when
    Redis is unavailable so tests + preview keep working.

The async variant is the ONE the middleware + all endpoint hot-paths
must use. Iter 386 · Session 2 audit surfaced the multi-pod gap: an
in-memory bucket is PER-PROCESS, so behind an N-replica K8s Service
each pod has its own counter and no IP ever accumulates enough for
any single pod to trip its ceiling. Redis fixes that by giving every
pod a shared view of the same sliding window.

Suspended when env RATE_LIMIT_DISABLED=1 (tests).
"""
from __future__ import annotations
import asyncio
import logging
import os
import random
import re
import time
import uuid
from collections import deque, defaultdict
from typing import Deque

logger = logging.getLogger(__name__)

_ENABLED = os.getenv("RATE_LIMIT_DISABLED", "0") != "1"

# key → sliding-window timestamps (most recent first). 60-second buckets.
_buckets: dict[str, Deque[float]] = defaultdict(deque)
_WINDOW_SEC = 60.0

# BUG 7 fix — cap the in-memory bucket map so attackers can't OOM the
# process by rotating Bearer-token Authorization headers (or IP-spoofed
# X-Forwarded-For values) on every request. 10K active keys per minute
# is comfortably above any honest traffic pattern.
_MAX_BUCKETS = int(os.getenv("RATE_LIMIT_MAX_BUCKETS", "10000"))


def check_rate_limit(key: str, limit_per_minute: int) -> bool:
    """Returns True if this request is allowed under the per-minute limit."""
    if not _ENABLED:
        return True
    now = time.time()
    # Eject the oldest entry when we're about to add a new one over the cap.
    # Using `next(iter(...))` on a dict gives us the insertion-oldest key
    # in CPython, which is the closest we get to an LRU without an extra
    # data structure. The window check below cleans expired entries anyway.
    if key not in _buckets and len(_buckets) >= _MAX_BUCKETS:
        try:
            oldest = next(iter(_buckets))
            del _buckets[oldest]
        except StopIteration:
            pass
    bucket = _buckets[key]
    # Drop timestamps older than the window
    while bucket and (now - bucket[0]) > _WINDOW_SEC:
        bucket.popleft()
    if len(bucket) >= limit_per_minute:
        return False
    bucket.append(now)
    return True


_LOG_SANITIZE_MAX_LEN = 100
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize_for_log(value: str) -> str:
    """A caller fully controls `ip_naive` (that's the documented gap
    this whole fix is about) — strip control characters (incl.
    \\n/\\r, which could forge a fake extra log line) and cap length
    before any caller-supplied value reaches a log call."""
    cleaned = _CONTROL_CHARS_RE.sub("", value or "")
    return cleaned[:_LOG_SANITIZE_MAX_LEN]


def client_ip_from_request(request) -> str:
    """Return the real client IP for rate limiting.

    FIX 2, step 2b (2026-11-18): returns the trusted value from
    client_ip_trusted_from_request() -- the hop-counted X-Forwarded-For
    position appended by our own edge (Cloudflare + ingress), not the
    first entry, which is caller-supplied and was proven live on
    Preview to be fully attacker-controlled. A spoofed first entry
    used to change this return value outright and get a fresh
    rate-limit bucket. When the chain is too short, or the header is
    missing, the trusted helper falls back to the raw socket peer
    address, never to anything read from the header. Rate-limit keys
    and limits are unchanged, so no existing limit is weakened.
    """
    raw_first = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    trusted = client_ip_trusted_from_request(request)
    try:
        logger.info(
            "rate_limiter: ip naive=%s ip_trusted=%s (FIX 2 step 2b -- "
            "rate limiting now keys on ip_trusted; ip_naive shown "
            "only for comparison, never for a bucket key)",
            _sanitize_for_log(raw_first or "unknown"),
            _sanitize_for_log(trusted))
    except Exception:  # noqa: BLE001
        pass  # diagnostic-only; must never break the actual rate-limit path
    return trusted


# FIX 2, step 2a — number of hops OUR OWN edge appends to
# X-Forwarded-For on Preview, confirmed empirically (4 live requests,
# varying how many fake hops the client prepended): Cloudflare's
# anycast edge IP, then a fixed ingress/load-balancer IP — always
# exactly 2 appended hops, regardless of what the client sends. See
# the FIX 2 step 2a report for the raw evidence. The genuine,
# un-spoofable client IP is therefore the chain entry this many
# positions plus one from the end.
# FIX 2, step 2b: count unchanged; if an edge appends a different
# number of hops in another deployment, change this single constant.
# Hop-count fix (2026-11-30): the count is now the TRUSTED_HOP_COUNT
# env var, default 2 (Emergent/Preview unchanged). Behind Caddy on
# the VPS the edge appends NO hops — Caddy puts the real client IP
# LAST — so the VPS sets TRUSTED_HOP_COUNT=0 in its own env at
# deploy time. Invalid or negative values fall back to 2: a negative
# count would index the chain from the front, the attacker-controlled
# end, so it must never be honoured.
def _trusted_hop_count_from_env() -> int:
    raw = os.getenv("TRUSTED_HOP_COUNT", "2")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 2
    return value if value >= 0 else 2


_TRUSTED_HOP_COUNT = _trusted_hop_count_from_env()


def client_ip_trusted_from_request(request) -> str:
    """Extract the client IP from the TRUSTED end of the
    X-Forwarded-For chain — the hops appended by our own edge, which a
    caller cannot influence — instead of the first (attacker-settable)
    entry that `client_ip_from_request()` uses.

    A chain with fewer entries than `_TRUSTED_HOP_COUNT` cannot be
    trusted AT ALL — every entry in it could be caller-supplied, since
    our own edge hasn't appended enough of its own hops yet to push
    any trustworthy value into a fixed position. In that case (and
    when the header is missing entirely, e.g. an internal call that
    goes straight to localhost) this falls back to the raw socket
    peer address, NEVER to anything read from the header.

    Wired into every rate-limit caller in step 2b via
    client_ip_from_request(), which now delegates to this function.
    Also used for the side-by-side log above and the admin-only
    diagnostic endpoint.
    """
    fwd_raw = request.headers.get("x-forwarded-for") or ""
    chain = [p.strip() for p in fwd_raw.split(",") if p.strip()]
    if len(chain) > _TRUSTED_HOP_COUNT:
        return chain[-(_TRUSTED_HOP_COUNT + 1)]
    return getattr(request.client, "host", "unknown") or "unknown"


# ══════════════════════════════════════════════════════════════════════
# Iter 386 · Session 2 · Part 0 — Redis-shared sliding-window limiter
# ══════════════════════════════════════════════════════════════════════
#
# Design: sliding-window log using a Redis sorted set.
#
#   ZREMRANGEBYSCORE  drop timestamps older than window
#   ZCARD             count entries currently in the window
#   if count >= limit → reject
#   ZADD              insert this request's timestamp
#   EXPIRE            let the whole key TTL out
#
# Executed atomically via a Lua script (one RTT).  Falls back to the
# in-memory `check_rate_limit` above whenever Redis is unavailable so
# tests, preview, and any deployment without REDIS_URL keep working
# with the previous semantics (per-pod bucketing).
_REDIS_PREFIX = "aurem:rl:"

# One RTT atomic sliding window.  Returns 1 when allowed, 0 when denied.
_RL_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local mid = ARGV[4]
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)
local n = redis.call('ZCARD', key)
if n >= limit then
  return 0
end
redis.call('ZADD', key, now, mid)
redis.call('EXPIRE', key, math.floor(window / 1000) + 1)
return 1
"""

# Lazy Redis connection state — mirrors scan_cache.py / admin_analytics_cache.py
# conventions so operators see one consistent lifecycle across the codebase.
_REDIS_CLIENT = None
_REDIS_TRIED = False
_REDIS_LUA_SHA: str | None = None
_REDIS_BACKEND_ACTIVE = False   # exposed so tests + observability endpoints
#                                 can assert we're actually on Redis path
_REDIS_LAST_ERROR: str | None = None  # last connection-attempt error, for
#                                       the /health/rate-limiter probe. Never
#                                       includes credentials (see _redact).
_REDIS_LAST_ATTEMPT_TS: float | None = None
_REDIS_HOST_REDACTED: str | None = None  # "host:port" only, no user:pass

# 2026-08-19 · production incident — Upstash hit its plan's request quota
# ("max requests limit exceeded"). Iter 388-noise (above) throttled the
# WARNING *logging* for this exact scenario, but `_ensure_redis()` itself
# had no cooldown: every single incoming request re-attempted a fresh
# TLS connect + PING + SCRIPT LOAD handshake to Upstash, got rejected
# again, and paid that round-trip on the request's critical path — under
# concurrent load this is a reconnect storm that can starve/timeout the
# ASGI pipeline (observed as "RuntimeError: No response returned" on
# unrelated endpoints, not just rate-limited ones). Skip reconnect
# attempts for this long after a failure.
_REDIS_RETRY_COOLDOWN_S = 30.0

# 2026-11-17 · production logs showed Upstash returning a DIFFERENT
# ResponseError than the 2026-08-19 incident — not "max requests limit
# exceeded" (quota) but "Your database has been temporarily rate-
# limited, please contact support@upstash.com for further details."
# That message is Upstash's own backoff signal: it is asking callers to
# slow down, not to keep polling. The flat 30s cooldown above re-dials
# it roughly twice a minute regardless, which neither helps it recover
# sooner nor meaningfully restores shared-counter coverage — it just
# keeps adding load to an endpoint that already asked us to stop. Give
# this specific response a longer, separate cooldown. Ordinary network
# blips (timeout, connection refused) are unaffected and keep retrying
# on the short cooldown above.
_REDIS_RATE_LIMITED_COOLDOWN_S = 300.0
_REDIS_RATE_LIMITED_SNIPPET = "rate-limited"
_REDIS_LAST_ERROR_WAS_RATE_LIMITED: bool = False

# Iter 388-noise · rate_limiter warning throttle.  When Redis is
# sustained-unhealthy (e.g. Upstash monthly quota exhausted with the
# same "max requests limit exceeded" ResponseError on every attempt),
# the previous "log every attempt" policy blasted the pod logs with
# 100+ identical WARNING lines per minute — real signal drowned by
# noise + risk of tripping downstream log-ingestion quotas.  This
# tracks (error_signature, minute_bucket) and lets exactly ONE warning
# per unique error per minute through.  A NEW error signature (real
# flap / different failure mode) still logs immediately — so incident
# visibility is preserved.
_REDIS_WARN_LAST_SIG: str | None = None
_REDIS_WARN_LAST_MINUTE: int = 0
_REDIS_WARN_SUPPRESSED_COUNT: int = 0
# 2026-11-19 - first-handshake stagger: N workers booting at once used
# to dial Upstash in the same instant (ping + SCRIPT LOAD + EVALSHA each).
# The first _ensure_redis() attempt in a process now waits a small random
# delay first. Env-tunable; 0 disables it (tests do this).
_REDIS_INIT_JITTER_S = float(os.getenv("RATE_LIMIT_REDIS_INIT_JITTER_S", "0.25"))
# EVALSHA retry budget: transient (dropped connection / timeout) errors only.
# Upstash ResponseErrors - including "temporarily rate-limited" - are never
# retried; they arm the cooldown immediately (see _note_redis_failure).
_REDIS_EVALSHA_MAX_ATTEMPTS = 3
_REDIS_EVALSHA_RETRY_BASE_S = 0.05
_REDIS_EVALSHA_RETRY_JITTER_S = 0.05


def _redact_redis_url(url: str) -> str:
    """Return `host:port` from a redis[s]:// URL without ever exposing
    user:password. Used by the health probe so on-call can SEE which
    endpoint the pod is trying to reach without risking a credential
    leak into logs / Sentry / API responses."""
    try:
        from urllib.parse import urlparse
        p = urlparse(url)
        host = p.hostname or "?"
        port = p.port or 6379
        return f"{host}:{port}"
    except Exception:
        return "<unparseable>"



def _is_rate_limited_error(exc: BaseException) -> bool:
    """True when the error text carries Upstash's own backoff signal
    ("... temporarily rate-limited ..."). Any other failure - timeout,
    connection refused, generic quota error - is not this."""
    return _REDIS_RATE_LIMITED_SNIPPET in str(exc).lower()


def _is_transient_redis_error(exc: BaseException) -> bool:
    """True for errors worth one bounded retry of the EVALSHA: a dropped
    connection or a timeout, where the command may never have landed.
    ResponseErrors are never transient here - a rate-limited answer is a
    deliberate 'back off' from the provider, and any other ResponseError
    is a deterministic rejection, not a blip worth re-issuing."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    return (
        type(exc).__module__.split(".")[0] == "redis"
        and type(exc).__name__ in {"ConnectionError", "TimeoutError"}
    )


def _log_redis_warning(exc: BaseException) -> None:
    """The single throttled 'Redis unavailable' log line, shared by the
    connect path and the mid-request path: one line per minute per
    (type, first-80-chars) signature, with a suppressed-duplicates tally
    when the minute rolls over. Without this, the mid-request path logged
    on every single request while Redis was down."""
    global _REDIS_WARN_LAST_SIG, _REDIS_WARN_LAST_MINUTE, _REDIS_WARN_SUPPRESSED_COUNT
    sig = f"{type(exc).__name__}:{str(exc)[:80]}"
    now_min = int(time.time() // 60)
    error_text = f"{type(exc).__name__}: {str(exc)[:250]}"
    if sig != _REDIS_WARN_LAST_SIG:
        _REDIS_WARN_LAST_SIG = sig
        _REDIS_WARN_LAST_MINUTE = now_min
        _REDIS_WARN_SUPPRESSED_COUNT = 0
        logger.warning(
            "rate_limiter: Redis unavailable at host=%s error=%s - falling back to per-process in-memory",
            _REDIS_HOST_REDACTED,
            error_text,
        )
    elif now_min != _REDIS_WARN_LAST_MINUTE:
        _REDIS_WARN_LAST_MINUTE = now_min
        logger.warning(
            "rate_limiter: Redis unavailable at host=%s error=%s - falling back to per-process in-memory (%d identical warnings suppressed in the last minute)",
            _REDIS_HOST_REDACTED,
            error_text,
            _REDIS_WARN_SUPPRESSED_COUNT,
        )
        _REDIS_WARN_SUPPRESSED_COUNT = 0
    else:
        _REDIS_WARN_SUPPRESSED_COUNT += 1


def _note_redis_failure(exc: BaseException) -> None:
    """Mark Redis down after a failure observed anywhere - connect/ping/
    SCRIPT LOAD in _ensure_redis() OR a mid-request EVALSHA/EVAL in
    check_rate_limit_async().

    2026-11-19: the mid-request path used to only log and fall back,
    leaving the cached client marked active and no cooldown armed, so
    the next request re-issued EVALSHA against a database that had just
    rate-limited us - hammering it on every request and logging every
    time. Recording the failure here arms the same cooldown
    _ensure_redis() already honours (300 s for a rate-limited answer,
    30 s otherwise) and drops the cached client, so no Redis command is
    attempted again until the cooldown expires."""
    global _REDIS_CLIENT, _REDIS_BACKEND_ACTIVE, _REDIS_LAST_ERROR
    global _REDIS_LAST_ATTEMPT_TS, _REDIS_LAST_ERROR_WAS_RATE_LIMITED
    _REDIS_CLIENT = None
    _REDIS_BACKEND_ACTIVE = False
    _REDIS_LAST_ERROR = f"{type(exc).__name__}: {str(exc)[:250]}"
    _REDIS_LAST_ERROR_WAS_RATE_LIMITED = _is_rate_limited_error(exc)
    _REDIS_LAST_ATTEMPT_TS = time.time()
    _log_redis_warning(exc)


async def _evalsha_with_retry(client, rkey, now_ms, window_ms, limit_per_minute, mid):
    """Run the sliding-window Lua script, retrying transient errors only.

    Retries reuse the same member id, so a request whose first attempt
    actually landed server-side is not double-counted (ZADD is
    idempotent per member). Backoff is exponential with jitter:
    ~50 ms, then ~100 ms. NOSCRIPT / missing-SHA and all ResponseErrors
    propagate immediately - they are handled (or cooled down) by the
    caller, never retried."""
    for attempt in range(_REDIS_EVALSHA_MAX_ATTEMPTS):
        try:
            if _REDIS_LUA_SHA is None:
                raise RuntimeError("lua_sha_missing")
            return await client.evalsha(
                _REDIS_LUA_SHA, 1, rkey,
                str(now_ms), str(window_ms), str(limit_per_minute), mid,
            )
        except Exception as e:
            if "NOSCRIPT" in repr(e) or "lua_sha_missing" in repr(e):
                raise
            if not _is_transient_redis_error(e) or attempt == _REDIS_EVALSHA_MAX_ATTEMPTS - 1:
                raise
            await asyncio.sleep(
                _REDIS_EVALSHA_RETRY_BASE_S * (2 ** attempt)
                + random.uniform(0, _REDIS_EVALSHA_RETRY_JITTER_S)
            )
    raise RuntimeError("unreachable")  # pragma: no cover


async def _ensure_redis():
    """Lazy connect. Returns the aioredis client or None. Never raises —
    Redis outage falls back to in-memory silently."""
    global _REDIS_CLIENT, _REDIS_TRIED, _REDIS_LUA_SHA, _REDIS_BACKEND_ACTIVE
    global _REDIS_LAST_ERROR, _REDIS_LAST_ATTEMPT_TS, _REDIS_HOST_REDACTED
    global _REDIS_LAST_ERROR_WAS_RATE_LIMITED
    if not _ENABLED:
        return None
    url = (os.getenv("REDIS_URL") or "").strip()
    if not url:
        if not _REDIS_TRIED:
            logger.info(
                "rate_limiter: REDIS_URL not set — cross-pod counter OFF, "
                "using per-process in-memory fallback (multi-pod deployments "
                "will not enforce a shared ceiling)")
            _REDIS_TRIED = True
        return None
    if _REDIS_CLIENT is not None and _REDIS_BACKEND_ACTIVE:
        return _REDIS_CLIENT
    # Cooldown gate — don't hammer a Redis that just rejected us
    # (quota exhaustion, sustained outage) on every single request.
    # An explicit "rate-limited" response from Upstash gets the longer
    # cooldown (see _REDIS_RATE_LIMITED_COOLDOWN_S above); anything
    # else (timeout, connection refused, generic quota error) keeps
    # the original short one.
    _effective_cooldown = (
        _REDIS_RATE_LIMITED_COOLDOWN_S if _REDIS_LAST_ERROR_WAS_RATE_LIMITED
        else _REDIS_RETRY_COOLDOWN_S
    )
    if (_REDIS_LAST_ATTEMPT_TS is not None and _REDIS_LAST_ERROR is not None
            and (time.time() - _REDIS_LAST_ATTEMPT_TS) < _effective_cooldown):
        return None
    _REDIS_LAST_ATTEMPT_TS = time.time()
    if not _REDIS_TRIED and _REDIS_INIT_JITTER_S > 0:
        # First handshake in this process: jitter it so N workers booting
        # together don't all dial Upstash in the same instant.
        await asyncio.sleep(random.uniform(0, _REDIS_INIT_JITTER_S))
    _REDIS_HOST_REDACTED = _redact_redis_url(url)
    try:
        from redis import asyncio as aioredis
        client = aioredis.from_url(
            url, encoding="utf-8", decode_responses=False,
            socket_connect_timeout=2.0, socket_timeout=2.0,
            retry_on_timeout=False, health_check_interval=30,
        )
        await client.ping()
        # Pre-load the Lua script so subsequent calls use EVALSHA (small
        # payload, ~half the wire bytes of full EVAL each time).
        _REDIS_LUA_SHA = await client.script_load(_RL_LUA)
        _REDIS_CLIENT = client
        _REDIS_BACKEND_ACTIVE = True
        _REDIS_LAST_ERROR = None
        _REDIS_LAST_ERROR_WAS_RATE_LIMITED = False
        if not _REDIS_TRIED:
            logger.info(
                "rate_limiter: Redis backend LIVE — cross-pod shared "
                "counter ON (host=%s)", _REDIS_HOST_REDACTED)
            _REDIS_TRIED = True
        return client
    except Exception as e:
        # One shared failure path with the mid-request EVALSHA handler:
        # record the error (arming the cooldown), log it once per minute
        # per signature, and stay on in-memory until the cooldown expires.
        _note_redis_failure(e)
        _REDIS_TRIED = True
        return None


async def check_rate_limit_async(key: str, limit_per_minute: int) -> bool:
    """Async, Redis-shared sliding-window rate limit.

    Returns True if the request is allowed, False if it should be
    429'd. Uses a Redis sorted-set + Lua atomic-check when
    `REDIS_URL` is configured (shared across all pods), silently
    falls back to the per-process in-memory `check_rate_limit` on
    Redis outage or missing env.

    Non-raising by design — a Redis timeout MUST NOT block the
    request. If Redis is down we treat it as "allow" via the in-
    memory fallback so users don't get 429s because our cache is
    sick.
    """
    if not _ENABLED:
        return True
    client = await _ensure_redis()
    if client is None:
        # No Redis → per-process bucket (previous behaviour).
        return check_rate_limit(key, limit_per_minute)
    try:
        # Millisecond-resolution timestamps so bursts within the same
        # second don't collide on the ZSET member score.
        now_ms = int(time.time() * 1000)
        window_ms = int(_WINDOW_SEC * 1000)
        # Unique member per call — ZADD is idempotent by score+member,
        # so we need a distinct member for every request to actually
        # log 1 entry per call. uuid4 hex is 32 bytes; cheap.
        mid = uuid.uuid4().hex
        rkey = f"{_REDIS_PREFIX}{key}"
        # EVALSHA when the script is loaded (fast path), fall back to
        # EVAL on NOSCRIPT (rare — Redis restarted).
        try:
            res = await _evalsha_with_retry(
                client, rkey, now_ms, window_ms, limit_per_minute, mid
            )
        except Exception as e:
            # NOSCRIPT or dropped SHA — reload once and retry via EVAL.
            if "NOSCRIPT" in repr(e) or "lua_sha_missing" in repr(e):
                res = await client.eval(
                    _RL_LUA, 1, rkey,
                    str(now_ms), str(window_ms),
                    str(limit_per_minute), mid,
                )
            else:
                raise
        return bool(int(res))
    except Exception as e:                                    # noqa: BLE001
            # Redis went sideways mid-request. Fail OPEN (allow) via the
            # in-memory path so we do not 429 legitimate users on a Redis
            # outage - and record the failure so the cooldown arms: without
            # this, the next request re-issued EVALSHA against a database
            # that had just rate-limited us (2026-11-19).
            _note_redis_failure(e)
            return check_rate_limit(key, limit_per_minute)


def redis_backend_active() -> bool:
    """Observability: True if the Redis path is live and being used.
    Used by pytest + admin /healthz to assert multi-pod protection is
    actually on."""
    return _REDIS_BACKEND_ACTIVE


def redis_diag() -> dict:
    """Return structured diagnostic info for the /health/rate-limiter
    probe. NEVER returns credentials — only `host:port`, error type,
    and truncated error message. Safe to expose over public HTTP."""
    return {
        "host":              _REDIS_HOST_REDACTED,
        "last_error":        _REDIS_LAST_ERROR,
        "last_attempt_ts":   _REDIS_LAST_ATTEMPT_TS,
        "backend_active":    _REDIS_BACKEND_ACTIVE,
        "rate_limited_by_provider": _REDIS_LAST_ERROR_WAS_RATE_LIMITED,
        "retry_cooldown_s": (
            _REDIS_RATE_LIMITED_COOLDOWN_S if _REDIS_LAST_ERROR_WAS_RATE_LIMITED
            else _REDIS_RETRY_COOLDOWN_S
        ),
    }


def reset_buckets_for_tests() -> None:
    """Test-only: clear the in-memory sliding-window buckets so
    accumulated request counts don't bleed across unrelated tests in
    the same pytest process (2026-08-25 — CI evidence showed a single
    pytest run tripping every /auth/login-calling test after the
    first ~10 with a shared 429). This resets STATE only — the real
    production check_rate_limit()/check_rate_limit_async() logic and
    limits are exercised exactly as-is, nothing is disabled."""
    _buckets.clear()


def in_memory_bucket_count(key: str) -> int:
    """2026-08-30 · public-site fixes (P2 #10 rate-limit headers).

    Best-effort count of requests already recorded for `key` in the
    CURRENT sliding window, read from the per-process in-memory bucket
    ONLY. This is informational (used purely to populate
    X-RateLimit-Remaining on responses), never for enforcement — the
    real allow/deny decision stays in check_rate_limit_async() above,
    untouched.

    Deliberately approximate: under the Redis backend (multi-pod prod)
    this under-counts, since other pods' requests aren't visible here
    — exact cross-pod remaining would need an extra Redis round trip
    per request just for a header, which we're not paying for. Exact
    in single-pod / no-Redis deployments (this preview pod's own
    default, since REDIS_URL is typically unset here)."""
    now = time.time()
    bucket = _buckets.get(key)
    if not bucket:
        return 0
    while bucket and (now - bucket[0]) > _WINDOW_SEC:
        bucket.popleft()
    return len(bucket)

