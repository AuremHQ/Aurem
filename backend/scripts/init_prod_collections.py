"""
backend/scripts/init_prod_collections.py
========================================
Iter 116 — Idempotent collection bootstrap.

Why this exists:
  Production Atlas deploys to a fresh DB. Code paths that only WRITE
  to a collection (e.g. cto_payments, vanguard_audit) defer collection
  creation until the first write — meaning admin pages that READ those
  collections show empty / 404 / aggregate errors on a brand-new prod.

  This script touches every required collection so MongoDB materialises
  it, then creates the indexes the codebase depends on. Safe to run on
  every boot (lifespan startup) — every operation is idempotent.

Public API:
    await init_prod_collections(db) -> dict
        Returns {"created": [...], "indexed": [...], "errors": [...]}
"""
from __future__ import annotations

import logging
import time
from typing import Iterable

from pymongo.write_concern import WriteConcern

logger = logging.getLogger(__name__)

# 2026-08-26 — PROD deploy-log fix. Feature-flag seed-if-missing writes
# are best-effort/idempotent ($setOnInsert, upsert=True, run on every
# boot) — losing one on a primary failover is harmless, the next boot
# retries it. Default driver `w:"majority"` was observed timing out
# against the real prod Atlas cluster (`WTimeoutError` in deploy logs);
# `w=1` is safe for this non-critical seed write and resolves instantly
# on local sandbox Mongo too.
_BEST_EFFORT_WC = WriteConcern(w=1)

