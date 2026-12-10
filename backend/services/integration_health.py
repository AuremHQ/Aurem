"""
services/integration_health.py — REAL live probes for every external
provider the platform depends on. No mocks, no shortcuts — each probe
hits the actual API and returns a structured status the admin UI can
render.

Output shape (per provider):
    {
      "id":        "stripe",
      "name":      "Stripe",
      "status":    "ok" | "warn" | "broken" | "missing",
      "summary":   short human string ("Live, $1234 balance")
      "detail":    longer string with whatever the probe found
      "fix_hint":  what the founder should do next (URL or instruction)
      "checked_at": ISO timestamp
      "latency_ms": int — how long the probe took
    }

Status semantics:
  ok       — fully working, no action needed
  warn     — works but degraded (e.g. credits low, no verified domains)
  broken   — key invalid / quota exhausted / API returned non-2xx
  missing  — env var not configured (or empty string)

Every probe is wrapped to NEVER raise into the caller — any unexpected
exception returns status="broken" with the message in `detail`.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Awaitable, Callable

import httpx

from services.http import ext_client

logger = logging.getLogger(__name__)

PROBE_TIMEOUT = 20.0  # Iter 212m-16 — bumped 12→20s. At 12s the daily
# 06:00 UTC cron was marking 7/11 probes as broken under event-loop
# contention, even though the integrations were fully functional
# (manual /integrations/refresh consistently shows them green in 2-4s
# each). 20s gives the parallel `asyncio.gather` more headroom on cold
# DNS / TLS hosts without inflating the manual refresh latency.


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_env(*keys: str) -> str:
    for k in keys:
        v = (os.environ.get(k) or "").strip().strip('"').strip("'")
        if v and not v.startswith("sk_test_emergent"):
            return v
    return ""


def _result(id_: str, name: str, status: str, summary: str,
            detail: str = "", fix_hint: str = "",
            latency_ms: int = 0) -> dict:
    return {
        "id":         id_,
        "name":       name,
        "status":     status,
        "summary":    summary,
        "detail":     detail[:500],
        "fix_hint":   fix_hint,
        "checked_at": _now_iso(),
        "latency_ms": latency_ms,
    }


async def _run(coro: Awaitable, id_: str, name: str,
               fix_hint: str = "") -> dict:
    """Run a probe coroutine with timeout + exception isolation."""
    t0 = time.time()
    try:
        result = await asyncio.wait_for(coro, timeout=PROBE_TIMEOUT)
        # Probe returned its own dict — just add latency.
        result["latency_ms"] = int((time.time() - t0) * 1000)
        return result
    except asyncio.TimeoutError:
        return _result(id_, name, "broken",
                       summary=f"Probe timed out after {PROBE_TIMEOUT}s",
                       detail="The API didn't respond in time.",
                       fix_hint=fix_hint,
                       latency_ms=int(PROBE_TIMEOUT * 1000))
    except Exception as e:
        logger.warning(f"[health] {id_} probe crashed: {e!r}")
        return _result(id_, name, "broken",
                       summary=f"Probe crashed: {type(e).__name__}",
                       detail=str(e),
                       fix_hint=fix_hint,
                       latency_ms=int((time.time() - t0) * 1000))


# ────────────────────────────────────────────────────────────────────────
# Per-provider probes
# ────────────────────────────────────────────────────────────────────────

async def _probe_stripe() -> dict:
    # ── Session-fork · 2026-02-09 · Fix "Integration Health Bug" ──────
    # The probe MUST use the same key-resolution as actual checkouts,
    # otherwise the admin dashboard shows "TEST mode" or "missing" while
    # /payments/checkout is happily creating cs_live_… sessions with the
    # DB-overridden key. Canonical source of truth is
    # `services.stripe_client.stripe_key()` — it already honours the
    # runtime DB override → env → dotenv fallback ladder.
    try:
        from services.stripe_client import stripe_key as _stripe_key
        key = (_stripe_key() or "").strip()
    except Exception:
        key = ""
    # Preserve legacy dotenv/_safe_env fallback as absolute last resort
    # (should never trigger since stripe_key() already handles them,
    # but keeps the probe robust to import failures during boot).
    if not key:
        key = _safe_env("STRIPE_SECRET_KEY", "STRIPE_API_KEY")
    if not key:
        try:
            from dotenv import dotenv_values
            env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
            vals = dotenv_values(env_path)
            for k in ("STRIPE_SECRET_KEY", "STRIPE_API_KEY"):
                v = (vals.get(k) or "").strip().strip('"').strip("'")
                if v and not v.startswith("sk_test_emergent"):
                    key = v
                    break
        except Exception:
            pass
    if not key:
        return _result("stripe", "Stripe", "missing",
                       summary="STRIPE_SECRET_KEY not configured",
                       fix_hint="Add real sk_live_… key from dashboard.stripe.com/apikeys to .env")
    # Iter 331 — the Stripe SDK is fully synchronous. Running these 8
    # sequential HTTP calls (Account.retrieve + Price.list + 6×
    # Price.retrieve) directly on the event loop froze the whole app
    # for seconds — PROD logs showed nginx `/health` upstream timeouts
    # (110) exactly during this probe. All sync work now runs in a
    # worker thread via asyncio.to_thread.
    def _sync_probe() -> dict:
        import stripe
        stripe.api_key = key
        # Session 5 · 2026-02-09 diagnostic (item S5-D1): distinguish
        # "runtime override winning" (DB-persisted admin_settings key
        # hot-swapped into _RUNTIME_STRIPE_KEY) from "Emergent panel value
        # not propagated to os.environ → .env fallback fires" from
        # "wrong key configured entirely". NEVER exposes the key value —
        # only the loader attribution and prefix category. Enables the
        # founder to decide between "clear DB override / clear .env
        # fallback / restart pod" and "swap the key in the Emergent
        # panel or /admin/stripe-config".
        from services.stripe_client import _RUNTIME_STRIPE_KEY as _rk
        if _rk and key == _rk:
            key_source = "runtime_override_db"
        elif (os.environ.get("STRIPE_SECRET_KEY") or "").strip() == key:
            key_source = "os_environ:STRIPE_SECRET_KEY"
        elif (os.environ.get("STRIPE_API_KEY") or "").strip() == key:
            key_source = "os_environ:STRIPE_API_KEY"
        else:
            key_source = "dotenv_fallback"
        key_prefix = "sk_live" if key.startswith("sk_live_") else (
            "sk_test" if key.startswith("sk_test_") else "unknown"
        )
        acct = stripe.Account.retrieve()
        prices = stripe.Price.list(active=True, limit=5)
        # ── Iter 326 B · Per-price .recurring verification ──────────
        # Live evidence: founder's monthly checkout returned 400/502
        # ("needs valid recurring price IDs") because
        # /admin/architecture only verified the env var was SET, not
        # that each price actually had type=recurring. A monthly
        # price minted as type=one_time silently passed health and
        # only crashed at real user checkout time. Now: retrieve
        # each of the 6 configured price IDs and warn per-ID if
        # `.recurring` is missing or `.type != "recurring"`. Names
        # the offending env var in the warning so ops knows exactly
        # which one to rotate.
        price_env_names = [
            "STRIPE_STARTER_PRICE_ID",
            "STRIPE_PRO_PRICE_ID",
            "STRIPE_TEAM_PRICE_ID",
            "STRIPE_STARTER_ANNUAL_PRICE_ID",
            "STRIPE_PRO_ANNUAL_PRICE_ID",
            "STRIPE_TEAM_ANNUAL_PRICE_ID",
        ]
        env_price_map = {
            n: (os.environ.get(n) or "").strip() for n in price_env_names
        }
        missing_prices = [n for n, v in env_price_map.items() if not v]
        # Detect mode
        mode = "live" if key.startswith("sk_live_") else "test"
        summary = f"{mode.upper()} mode • {acct.business_profile.name if acct.business_profile else acct.id}"
        # Diagnostic tail — appears on ALL branches so founder can grep
        # a single line to identify the loader. `acct=…` reveals the
        # Stripe account id which is a public identifier (safe to log)
        # and is exactly what we need to compare against the known-
        # healthy preview account (acct_1TKUU90Exg9gU93t).
        diag = (
            f" [loader={key_source} key_prefix={key_prefix} "
            f"acct={acct.id}]"
        )
        if not acct.charges_enabled:
            return _result("stripe", "Stripe", "warn",
                           summary=f"{summary} (charges DISABLED)" + diag,
                           detail="Stripe account exists but cannot accept payments." + diag,
                           fix_hint="Complete onboarding at dashboard.stripe.com/account")
        if missing_prices:
            return _result("stripe", "Stripe", "warn",
                           summary=summary,
                           detail=f"{len(missing_prices)}/6 price env vars missing: {', '.join(missing_prices)}",
                           fix_hint="Set the missing STRIPE_*_PRICE_ID env vars")
        # Verify each configured price is truly `recurring`.
        one_time_offenders: list[str] = []
        retrieval_errors: list[str] = []
        for env_name, pid in env_price_map.items():
            try:
                p = stripe.Price.retrieve(pid)
                p_type = getattr(p, "type", None) or (p.get("type") if hasattr(p, "get") else None)
                p_recurring = getattr(p, "recurring", None) or (p.get("recurring") if hasattr(p, "get") else None)
                if p_type != "recurring" or not p_recurring:
                    one_time_offenders.append(f"{env_name}={pid} (type={p_type or 'unknown'})")
            except stripe.error.StripeError as se:
                retrieval_errors.append(f"{env_name}={pid} ({getattr(se, 'user_message', None) or str(se)[:60]})")
        if retrieval_errors:
            # Iter 351 — self-heal awareness. Checkout (Iter 335)
            # auto-discovers the live price when an env ID is stale,
            # so a rejected env ID is only revenue-blocking when
            # auto-discovery ALSO can't find an unambiguous match.
            # Verified live on prod: all 3 monthly plans checkout OK
            # via heal while the raw env IDs 404. Report honestly.
            _env_to_plan = {
                "STRIPE_STARTER_PRICE_ID":        "starter",
                "STRIPE_PRO_PRICE_ID":            "pro",
                "STRIPE_TEAM_PRICE_ID":           "team",
                "STRIPE_STARTER_ANNUAL_PRICE_ID": "starter_annual",
                "STRIPE_PRO_ANNUAL_PRICE_ID":     "pro_annual",
                "STRIPE_TEAM_ANNUAL_PRICE_ID":    "team_annual",
            }
            unhealed: list[str] = []
            healed_envs: list[str] = []
            try:
                from services.financials import _match_discovered_price
                _all = stripe.Price.list(active=True, limit=100,
                                         expand=["data.product"])
                _data = [dict(p) for p in (_all.data or [])]
                for err in retrieval_errors:
                    env_name = err.split("=", 1)[0]
                    plan = _env_to_plan.get(env_name)
                    if plan and _match_discovered_price(_data, plan):
                        healed_envs.append(env_name)
                    else:
                        unhealed.append(err)
            except Exception:                           # noqa: BLE001
                unhealed = retrieval_errors
            if not unhealed:
                return _result(
                    "stripe", "Stripe", "warn",
                    summary=summary + f" — {len(healed_envs)}/6 env price "
                            "IDs stale (checkout SELF-HEALS via "
                            "auto-discovery)",
                    detail="Stale env price IDs: " + ", ".join(healed_envs)
                           + ". Checkout works — Iter 335 auto-discovery "
                           "resolves the live price at runtime. Rotate the "
                           "env vars to remove the dependency on the heal.",
                    fix_hint="Stripe dashboard → Products → copy the live "
                             "monthly price IDs → update the stale "
                             "STRIPE_*_PRICE_ID env vars in the Emergent "
                             "deploy panel",
                )
            return _result("stripe", "Stripe", "broken",
                           summary=summary,
                           detail=f"Stripe rejected {len(retrieval_errors)}/6 price IDs "
                                  f"({len(unhealed)} NOT covered by checkout self-heal): "
                                  + " | ".join(unhealed),
                           fix_hint="Rotate the failing STRIPE_*_PRICE_ID env vars")
        if one_time_offenders:
            return _result("stripe", "Stripe", "warn",
                           summary=summary + f" — {len(one_time_offenders)}/6 price(s) are one_time not recurring",
                           detail="Subscription checkout will 400 on these: "
                                  + " | ".join(one_time_offenders),
                           fix_hint="Recreate the offending price(s) as recurring "
                                    "(dashboard.stripe.com → Products → New price → "
                                    "toggle 'Recurring'), then update the env var to the new price_id")
        return _result("stripe", "Stripe", "ok",
                       summary=summary,
                       detail=f"acct={acct.id} • charges enabled • {len(prices.data)} active prices • "
                              f"all 6 configured price IDs verified recurring" + diag)

    try:
        return await asyncio.to_thread(_sync_probe)
    except Exception as e:
        return _result("stripe", "Stripe", "broken",
                       summary="Stripe API rejected the key",
                       detail=str(e),
                       fix_hint="Rotate STRIPE_SECRET_KEY from dashboard.stripe.com/apikeys")


async def _probe_github_oauth() -> dict:
    cid = _safe_env("GITHUB_OAUTH_CLIENT_ID")
    csec = _safe_env("GITHUB_OAUTH_CLIENT_SECRET")
    redirect = _safe_env("GITHUB_REDIRECT_URI")
    if not (cid and csec):
        return _result("github_oauth", "GitHub OAuth", "missing",
                       summary="OAuth credentials not configured",
                       fix_hint="github.com/settings/developers → New OAuth App")
    if not redirect:
        return _result("github_oauth", "GitHub OAuth", "warn",
                       summary="Credentials set but GITHUB_REDIRECT_URI missing",
                       detail=f"client_id={cid[:8]}…",
                       fix_hint="Set GITHUB_REDIRECT_URI to https://auremcto.com/api/aurem-dev/github/oauth/callback")
    # We can't validate the secret without an OAuth code flow, but we
    # can at least verify GitHub's OAuth endpoint accepts our client_id.
    async with ext_client(
        "github",
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
    ) as c:
        r = await c.get(
            "https://github.com/login/oauth/authorize",
            params={"client_id": cid, "redirect_uri": redirect,
                    "state": "healthcheck"},
            follow_redirects=False,
        )
        # GitHub returns 302 for valid client_id, 404/error page for bad one.
        if r.status_code in (200, 302):
            return _result("github_oauth", "GitHub OAuth", "ok",
                           summary=f"client_id {cid[:10]}… accepted by GitHub",
                           detail=f"redirect → {redirect}")
        return _result("github_oauth", "GitHub OAuth", "broken",
                       summary=f"GitHub rejected client_id ({r.status_code})",
                       detail=r.text[:200],
                       fix_hint="Re-verify OAuth App at github.com/settings/developers")


async def _probe_tavily() -> dict:
    key = _safe_env("TAVILY_API_KEY")
    if not key:
        return _result("tavily", "Tavily Search", "missing",
                       summary="TAVILY_API_KEY not configured",
                       fix_hint="Get key at app.tavily.com")
    async with ext_client(
        "tavily",
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
    ) as c:
        r = await c.post(
            "https://api.tavily.com/search",
            json={"api_key": key, "query": "aurem healthcheck", "max_results": 1},
        )
        if r.status_code == 200:
            data = r.json()
            n = len(data.get("results") or [])
            return _result("tavily", "Tavily Search", "ok",
                           summary=f"Live • returned {n} result(s)",
                           detail="Web-search skill operational")
        if r.status_code == 401:
            return _result("tavily", "Tavily Search", "broken",
                           summary="Invalid API key",
                           detail=r.text[:200],
                           fix_hint="Rotate TAVILY_API_KEY at app.tavily.com")
        if r.status_code in (402, 429, 432):
            # ── Iter 326 A · Tavily 432 → warn (not broken) ─────────
            # HTTP 432 is Tavily's documented "plan usage limit
            # exceeded" code. Live evidence: `tvly-dev-*` free-tier
            # key returned {'detail':{'error':'This request exceeds
            # your plan's set usage limit.'}} — a soft top-up
            # prompt, not a critical outage. Classifier previously
            # only checked 402/429 so 432 fell through to `broken`
            # and painted /admin/architecture red.
            return _result("tavily", "Tavily Search", "warn",
                           summary=f"Credits exhausted or rate-limited ({r.status_code})",
                           detail=r.text[:200],
                           fix_hint="Top up at tavily.com/pricing")
        return _result("tavily", "Tavily Search", "broken",
                       summary=f"Unexpected HTTP {r.status_code}",
                       detail=r.text[:200])


async def _probe_firecrawl() -> dict:
    key = _safe_env("FIRECRAWL_API_KEY")
    if not key:
        return _result("firecrawl", "Firecrawl Scrape", "missing",
                       summary="FIRECRAWL_API_KEY not configured",
                       fix_hint="Get key at firecrawl.dev/app")
    # ── Iter 326 · Firecrawl diagnostic instrumentation ───────────
    # Founder request: capture per-probe latency + failure signature
    # so the next prod-side 20s timeout has a real fingerprint
    # instead of just "timeout after 20s". Key hash (sha256[:8])
    # only — full key never logged. Diagnostic-only, no behaviour
    # change to the probe result contract.
    import hashlib
    import time as _t
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    key_prefix = key[:6]                 # e.g. `fc-b13b`, safe to log
    t0 = _t.monotonic()
    diag: dict = {
        "key_hash":   key_hash,
        "key_prefix": key_prefix,
    }
    try:
        async with ext_client(
            "firecrawl",
            timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
        ) as c:
            r = await c.post(
                # 2026-12-10 Firecrawl v1 → v2; maxAge 0 keeps the probe
                # on the live path (v2 caches up to 2 days by default).
                "https://api.firecrawl.dev/v2/scrape",
                headers={"Authorization": f"Bearer {key}"},
                json={"url": "https://example.com", "formats": ["markdown"],
                      "maxAge": 0},
            )
    except httpx.TimeoutException as _te:
        diag["elapsed_ms"] = int((_t.monotonic() - t0) * 1000)
        diag["signature"]  = "timeout"
        diag["exception"]  = type(_te).__name__
        # Preserve existing _result() contract but attach `diag`
        # dict so callers logging to integration_health_history
        # capture the fingerprint.
        return _result("firecrawl", "Firecrawl Scrape", "broken",
                       summary=f"Timeout after {diag['elapsed_ms']}ms",
                       detail=f"key_hash={key_hash} prefix={key_prefix} — no upstream response",
                       fix_hint="Verify prod k8s FIRECRAWL_API_KEY value matches active Firecrawl account")
    except Exception as _ex:                              # noqa: BLE001
        diag["elapsed_ms"] = int((_t.monotonic() - t0) * 1000)
        diag["signature"]  = f"exception:{type(_ex).__name__}"
        return _result("firecrawl", "Firecrawl Scrape", "broken",
                       summary=f"{type(_ex).__name__} at {diag['elapsed_ms']}ms",
                       detail=f"key_hash={key_hash} prefix={key_prefix} — {str(_ex)[:120]}",
                       fix_hint="Check prod egress + k8s secret")
    diag["elapsed_ms"]  = int((_t.monotonic() - t0) * 1000)
    diag["status_code"] = r.status_code
    diag["body_prefix"] = (r.text or "")[:200]
    diag["signature"]   = f"http_{r.status_code}"
    if r.status_code == 200:
        data = r.json()
        ok = data.get("success", False)
        return _result("firecrawl", "Firecrawl Scrape",
                       "ok" if ok else "warn",
                       summary=f"Live • scraped example.com in {diag['elapsed_ms']}ms",
                       detail=f"success={ok} key_hash={key_hash} prefix={key_prefix}")
    if r.status_code == 401:
        return _result("firecrawl", "Firecrawl Scrape", "broken",
                       summary="Invalid API key",
                       detail=f"key_hash={key_hash} prefix={key_prefix} — {r.text[:150]}",
                       fix_hint="Rotate at firecrawl.dev/app")
    if r.status_code == 402:
        return _result("firecrawl", "Firecrawl Scrape", "warn",
                       summary="Credits exhausted",
                       detail=f"key_hash={key_hash} prefix={key_prefix} — {r.text[:150]}",
                       fix_hint="Top up at firecrawl.dev/pricing")
    return _result("firecrawl", "Firecrawl Scrape", "broken",
                   summary=f"HTTP {r.status_code} in {diag['elapsed_ms']}ms",
                   detail=f"key_hash={key_hash} prefix={key_prefix} — {r.text[:150]}")


async def _probe_resend() -> dict:
    key = _safe_env("RESEND_API_KEY")
    if not key:
        return _result("resend", "Resend Email", "missing",
                       summary="RESEND_API_KEY not configured",
                       fix_hint="Get key at resend.com/api-keys")
    async with ext_client(
        "resend",
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
    ) as c:
        r = await c.get(
            "https://api.resend.com/domains",
            headers={"Authorization": f"Bearer {key}"},
        )
        if r.status_code != 200:
            return _result("resend", "Resend Email", "broken",
                           summary=f"HTTP {r.status_code}",
                           detail=r.text[:200],
                           fix_hint="Rotate RESEND_API_KEY at resend.com/api-keys")
        domains = r.json().get("data", []) or []
        verified = [d for d in domains if d.get("status") == "verified"]
        from_email = os.environ.get("RESEND_FROM_EMAIL", "")
        if not verified:
            return _result("resend", "Resend Email", "warn",
                           summary="Key valid but 0 verified domains",
                           detail=f"Found {len(domains)} domains, none verified",
                           fix_hint="Verify aurem.live via DNS records in Resend dashboard")
        vlist = ", ".join(d.get("name") for d in verified)
        return _result("resend", "Resend Email", "ok",
                       summary=f"Live • {len(verified)} verified domain(s)",
                       detail=f"Domains: {vlist} • from={from_email!r}")


async def _probe_e2b() -> dict:
    key = _safe_env("E2B_API_KEY")
    if not key:
        return _result("e2b", "E2B Sandbox", "missing",
                       summary="E2B_API_KEY not configured",
                       fix_hint="Get key at e2b.dev")
    # Real sandbox spin-up. Tighter timeout (sandbox boot is fast but not instant).
    try:
        from e2b_code_interpreter import Sandbox
    except ImportError:
        return _result("e2b", "E2B Sandbox", "broken",
                       summary="e2b-code-interpreter SDK not installed",
                       fix_hint="pip install e2b-code-interpreter")
    # Iter 331 — the e2b SDK is synchronous (`e2b.api.client_sync` in
    # prod logs): a sandbox boot + run + kill (up to 15s+) directly on
    # the event loop blocked `/health` (prod nginx 110 timeouts at
    # 05:55:11→12 exactly during Sandbox.create). Sync work now runs
    # in a worker thread via asyncio.to_thread.
    def _sync_probe() -> dict:
        sbx = None
        try:
            sbx = Sandbox.create(api_key=key, timeout=15)
            ex = sbx.run_code("print(2+2)")
            logs = getattr(ex, "logs", None)
            out = ("".join(getattr(logs, "stdout", None) or [])).strip()
            if "4" not in out:
                return _result("e2b", "E2B Sandbox", "warn",
                               summary="Sandbox ran but output unexpected",
                               detail=f"stdout={out!r}")
            return _result("e2b", "E2B Sandbox", "ok",
                           summary=f"Live • sandbox {sbx.sandbox_id} executed Python",
                           detail="Real code execution operational")
        finally:
            if sbx is not None:
                try:
                    sbx.kill()
                except Exception:
                    pass

    try:
        return await asyncio.to_thread(_sync_probe)
    except Exception as e:
        msg = str(e)
        if "401" in msg or "Invalid" in msg.lower() or "auth" in msg.lower():
            return _result("e2b", "E2B Sandbox", "broken",
                           summary="Invalid API key",
                           detail=msg[:300],
                           fix_hint="Rotate E2B_API_KEY at e2b.dev")
        if "quota" in msg.lower() or "limit" in msg.lower():
            return _result("e2b", "E2B Sandbox", "warn",
                           summary="Quota/limit hit",
                           detail=msg[:300],
                           fix_hint="Upgrade plan at e2b.dev/pricing")
        return _result("e2b", "E2B Sandbox", "broken",
                       summary=f"Sandbox error: {type(e).__name__}",
                       detail=msg[:300])


async def _probe_sentry() -> dict:
    dsn = (os.environ.get("SENTRY_DSN") or "").strip()
    if not dsn:
        return _result("sentry", "Sentry Monitoring", "missing",
                       summary="SENTRY_DSN not configured",
                       fix_hint="sentry.io → Settings → Projects → Client Keys (DSN)")
    if not (dsn.startswith("https://") and ".ingest." in dsn and ".sentry.io/" in dsn):
        return _result("sentry", "Sentry Monitoring", "broken",
                       summary="DSN format invalid",
                       detail=f"got: {dsn[:80]}",
                       fix_hint="DSN must look like https://xxx@oXXX.ingest.us.sentry.io/XXX")
    # Sentry doesn't have a "validate DSN" API endpoint — best we can do is
    # confirm the SDK initialized cleanly on this process.
    try:
        # Iter 212m-230 — Read SENTRY_ACTIVE from services.app_state
        # (populated by main.py at boot) instead of `import main` —
        # this was the last remaining routers/services → main
        # circular-import edge that architecture_health kept flagging.
        from services.app_state import get_state as _svc_get_state
        active = bool(_svc_get_state("SENTRY_ACTIVE", False))
    except Exception:
        active = False
    if not active:
        return _result("sentry", "Sentry Monitoring", "warn",
                       summary="DSN set but SDK didn't initialize",
                       detail="Check backend logs for `Sentry init failed`",
                       fix_hint="Restart backend; verify _sentry_filter is defined before init")
    env = os.environ.get("SENTRY_ENV", "production")
    return _result("sentry", "Sentry Monitoring", "ok",
                   summary=f"Active • env={env}",
                   detail=f"DSN: …{dsn[-40:]}")


async def _probe_vercel() -> dict:
    key = _safe_env("VERCEL_API_TOKEN")
    if not key:
        # 2026-02-12 · Option B (founder-agreed): Vercel is NOT used for
        # prod hosting on auremcto.com (Cloudflare→Emergent origin, DNS
        # verified). The probe stays wired so if we bring Vercel back
        # in-scope later it lights up automatically. Until then, show
        # "disabled" to match the Supabase/Vercel-Platform convention
        # (intentional non-use, not a config oversight).
        return _result(
            "vercel", "Vercel Deploy",
            "disabled",
            summary="Disabled — VERCEL_API_TOKEN not configured (intentional)",
            detail=("Vercel is not used for prod hosting on auremcto.com "
                    "(traffic path: Cloudflare → Emergent). The probe "
                    "remains wired so setting VERCEL_API_TOKEN in "
                    "backend/.env will re-enable live health checks "
                    "automatically."),
            fix_hint=("Set VERCEL_API_TOKEN in backend/.env if bringing "
                      "Vercel back in-scope, OR delete _probe_vercel and "
                      "remove the vercel dep from the probe registry to "
                      "acknowledge the shelving."),
        )
    async with ext_client(
        "vercel",
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
    ) as c:
        r = await c.get(
            "https://api.vercel.com/v2/user",
            headers={"Authorization": f"Bearer {key}"},
        )
        if r.status_code != 200:
            return _result("vercel", "Vercel Deploy", "broken",
                           summary=f"HTTP {r.status_code}",
                           detail=r.text[:200],
                           fix_hint="Rotate token at vercel.com/account/tokens")
        user = r.json().get("user", {})
        return _result("vercel", "Vercel Deploy", "ok",
                       summary=f"Live • user {user.get('username','?')}",
                       detail=f"email={user.get('email','?')}")


async def _probe_supabase_platform() -> dict:
    """Iter 367 · Session 3 · Fix 4 — surface the silent no-op.

    `services/supabase_provisioner.py` is imported 24× and its cron
    sweeper (`supabase_sweeper.py`) runs at startup. But the whole
    module silently no-ops when SUPABASE_MANAGEMENT_TOKEN or
    SUPABASE_ORG_ID isn't set. Before this probe the admin dashboard
    would show Supabase as absent-but-fine; now it shows a REAL
    'disabled' state with the exact missing env var(s) named."""
    token = _safe_env("SUPABASE_MANAGEMENT_TOKEN")
    org   = _safe_env("SUPABASE_ORG_ID")
    missing = []
    if not token: missing.append("SUPABASE_MANAGEMENT_TOKEN")
    if not org:   missing.append("SUPABASE_ORG_ID")
    if missing:
        return _result(
            "supabase_platform", "Supabase Provisioner",
            "disabled",
            summary=f"Disabled — missing {', '.join(missing)}",
            detail=("services/supabase_provisioner.py imports 24 call "
                    "sites but every function silently returns without "
                    "provisioning when these are unset."),
            fix_hint=("Set both in backend/.env then restart backend, "
                      "OR delete supabase_provisioner + sweeper if the "
                      "feature is intentionally shelved."),
        )
    # Env is set — do a real reachability check via the org endpoint.
    async with ext_client(
        "supabase",
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
    ) as c:
        try:
            r = await c.get(
                f"https://api.supabase.com/v1/organizations/{org}",
                headers={"Authorization": f"Bearer {token}"},
            )
        except Exception as e:
            return _result("supabase_platform", "Supabase Provisioner",
                           "broken", summary=f"Network error: {type(e).__name__}",
                           detail=str(e)[:200])
        if r.status_code == 200:
            return _result("supabase_platform", "Supabase Provisioner", "ok",
                           summary=f"Live • org={org}")
        return _result("supabase_platform", "Supabase Provisioner", "broken",
                       summary=f"HTTP {r.status_code}",
                       detail=r.text[:200],
                       fix_hint="Rotate SUPABASE_MANAGEMENT_TOKEN")


async def _probe_vercel_platform() -> dict:
    """Iter 367 · Session 3 · Fix 4 — surface the silent no-op.

    `services/vercel_platform_deploy.py` (6 imports) implements the
    platform-scoped Vercel deploy path for Personal Track hosting.
    It silently returns error dicts when AUREM_VERCEL_PLATFORM_TOKEN
    isn't set — but the admin dashboard had no probe for THIS token
    (the existing `_probe_vercel` checks per-user `VERCEL_API_TOKEN`,
    a different key). Now the founder sees both."""
    token = _safe_env("AUREM_VERCEL_PLATFORM_TOKEN")
    team  = _safe_env("VERCEL_PLATFORM_TEAM_ID")
    missing = []
    if not token: missing.append("AUREM_VERCEL_PLATFORM_TOKEN")
    if not team:  missing.append("VERCEL_PLATFORM_TEAM_ID")
    if missing:
        return _result(
            "vercel_platform", "Vercel (Platform-scoped)",
            "disabled",
            summary=f"Disabled — missing {', '.join(missing)}",
            detail=("services/vercel_platform_deploy.py has 6 call "
                    "sites but silently returns error dicts when these "
                    "are unset. Personal Track hosting depends on it."),
            fix_hint=("Set both in backend/.env then restart, OR delete "
                      "vercel_platform_deploy.py if not planned."),
        )
    # Env set — reachability check against the platform team.
    async with ext_client(
        "vercel",
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
    ) as c:
        try:
            r = await c.get(
                f"https://api.vercel.com/v2/teams/{team}",
                headers={"Authorization": f"Bearer {token}"},
            )
        except Exception as e:
            return _result("vercel_platform", "Vercel (Platform-scoped)",
                           "broken", summary=f"Network error: {type(e).__name__}",
                           detail=str(e)[:200])
        if r.status_code == 200:
            return _result("vercel_platform", "Vercel (Platform-scoped)",
                           "ok", summary=f"Live • team={team}")
        return _result("vercel_platform", "Vercel (Platform-scoped)", "broken",
                       summary=f"HTTP {r.status_code}",
                       detail=r.text[:200],
                       fix_hint="Rotate AUREM_VERCEL_PLATFORM_TOKEN")


async def _probe_mongodb() -> dict:
    mongo_url = os.environ.get("MONGO_URL") or ""
    if not mongo_url:
        return _result("mongodb", "MongoDB", "missing",
                       summary="MONGO_URL not configured",
                       fix_hint="Set MONGO_URL in .env")
    try:
        from cto_services.db import get_db
        db = get_db()
        if db is None:
            return _result("mongodb", "MongoDB", "broken",
                           summary="Database client not initialised",
                           detail="cto_services.db.get_db() returned None",
                           fix_hint="Check main.py lifespan startup logs")
        # Real round-trip
        pong = await db.command("ping")
        ok = bool(pong.get("ok"))
        # Count a few key collections
        stats = {}
        for col in ("dev_users", "cto_tasks", "cto_payments", "chat_sessions"):
            try:
                stats[col] = await db[col].estimated_document_count()
            except Exception:
                stats[col] = -1
        return _result("mongodb", "MongoDB",
                       "ok" if ok else "warn",
                       summary=f"Live • {stats.get('dev_users','?')} users, {stats.get('cto_tasks','?')} tasks",
                       detail=f"ping={pong} • collections={stats}")
    except Exception as e:
        return _result("mongodb", "MongoDB", "broken",
                       summary=f"Connection failed: {type(e).__name__}",
                       detail=str(e),
                       fix_hint="Check MONGO_URL + network reachability")


async def _probe_emergent_llm() -> dict:
    """Confirms the EMERGENT_LLM_KEY credential is valid and funded.

    Cost-leak fix (2026-08-19): this ran unconditionally every
    `INTEGRATION_HEALTH_INTERVAL_SEC` (default 10 min), 24/7, via
    Claude Haiku 4.5 — a real, billed completion with zero user
    attribution and zero visibility in `ora_chat_usage` (bypassed the
    metering wrapper entirely). Founder decision: this check only
    needs to prove the KEY is alive/funded, not validate any specific
    customer-facing model (ORA's real chat/coding path uses
    GLM/LongCat/DeepSeek via OpenRouter, not this key) — so it's safe
    to run on the cheapest available model, always (idle or active),
    unlike the LongCat probe which HAD to keep testing its exact
    model. Switched to `gpt-5.4-mini` (cheapest per-token option
    reachable via this key). Now logged through `cost_tracker.log_call`
    under a `system:health_check` user_id so it's visible in the BI
    cockpit instead of invisible spend.
    """
    key = _safe_env("EMERGENT_LLM_KEY")
    if not key:
        return _result("emergent_llm", "Emergent LLM Key", "missing",
                       summary="EMERGENT_LLM_KEY not configured",
                       fix_hint="Profile → Universal Key in Emergent dashboard")
    model_name = "gpt-5.4-mini"
    # 2026-09-07 deploy-log fix — `emergentintegrations.LlmChat.send_message`
    # goes through LiteLLM's OpenAI provider, which was observed calling
    # the SYNCHRONOUS `litellm.completion()` and internally doing
    # `loop.run_until_complete(...)` on the calling thread (deploy logs:
    # "coroutine 'OpenAIChatCompletion.acompletion' was never awaited" +
    # `asyncio.runners.py run_until_complete`). Because this probe runs
    # on the SAME uvicorn worker loop as every other request, that call
    # blocked the entire event loop for its full duration — starving
    # concurrent requests (including the trivial `/health` liveness
    # probe) and producing the exact symptom reported: repeated nginx
    # "upstream timed out ... /health" + `_global_rate_limit_guard`
    # "RuntimeError: No response returned", which makes Kubernetes mark
    # the pod unhealthy and the deploy fail/restart-loop. Same isolation
    # pattern already used above for the Stripe probe's sync SDK calls
    # (`asyncio.to_thread` running its own fresh event loop) — runs this
    # entire call on a dedicated OS thread so nothing it does internally
    # can ever touch the main event loop again.
    #
    # 2026-09-09 deploy-log fix — the isolation above stops this call
    # from blocking the MAIN loop, but `_run()`'s outer
    # `asyncio.wait_for(coro, timeout=PROBE_TIMEOUT)` only cancels the
    # AWAIT — it cannot kill the underlying OS thread (Python threads
    # aren't cancellable). Deploy logs still showed the exact same
    # nginx `/health` timeout symptom recurring, correlated with a
    # fresh `[G20] Emergent LLM Key: Probe timed out after 20.0s`
    # incident: when OpenAI itself is slow, the orphaned thread keeps
    # running (however long the real call takes — seconds to minutes)
    # and keeps occupying a slot in the shared `to_thread` executor
    # pool the whole time, invisible to the "timed out" bookkeeping.
    # Repeated slow probes can pile up enough orphaned threads to
    # starve the pool other real work (e2b, Stripe) needs, adding to
    # the same CPU-burst pressure that starves /health on the 500m-CPU
    # prod pod. Fix: give `_inner()` its OWN internal timeout (via
    # `asyncio.wait_for` on ITS OWN fresh event loop, a few seconds
    # under `PROBE_TIMEOUT`) so the thread itself gives up and exits
    # promptly instead of being abandoned to run indefinitely.
    def _sync_send() -> str:
        import asyncio as _asyncio
        from emergentintegrations.llm.chat import LlmChat, UserMessage
        import uuid as _uuid

        async def _inner() -> str:
            chat = (
                LlmChat(api_key=key, session_id=f"healthcheck-{_uuid.uuid4().hex[:8]}",
                        system_message="Reply with exactly the word: OK")
                .with_model("openai", model_name)
                .with_params(max_tokens=10)  # gpt-5.4-mini only supports temperature=1 (default)
            )
            resp = await chat.send_message(UserMessage(text="ping"))
            return (resp or "").strip()

        return _asyncio.run(_asyncio.wait_for(_inner(), timeout=PROBE_TIMEOUT - 2.0))

    try:
        text = await asyncio.to_thread(_sync_send)
        try:
            from services.ora_chat.cost_tracker import log_call as _log_call
            await _log_call(
                user_id="system:health_check", session_id="integration_health_cron",
                route="admin_health_probe", model=model_name, temperature=1.0,
                input_tokens=15, output_tokens=max(len(text.split()), 1),
            )
        except Exception as _e:  # best-effort, never blocks the probe result
            logger.debug("emergent_llm probe cost-log failed: %r", _e)
        if "OK" in text.upper() or len(text) > 0:
            return _result("emergent_llm", "Emergent LLM Key", "ok",
                           summary=f"Live • {model_name} responded ({len(text)} chars)",
                           detail=f"reply: {text[:80]!r}")
        return _result("emergent_llm", "Emergent LLM Key", "warn",
                       summary="Empty reply",
                       detail=f"got: {text!r}")
    except Exception as e:
        msg = str(e)
        if "budget" in msg.lower() or "quota" in msg.lower() or "402" in msg:
            return _result("emergent_llm", "Emergent LLM Key", "warn",
                           summary="Budget exhausted",
                           detail=msg[:300],
                           fix_hint="Profile → Universal Key → Add Balance in Emergent dashboard")
        if "401" in msg or "invalid" in msg.lower():
            return _result("emergent_llm", "Emergent LLM Key", "broken",
                           summary="Key rejected",
                           detail=msg[:300],
                           fix_hint="Rotate EMERGENT_LLM_KEY from Emergent profile")
        return _result("emergent_llm", "Emergent LLM Key", "broken",
                       summary=f"LLM error: {type(e).__name__}",
                       detail=msg[:300])


async def _probe_openrouter() -> dict:
    key = _safe_env("OPENROUTER_API_KEY")
    if not key:
        return _result("openrouter", "OpenRouter (DeepSeek)", "missing",
                       summary="OPENROUTER_API_KEY not configured",
                       fix_hint="Get key at openrouter.ai/keys")
    async with ext_client(
        "openrouter",
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
    ) as c:
        r = await c.get(
            "https://openrouter.ai/api/v1/credits",
            headers={"Authorization": f"Bearer {key}"},
        )
        if r.status_code == 200:
            data = r.json().get("data") or {}
            total = float(data.get("total_credits") or 0)
            used = float(data.get("total_usage") or 0)
            remaining = total - used
            status = "ok"
            fix = ""
            if remaining < 1.0:
                status = "warn"
                fix = "Top up at openrouter.ai/credits"
            return _result("openrouter", "OpenRouter (DeepSeek)", status,
                           summary=f"${remaining:.2f} remaining (${used:.2f} used)",
                           detail=f"total_credits=${total:.2f}",
                           fix_hint=fix)
        if r.status_code == 401:
            return _result("openrouter", "OpenRouter (DeepSeek)", "broken",
                           summary="Invalid API key",
                           detail=r.text[:200],
                           fix_hint="Rotate at openrouter.ai/keys")
        return _result("openrouter", "OpenRouter (DeepSeek)", "broken",
                       summary=f"HTTP {r.status_code}",
                       detail=r.text[:200])


# ────────────────────────────────────────────────────────────────────────
# Public entry points
# ────────────────────────────────────────────────────────────────────────

# 2026-08-27 — prod `/health` 110-timeout hardening, round 3.
#
# MECHANISM — re-labeled per founder review (was over-confirmed):
#   CONFIRMED: nginx `/health` 110-timeout timestamps line up exactly
#   with this cron's serial probe-cycle CPU bursts (Stripe's 8
#   sequential calls, e2b's full sandbox boot+run+kill) — the probe
#   cycle IS the trigger.
#   LIKELY/UNCERTAIN (was previously stated as "GIL contention" —
#   over-confirmed): Stripe/e2b are I/O-bound network calls, and the
#   GIL releases during the network wait itself, so a specific GIL
#   deadlock is not well-supported by the evidence. Plain CPU/load
#   starvation on the sub-1-vCPU pod (response-parsing/TLS CPU work in
#   the to_thread worker competing with the event-loop thread for the
#   same fractional core) is at least as plausible as GIL contention.
#   Treat "why exactly it starves" as an open hypothesis, not a
#   finding — do not open a future "fix GIL contention" task off this
#   comment alone.
#
# CADENCE — one precise, reconciled number (was two disagreeing ones):
#   cron tick interval = INTEGRATION_HEALTH_INTERVAL_SEC, default 600s
#   (confirmed: unset in backend/.env, so the 600s default is live).
#   Healthy-steady-state cache TTL = 1800s = exactly 3 cron ticks
#   (1800 / 600 = 3, these reconcile — they were never meant to be two
#   different numbers, just under-explained in the prior report).
#   Detection latency for a NEW Stripe/e2b outage while previously
#   healthy: 0s (best case, outage starts right before the next real
#   probe) up to 1800s / 30 min (worst case, outage starts the instant
#   after a real probe just cached "ok"). This is the real, disclosed
#   monitoring blind window in the healthy steady state.
#
# ASYMMETRIC FIX (closes the "29 minutes of blindness" gap directly,
# instead of band-aiding it with a staleness indicator): only a
# healthy ("ok") result gets the long 1800s TTL — that's where the CPU
# win lives, since a healthy dependency changes rarely. A FAIL result
# (warn/broken/missing) gets a short 2-tick (1200s) TTL instead, so a
# genuinely down Stripe/e2b dependency is re-tested within ~20 min,
# not held stale for the full 30 — while still not re-triggering the
# full expensive burst on every single 10-min tick during an ongoing
# outage (that failing case is also the slow-timeout case, i.e. the
# worst time to re-burst every tick).
_HEAVY_PROBE_TTL_OK_S = 1800.0   # 3 ticks @ 600s — healthy steady state
_HEAVY_PROBE_TTL_FAIL_S = 1200.0  # 2 ticks @ 600s — re-test a real outage faster
_PROBE_CACHE: dict[str, tuple[float, dict]] = {}


def _cached_probe(fn: Callable[[], Awaitable[dict]]):
    async def _wrapped(force: bool = False) -> dict:
        now = time.time()
        cached = _PROBE_CACHE.get(fn.__name__)
        if not force and cached:
            cached_at, cached_result, cached_ttl = cached
            if (now - cached_at) < cached_ttl:
                r = dict(cached_result)
                r["checked_at"] = _now_iso()
                if not r.get("summary", "").endswith("(cached)"):
                    r["summary"] = f"{r.get('summary', '')} (cached)".strip()
                return r
        result = await fn()
        ttl = _HEAVY_PROBE_TTL_OK_S if result.get("status") == "ok" else _HEAVY_PROBE_TTL_FAIL_S
        _PROBE_CACHE[fn.__name__] = (now, result, ttl)
        return result
    return _wrapped


def _passthrough(fn: Callable[[], Awaitable[dict]]):
    """Uniform `force` kwarg on every probe entry (no-op for the 11
    uncached ones) so `run_all_probes_serial(force=True)` can bypass
    the cache on the two cached ones without special-casing the loop."""
    async def _wrapped(force: bool = False) -> dict:
        return await fn()
    return _wrapped


# Maps id → (display name, async probe fn, fix-hint fallback)
_PROBES: list[tuple[str, str, Callable[[], Awaitable[dict]]]] = [
    ("stripe",        "Stripe",                _cached_probe(_probe_stripe)),
    ("github_oauth",  "GitHub OAuth",          _passthrough(_probe_github_oauth)),
    ("emergent_llm",  "Emergent LLM Key", _passthrough(_probe_emergent_llm)),
    ("openrouter",    "OpenRouter (DeepSeek)", _passthrough(_probe_openrouter)),
    ("e2b",           "E2B Sandbox",           _cached_probe(_probe_e2b)),
    ("tavily",        "Tavily Search",         _passthrough(_probe_tavily)),
    ("firecrawl",     "Firecrawl Scrape",      _passthrough(_probe_firecrawl)),
    ("resend",        "Resend Email",          _passthrough(_probe_resend)),
    ("sentry",        "Sentry Monitoring",     _passthrough(_probe_sentry)),
    ("vercel",           "Vercel Deploy",               _passthrough(_probe_vercel)),
    ("supabase_platform","Supabase Provisioner",        _passthrough(_probe_supabase_platform)),
    ("vercel_platform",  "Vercel (Platform-scoped)",    _passthrough(_probe_vercel_platform)),
    ("mongodb",          "MongoDB",                     _passthrough(_probe_mongodb)),
]


async def run_all_probes_CONCURRENT_TEST_ONLY() -> list[dict]:
    """Run every probe CONCURRENTLY. TEST-ONLY — never call this from a
    live request/cron path.

    W3·2026-08 architectural decision: live probe paths must use
    `run_all_probes_serial()`. The concurrent 13-probe burst (Stripe,
    e2b sandbox boot, LLM completion, TLS x11...) starves a
    single-worker's event loop via GIL contention badly enough to fail
    Kubernetes' `/health` check — this happened TWICE in production
    (the periodic cron, then separately the admin cold-start path),
    both since fixed to call `run_all_probes_serial()` instead. This
    function is kept ONLY because tests want the fast concurrent
    variant and don't care about starving their own event loop. It
    refuses to run outside a pytest process so that gap can never
    reopen a third time from a new call site.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") is None:
        raise RuntimeError(
            "run_all_probes_CONCURRENT_TEST_ONLY() must never be called "
            "from live code — it starves the event loop and has already "
            "caused two production /health outages. Use "
            "run_all_probes_serial() instead."
        )
    coros = [_run(fn(), id_, name) for id_, name, fn in _PROBES]
    results = await asyncio.gather(*coros, return_exceptions=False)
    return list(results)