# Each tuple = (collection_name, [(keys_spec, options_dict), ...])
# keys_spec: list of (field, direction) tuples — same shape Motor expects
# options: passed verbatim to create_index (e.g. unique=True, expireAfterSeconds)
_BOOTSTRAP_SPEC: list[tuple[str, list[tuple[list, dict]]]] = [
    # Master Prompt Step B — token wallet. `_id` IS the user_id (wallets)
    # / idempotency_key (wallet_ledger) in both collections, so the
    # default `_id` index already gives the uniqueness services/wallet.py
    # depends on — these are purely secondary read-path indexes for the
    # reconcile job (B8) and admin lookups, not dedup constraints (so
    # they belong here, not services/db_indexes.py::ensure_dedup_indexes).
    ("wallets", [
        ([("updated_at", -1)], {}),
    ]),
    ("wallet_ledger", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("kind", 1), ("created_at", -1)],     {}),
        ([("run_id", 1)],                        {"sparse": True}),
    ]),
    # Master Prompt v2 Part 1.3 — refund/dispute flags for the (not yet
    # built) admin dashboard to surface: a top-up refund clawback that
    # exceeded the user's remaining balance (shortfall), a partial
    # subscription-invoice refund (log-only, no state change), or a
    # dispute freeze. `_id` is the idempotency_key (the Stripe event
    # id), so the default `_id` index already gives dedup — these are
    # purely secondary read-path indexes for the admin list view.
    ("billing_flags", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("flag_type", 1), ("resolved", 1)],   {}),
    ]),
    # 2026-10 — admin "reverse engineer this website" chat skill. `job_id`
    # IS the natural dedup key (start_job generates a fresh uuid-based
    # one per job and only ever upserts by it), so this is a secondary
    # read-path index for the "block a second concurrent job per admin"
    # check in routers/admin_rea.py and the chat-history poll-by-job-id
    # lookup, not a dedup constraint.
    ("rea_jobs", [
        ([("job_id", 1)],                          {"unique": True}),
        ([("requested_by", 1), ("status", 1)],     {}),
    ]),
    # Master Prompt v2 Part 2 — pricing engine. `pricing_versions._id` is
    # a monotonic version id (dedup is the default `_id` index); this
    # secondary index lets the "which version is effective now" lookup
    # (services/pricing_engine.py) avoid a full collection scan.
    # `action_cost_stats._id` is the wallet action key ("fix", "loop_run",
    # ...), so the default `_id` index already gives the one-row-per-
    # action uniqueness the daily rolling-average job depends on.
    ("pricing_versions", [
        ([("effective_from", -1)], {}),
    ]),
    ("action_cost_stats", []),
    # PART 3 (admin panel) — pricing_seq is a tiny single-doc atomic
    # counter (one row, _id="pricing_versions"); no secondary index
    # needed. pricing_audit_log is append-only, read by recency.
    # pricing_preview_used rows are single-use replay markers for the
    # margin-editor preview/confirm flow — TTL-expired automatically
    # well after the token itself would already be expired, so a
    # restart/migration never needs to sweep it by hand. fixed_costs
    # is tiny (a handful of rows), read by name; no secondary index.
    ("pricing_seq", []),
    ("pricing_audit_log", [
        ([("created_at", -1)], {}),
        ([("actor", 1)],        {}),
    ]),
    ("pricing_preview_used", [
        ([("used_at", 1)], {"expireAfterSeconds": 3600}),
    ]),
    ("fixed_costs", []),
    ("cto_payments", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("stripe_session_id", 1)],           {"sparse": True}),
        # iter438 — payments.py / pending_action.py / admin_payments.py look
        # a row up by `session_id`, not `stripe_session_id`, so the index
        # above never served them. Non-unique + sparse: a unique build
        # could fail on pre-existing duplicate rows and abort boot.
        ([("session_id", 1)],                  {"sparse": True}),
        ([("status", 1)],                       {}),
    ]),
    ("cto_support", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("status", 1)],                       {}),
        ([("ticket_id", 1)],                    {"unique": True, "sparse": True}),
    ]),
    ("cto_support_messages", [
        ([("ticket_id", 1), ("ts", 1)], {}),
        ([("user_id", 1)],              {}),
    ]),
    ("cto_token_grants", [
        ([("user_id", 1), ("granted_at", -1)], {}),
        ([("source", 1)],                       {}),
    ]),
    ("cto_vault_audit_log", [
        ([("user_id", 1), ("ts", -1)], {}),
        ([("action", 1)],              {}),
        ([("project_id", 1)],          {"sparse": True}),
    ]),
    ("referrals", [
        ([("referrer_id", 1)],                   {}),
        ([("referred_user_id", 1)],              {"sparse": True}),
        ([("status", 1)],                        {}),
        ([("created_at", -1)],                   {}),
    ]),
    ("vanguard_audit", [
        ([("ts_unix", -1)],          {}),
        ([("user_id", 1)],            {}),
        ([("project", 1)],            {}),
        ([("rule_triggered", 1)],     {}),
    ]),
    ("cto_automations", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("status", 1)],                       {}),
        ([("automation_id", 1)],                {"unique": True, "sparse": True}),
    ]),
    # Iter 212m-172 — project_plans collection removed together with
    # the /projects/plan + /projects/build Flow-B endpoints.  All
    # project state now lives exclusively in cto_projects.
    ("aurem_cto_unlock_requests", [
        ([("user_id", 1), ("ts", -1)], {}),
        ([("status", 1)],              {}),
        ([("email", 1)],               {"sparse": True}),
    ]),
    # Iter 121 — auditor found these large collections running on _id
    # only. chat_sessions (801 docs) is read on every chat-history load
    # via {user_id, updated_at}; without an index that's a full scan.
    # dev_users (297 docs) is the auth + admin search target; email
    # lookup is hot path.
    ("chat_sessions", [
        ([("user_id", 1), ("updated_at", -1)], {}),
        # NB: session_id is NOT made unique — historic data has at least
        # one legitimate test duplicate ("e2e-F12") and unique enforcement
        # would block new writes. Lookups by session_id still benefit
        # from the implicit _id-prefix.
    ]),
    ("dev_users", [
        ([("email", 1)],        {"unique": True, "sparse": True}),
        ([("user_id", 1)],      {"unique": True, "sparse": True}),
        ([("created_at", -1)],  {}),
    ]),
    ("cto_tasks", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("project_id", 1), ("created_at", -1)], {}),
        ([("task_id", 1)],     {"unique": True, "sparse": True}),
        ([("status", 1)],      {}),
    ]),
    ("cto_projects", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("project_id", 1)],  {"unique": True, "sparse": True}),
    ]),
    # 2026-12-06 — Aurem Deploy records (routers/aurem_deploy.py). Every read
    # is "this account's deploys of this project, newest first"; the unique
    # deploy_id lives in services/db_indexes.py::ensure_dedup_indexes.
    ("aurem_deploys", [
        ([("project_id", 1), ("user_id", 1), ("created_at", -1)], {}),
    ]),
    # Iter 123b — ORA skill usage analytics. The aggregation pipeline
    # in /admin/skills-usage groups by `tool` and filters by `ts`, so
    # both fields are indexed. Writes are fire-and-forget so the
    # workload is heavily write-skewed — keep indexes minimal.
    ("ora_skill_usage", [
        ([("ts", -1)],              {}),
        ([("tool", 1), ("ts", -1)], {}),
    ]),
    # Iter 140 — Feature flags (kill switches + canaries). Lookup
    # path is always by `flag` and the value is small, so a single
    # unique index covers all queries.
    ("feature_flags", [
        ([("flag", 1)],    {"unique": True}),
        ([("enabled", 1)], {}),
    ]),
    # ─────────────────────────────────────────────────────────────
    # Iter 212m-70 — Database performance audit.
    # 12 hot collections caught by the audit that were running on _id
    # only.  Every collection here is referenced by .find / .find_one
    # in routers/services at least twice and was triggering a full
    # collection scan on every read.  Adding these indexes flips the
    # query plan from COLLSCAN to IXSCAN — 10-100× speed-up.
    # ─────────────────────────────────────────────────────────────
    ("github_connections", [
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("user_id", 1), ("github_user", 1)], {"sparse": True}),
    ]),
    ("aurem_cto_deploy_runs", [
        ([("user_id", 1), ("created_at", -1)],    {}),
        ([("project_id", 1), ("created_at", -1)], {"sparse": True}),
        ([("status", 1)],                          {}),
        # iter438 — routers/deploy.py updates a run by `run_id`.
        ([("run_id", 1)],                          {"sparse": True}),
    ]),
    # iter438 — onboarding_first_scan.py reads this on every new-user
    # onboarding step (3 find_one by project_id).
    ("first_scan_results", [
        ([("project_id", 1)], {}),
    ]),
    # iter440 — routers/team_management.py looks a pending invite up by
    # `invite_token` (preview + accept). Sparse: the field is $unset on
    # accept. Not unique on purpose (could fail on old duplicate rows).
    ("team_members", [
        ([("invite_token", 1)], {"sparse": True}),
    ]),
    ("api_keys", [
        ([("user_id", 1)],            {}),
        ([("key_hash", 1)],           {"unique": True, "sparse": True}),
        ([("provider", 1)],           {}),
    ]),
    ("user_seo_claims", [
        ([("user_id", 1)],            {}),
        ([("domain", 1)],             {"unique": True, "sparse": True}),
        ([("status", 1)],             {}),
    ]),
    ("thinking_hints", [
        ([("user_id", 1), ("ts", -1)], {}),
        ([("project_id", 1)],          {"sparse": True}),
    ]),
    ("thinking_hints_config", [
        ([("user_id", 1)], {"unique": True, "sparse": True}),
    ]),
    # onboarding_projects removed from init on 2026-02-Session-5: the
    # collection had readers but zero writers, so all reads always
    # returned None. Callers now hit `cto_projects` (single source of
    # truth). Re-add here if a real onboarding writer is introduced.
    ("founder_offer", [
        ([("user_id", 1)], {"unique": True, "sparse": True}),
        ([("email", 1)],   {"sparse": True}),
    ]),
    ("cto_maxx_usage", [
        ([("user_id", 1), ("ts", -1)],          {}),
        ([("project_id", 1), ("ts", -1)],       {"sparse": True}),
    ]),
    ("cto_codebase_index", [
        ([("project_id", 1), ("path", 1)], {"unique": True, "sparse": True}),
        ([("project_id", 1), ("ts", -1)],  {}),
    ]),
    ("topup_alerts", [
        ([("user_id", 1)],          {}),
        ([("triggered_at", -1)],    {}),
        ([("alert_key", 1)],        {"unique": True, "sparse": True}),
    ]),
    # 2026-08-22 — unique index closes the race the testing agent
    # flagged: a concurrent double-delivery of the SAME Stripe
    # `invoice.payment_failed` event could otherwise slip two emails
    # past the find-then-insert dedup check in
    # services/payment_recovery_email.py before either audit row lands.
    ("payment_recovery_emails", [
        ([("invoice_id", 1)], {"unique": True, "sparse": True}),
        ([("user_id", 1)],    {}),
    ]),
    ("payment_recovered_emails", [
        ([("invoice_id", 1)], {"unique": True, "sparse": True}),
        ([("user_id", 1)],    {}),
    ]),
    ("project_graphs", [
        ([("project_id", 1)], {"unique": True, "sparse": True}),
    ]),
    ("ora_patterns", [
        ([("pattern_type", 1), ("ts", -1)], {}),
        ([("user_id", 1)],                   {"sparse": True}),
    ]),
    # QA-Hardening (Feb 2026) — code-review LOW #4.
    # maybe_log_ora_escalation runs `count_documents({"user_id":
    # uid, "ts": {"$gte": cutoff}})` on every low-confidence AUREM
    # reply to enforce the hourly-cap gate. Without this compound
    # index the query is a full collection scan that grows linearly
    # with every logged sample. The cap-check itself bounds writes,
    # but the READ has no such bound.
    ("ora_learning_logs", [
        ([("user_id", 1), ("ts", -1)], {}),
    ]),
    ("onboarding_emails", [
        # Batched eligibility lookup uses {user_id $in [...], campaign, stage}.
        # Not unique — historic rows have one legitimate duplicate per
        # campaign/stage pair from retry attempts, so we keep it as a
        # plain compound index that still satisfies the query planner.
        ([("user_id", 1), ("campaign", 1), ("stage", 1)], {}),
        ([("sent_at", -1)], {"sparse": True}),
    ]),
    # ─────────────────────────────────────────────────────────────
    # Iter 212m-190 (Directive Session 1 · Part E) — Scan backlog +
    # notification-strip persistence.
    #
    # cto_open_findings: canonical store for UNFIXED critical/high
    # findings across scans (Vanguard, Bug Hunt, Health, HTTP headers,
    # Docker CIS). Powers:
    #   • The scan-status strip's "30-day idle" backlog reminder
    #   • The Review-findings drawer
    #   • Auto-archive after 4 exposures ("aged-out" status)
    # Distinct from `cto_fixed_findings` (post-fix audit trail).
    #
    # Schema:
    #   { user_id, project_id, finding_id,
    #     category, severity ("critical"|"high"|"medium"|"low"),
    #     rule_id, file, line, title, message, fix_hint,
    #     status ("open"|"snoozed"|"fixed"|"aged-out"),
    #     first_seen_at, last_seen_at,
    #     exposure_count (int, caps at 4),
    #     last_exposed_at, snoozed_until }
    # ─────────────────────────────────────────────────────────────
    ("cto_open_findings", [
        # Hot path: dashboard + strip both filter by user + project +
        # status, sorted by severity/age. This composite covers those.
        ([("user_id", 1), ("project_id", 1), ("status", 1)], {}),
        # Per-finding upsert key. Sparse because pre-existing rows in
        # test fixtures may lack a canonical finding_id.
        ([("user_id", 1), ("project_id", 1), ("finding_id", 1)],
         {"unique": True, "sparse": True}),
        # Backlog-reminder scheduler query: findings idle 30+ days.
        ([("last_seen_at", 1), ("status", 1)], {}),
        # Severity dashboards.
        ([("severity", 1), ("last_seen_at", -1)], {}),
    ]),
    # cto_notification_dismissals: strip "X" (dismiss) persistence.
    # DB-backed (not sessionStorage) so a dismiss carries across
    # devices / logout+login.
    #
    # Schema:
    #   { user_id, project_id, finding_batch_id, dismissed_at,
    #     expires_at }   # 24 h TTL — see index below.
    ("cto_notification_dismissals", [
        # Fast lookup for "is this batch dismissed right now?"
        ([("user_id", 1), ("project_id", 1), ("finding_batch_id", 1)],
         {"unique": True, "sparse": True}),
        # TTL: MongoDB will delete docs automatically after
        # expires_at, so we don't accumulate stale dismissals forever.
        # `expireAfterSeconds=0` means "delete when expires_at is in
        # the past" — the doc supplies the actual timestamp.
        ([("expires_at", 1)], {"expireAfterSeconds": 0}),
    ]),
    # ── Release It! Steady State pattern — loop-machinery collections ──
    #
    # Every one of these grows monotonically with production traffic
    # and had NO TTL prior to this iter. Retention tiers:
    #   • runtime-only    (7 d):   loop_events, loop_locks, loop_failures
    #   • task history    (365 d): loop_sessions — Privacy Policy §8
    #     ("Task history: 12 months rolling"). Was wrongly 30d until
    #     2026-08-20's retention-promises audit found the mismatch —
    #     live index fixed via collMod (no data loss), this source
    #     value corrected to match so fresh environments start right.
    #   • analytics feed  (90 d):  loop_verification_log, loop_run_log
    #   • error logs      (90 d):  loop_errors, frontend_errors —
    #     Privacy Policy §8 ("Error logs: 90 days"), added 2026-08-20.
    #
    # Uses `created_at` (or `updated_at` where the collection tracks
    # the last event more meaningfully) with `expireAfterSeconds` >0,
    # NOT the expires_at pattern above — these rows don't carry an
    # explicit expiry field, so we use age-since-creation.
    ("loop_events", [
        ([("loop_id", 1), ("created_at", 1)], {}),
        ([("created_at", 1)], {"expireAfterSeconds": 7 * 24 * 3600}),
    ]),
    ("loop_locks", [
        ([("project_id", 1), ("user_id", 1)],
         {"unique": True, "sparse": True}),
        ([("acquired_at", 1)], {"expireAfterSeconds": 7 * 24 * 3600}),
    ]),
    ("loop_failures", [
        # 2026-09-08 deploy-log fix: production Atlas already has this
        # exact key pattern under a hand-picked name `ix_loop_fail_window`
        # (predates this script using auto-generated names). Without an
        # explicit matching `name` here, every boot's create_index call
        # collides with it (Mongo error code 85, "Index already exists
        # with a different name") — caught as a harmless no-op, but it
        # fires on every single boot. Naming it explicitly makes the
        # call genuinely idempotent against Atlas. (Local sandbox Mongo
        # has no pre-existing index here, so this never reproduced there.)
        ([("project_id", 1), ("user_id", 1), ("occurred_at", -1)],
         {"name": "ix_loop_fail_window"}),
        # Same class of name mismatch as above — Atlas/this sandbox's
        # existing TTL index here is named `ttl_occurred_at`, not the
        # auto-generated `occurred_at_1` the retry-drop fallback below
        # assumes, so that fallback was failing with "index not found"
        # every boot too. Naming it explicitly fixes both at once.
        ([("occurred_at", 1)],
         {"expireAfterSeconds": 7 * 24 * 3600, "name": "ttl_occurred_at"}),
    ]),
    ("loop_sessions", [
        ([("loop_id", 1)], {"unique": True, "sparse": True}),
        ([("user_id", 1), ("updated_at", -1)], {}),
        ([("project_id", 1), ("state", 1)], {}),
        ([("updated_at", 1)], {"expireAfterSeconds": 365 * 24 * 3600}),
    ]),
    ("loop_verification_log", [
        ([("loop_id", 1), ("created_at", -1)], {}),
        ([("origin", 1), ("verdict", 1)], {}),
        ([("created_at", 1)], {"expireAfterSeconds": 90 * 24 * 3600}),
    ]),
    ("loop_run_log", [
        ([("loop_id", 1)], {"unique": True, "sparse": True}),
        ([("user_id", 1), ("created_at", -1)], {}),
        ([("created_at", 1)], {"expireAfterSeconds": 90 * 24 * 3600}),
    ]),
    # Phase 1 (ORA speed plan): per-file EXECUTE checkpoints, flag
    # LOOP_CHECKPOINT_RESUME. Runtime-only, so 7 d like loop_events.
    ("loop_checkpoints", [
        ([("loop_id", 1), ("user_id", 1), ("path", 1)], {"unique": True}),
        ([("created_at", 1)], {"expireAfterSeconds": 7 * 24 * 3600}),
    ]),
    ("loop_errors", [
        ([("timestamp", 1)], {"expireAfterSeconds": 90 * 24 * 3600}),
    ]),
    ("frontend_errors", [
        ([("last_seen_at", 1)], {"expireAfterSeconds": 90 * 24 * 3600}),
    ]),
]

# Bootstrap sentinel — written then removed so collection materialises.
_SENTINEL_KEY  = "_init_prod_sentinel"
_SENTINEL_VAL  = "iter116-bootstrap"


async def _materialise(db, name: str) -> bool:
    """Force-create a collection by writing + deleting a sentinel doc.
    Returns True if we actually touched it (created or re-touched)."""
    try:
        existing = await db.list_collection_names()
        if name in existing:
            return False  # already there
        coll = db[name].with_options(write_concern=_BEST_EFFORT_WC)
        await coll.insert_one({_SENTINEL_KEY: _SENTINEL_VAL,
                               "ts": time.time()})
        await coll.delete_one({_SENTINEL_KEY: _SENTINEL_VAL})
        return True
    except Exception as e:
        logger.warning("materialise %s failed: %r", name, e)
        return False


async def _ensure_indexes(db, name: str,
                          specs: Iterable[tuple[list, dict]]) -> int:
    n = 0
    # 2026-08-26 — BUG FIX: this loop was the one `create_index` path
    # in the file NOT using `_BEST_EFFORT_WC` (every other write here
    # already does — see the feature_flags seed below). Live evidence:
    # `create_index ora_skill_usage [('tool', 1), ('ts', -1)] failed:
    # WTimeoutError` on majority write concern during production boot
    # — same class of bug already fixed elsewhere in this file/
    # health_notifier.py. Index creation is idempotent and best-effort
    # by design (see the IndexOptionsConflict/IndexKeySpecsConflict
    # handling below) — it should never block boot on a slow majority
    # ack.
    coll = db[name].with_options(write_concern=_BEST_EFFORT_WC)
    for keys, opts in specs:
        opts = opts or {}
        try:
            await coll.create_index(keys, **opts)
            n += 1
        except Exception as e:                                # noqa: BLE001
            # Iter 282 follow-up — when we're trying to add a TTL
            # (expireAfterSeconds) and a plain index on the same
            # single key already exists under the default name,
            # MongoDB raises IndexOptionsConflict. Drop the conflicting
            # index and retry ONCE so TTL bootstrap is idempotent
            # across environments that were provisioned before TTL
            # was declared.
            if (
                "expireAfterSeconds" in opts
                and len(keys) == 1
                and "IndexOptionsConflict" in repr(e)
            ):
                field, _direction = keys[0]
                default_name = f"{field}_1"
                try:
                    await coll.drop_index(default_name)
                    await coll.create_index(keys, **opts)
                    logger.info(
                        "index_conflict_resolved: %s dropped %s, "
                        "recreated with expireAfterSeconds=%s",
                        name, default_name, opts["expireAfterSeconds"],
                    )
                    n += 1
                    continue
                except Exception as inner:                    # noqa: BLE001
                    logger.warning(
                        "TTL retry after drop failed for %s.%s: %r",
                        name, default_name, inner,
                    )
            # Iter 366 — pre-existing indexes with different names /
            # sparse flags (from earlier iters) are functionally
            # equivalent; treat as idempotent no-op (INFO not WARNING)
            # so the deployer doesn't flag them as blocking errors.
            emsg = repr(e)
            if ("IndexKeySpecsConflict" in emsg
                or "Index already exists with a different name" in emsg
                or "IndexOptionsConflict" in emsg):
                logger.info(
                    "create_index %s %r idempotent no-op: %s",
                    name, keys, str(e)[:180],
                )
            else:
                logger.warning("create_index %s %r failed: %r", name, keys, e)
    return n