async def run_all_probes_serial(gap_s: float = 3.0, force: bool = False) -> list[dict]:
    """Iter 336b — probes ONE at a time with a yield gap between each.

    The concurrent 11-probe burst (TLS ×11 + LiteLLM tokenizer init +
    e2b sandbox + Stripe) starved the event loop past nginx's 1 s
    /health proxy timeout on the 500m-CPU prod pod — EVERY cron fire
    (10 min) flapped readiness, and the post-deploy health check hit
    that window and failed the deployment. Serializing spreads the CPU
    over ~30 s, keeping /health <1 s throughout. The cron (600 s
    interval) doesn't care about probe-cycle latency.

    2026-08-27 round 3: bumped gap_s 1.5 → 3.0 (see the CADENCE/
    MECHANISM comment above `_PROBES` for the reconciled numbers and
    the honest CONFIRMED/LIKELY split on why), paired with the
    asymmetric `_cached_probe()` TTL for the two heaviest probes.
    Total serial cycle ≈ 11 probes × 3.0s gap + individual probe
    latencies ≈ 33s + latencies (was reported as "~40s" — the gap
    alone is 33s; actual measured total was ~40s including probe
    latency, both consistent).

    `force=True` bypasses the cache entirely (used by the founder-
    facing "force re-probe now" admin action — grepped for every
    caller of this function; `routers/admin_ops_config.py`'s
    `POST /integrations/refresh` explicitly promises "each call
    actually hits all the external APIs", which the cache would have
    silently broken without this bypass)."""
    results = []
    for id_, name, fn in _PROBES:
        results.append(await _run(fn(force=force), id_, name))
        await asyncio.sleep(gap_s)
    return results


def summary_counts(results: list[dict]) -> dict:
    """Reduce a probe list to {ok, warn, broken, missing, disabled} counts.
    Iter 367 · Session 3 · Fix 4 — added `disabled` for silent-no-op
    integrations (Supabase provisioner, Vercel platform)."""
    out = {"ok": 0, "warn": 0, "broken": 0,
           "missing": 0, "disabled": 0, "total": len(results)}
    for r in results:
        s = r.get("status", "broken")
        if s in out:
            out[s] += 1
    return out