_LAST_BOOTSTRAP: dict | None = None


def get_last_bootstrap() -> dict | None:
    """Return the result of the most recent init_prod_collections call,
    or None if it hasn't been called yet this process."""
    return _LAST_BOOTSTRAP


async def init_prod_collections(db) -> dict:
    """Idempotent bootstrap. Safe to call on every boot."""
    from datetime import datetime, timezone
    out = {"created": [], "indexed": [], "errors": [], "ts": datetime.now(timezone.utc).isoformat()}
    if db is None:
        out["errors"].append("db is None")
        global _LAST_BOOTSTRAP
        _LAST_BOOTSTRAP = out
        return out
    for name, idx_specs in _BOOTSTRAP_SPEC:
        try:
            if await _materialise(db, name):
                out["created"].append(name)
            count = await _ensure_indexes(db, name, idx_specs)
            if count:
                out["indexed"].append(f"{name}:{count}")
        except Exception as e:
            out["errors"].append(f"{name}: {type(e).__name__}: {e}")
            logger.warning("init_prod_collections %s failed: %r", name, e)
    # Iter 140 → Iter 328 · #11 — per-flag idempotent seed.
    #
    # HISTORY: The original implementation used
    # `insert_many(if collection empty)`. That guard caused a silent
    # data-migration bug: once production had ANY flag, subsequent
    # additions to this seed list never propagated to prod, so newly
    # added flags (e.g. `integration_health_cron`) were absent from the
    # admin UI while the code that read them was live. Discovered when
    # the founder found the cron kill-switch flag missing from
    # /admin/feature-flags on prod despite being in code.
    #
    # FIX: Per-flag `update_one($setOnInsert, upsert=True)`. This
    # guarantees:
    #   1. Missing flags get inserted with the seed defaults.
    #   2. Existing flags — including any founder-toggled `enabled`
    #      state — are NEVER touched by boot. `$set` would silently
    #      wipe a founder's manual OFF toggle on every restart; that's
    #      the exact silent-state-loss class we're eliminating.
    #   3. Idempotent — safe to run on every boot.
    _SEED_FLAGS = [
        {"flag": "new_analytics_v2", "enabled": True,
         "tier_allowlist": [], "user_allowlist": [],
         "description": "New product analytics dashboard"},
        {"flag": "maxx_mode_beta", "enabled": True,
         "tier_allowlist": ["pro", "team", "founder"],
         "user_allowlist": [],
         "description": "Maxx dual-model review mode"},
        {"flag": "parallel_agents", "enabled": True,
         "tier_allowlist": ["pro", "team", "founder"],
         "user_allowlist": [],
         "description": "3-agent parallel task execution"},
        {"flag": "chrome_extension_beta", "enabled": False,
         "tier_allowlist": [], "user_allowlist": [],
         "description": "Chrome extension side panel (beta)"},
        {"flag": "integration_health_cron", "enabled": True,
         "tier_allowlist": [], "user_allowlist": [],
         "description": "Periodic integration health probe (default: 10 min). Toggle OFF to pause runtime without a restart."},
        {"flag": "github_bulk_revoke_live_verified", "enabled": False,
         "tier_allowlist": [], "user_allowlist": [],
         "description": "Master kill-switch for the admin bulk GitHub-App revoke tool (/admin/github/bulk-revoke). OFF until the drill-repo live verify (U1-U6: real DELETE /app/installations/{id} behavior) is CONFIRMED against a disposable installation — see GITHUB_BULK_REVOKE_DRILL_VERIFY.md. Flip ON only after that live test."},
        {"flag": "kit_apply_enabled", "enabled": False,
         "tier_allowlist": [], "user_allowlist": [],
         "description": "Master kill-switch for the Visibility Kit's Apply button (POST /visibility/projects/{id}/apply — opens a real PR via the ship-via-PR/R9 path). OFF until R9 is proven live on production (a real ship completing PR->merge->Live, not just the R9 flag being on) — see LOOP-STATE.md R9 carry-forward note. Flip ON only after that proof. Per-request live-proof: `kit_apply_enabled()` in services/seo/kit_engine.py enables Apply when verify_kit_live() finds a Kit marker on the project's live URL, and records the proof in kit_live_proofs."},
    ]
    inserted_flags: list[str] = []
    for _spec in _SEED_FLAGS:
        _fname = _spec["flag"]
        try:
            res = await db.feature_flags.with_options(
                write_concern=_BEST_EFFORT_WC,
            ).update_one(
                {"flag": _fname},
                {"$setOnInsert": _spec},
                upsert=True,
            )
            if getattr(res, "upserted_id", None) is not None:
                inserted_flags.append(_fname)
        except Exception as e:
            out["errors"].append(
                f"feature_flags seed {_fname}: {type(e).__name__}: {e}"
            )
            logger.warning(
                "feature_flags seed %s failed: %r", _fname, e
            )
    if inserted_flags:
        out["created"].append(
            f"feature_flags:inserted({','.join(inserted_flags)})"
        )
    logger.info("init_prod_collections done — created=%d, indexed=%d, errors=%d",
                len(out["created"]), len(out["indexed"]), len(out["errors"]))
    _LAST_BOOTSTRAP = out
    return out
