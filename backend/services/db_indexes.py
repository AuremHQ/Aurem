"""
services/db_indexes.py — G6 · DB dedup constraints (Iter 366)

Central place for the Mongo unique indexes that guarantee no dup rows
sneak in at write time. Called once on lifespan startup — idempotent,
skips if the index already exists.

Indexes shipped:
  - `topup_alerts`   : `integration_id`         → dedupe critical banner
  - `incidents`      : `source_key + status`    → dedupe open incidents
  - `dev_users`      : `email` (case-insensitive) → dup-signup safety net
  - `chat_sessions`  : `user_id + session_id`   → chat replay integrity
  - `funnel_events`  : `(user_id, event_type)`  where event_type in
                       `("signup_completed", "first_chat_sent",
                         "first_loop_started", "first_task_shipped")`
                       — one row per lifetime "first" event per user.
  - `email_verifications` : `token`  (2026-08-20, G6 scoped-pass 2 —
                       single-use verification token had no DB backstop)
  - `oauth_states`   : `state`       (2026-08-20, G6 scoped-pass 2 —
                       OAuth 2.1/GitHub CSRF nonce had no DB backstop)
  - `oauth_codes`    : `code`        (2026-08-20, G6 scoped-pass 2 —
                       PKCE auth code had no DB backstop beyond its TTL)
  See /app/memory/G6_DEDUP_SCOPE_2026-08-20.md — full ~130-collection
  sweep is still a separate future pass, this only closed the 3 gaps
  found in that pass.

All best-effort — failure to install one index MUST NOT crash the
lifespan (that would take the whole app down for a startup-time DB
hiccup).
"""
from __future__ import annotations

import logging
import time
from typing import List

from pymongo import ASCENDING
from pymongo.errors import OperationFailure

logger = logging.getLogger("aurem.db_indexes")


def _index_keys_match(actual, expected) -> bool:
    """Mongo index key order is semantic; dict equality is insufficient."""
    try:
        return list(actual.items()) == list(dict(expected).items())
    except (AttributeError, TypeError, ValueError):
        return False


async def ensure_dedup_indexes(db) -> List[dict]:
    """Return a list of {collection, index_name, created: bool} rows so
    the caller can log which ones actually got made vs already existed."""
    if db is None:
        return []

    results: List[dict] = []

    async def _mk(coll: str, keys, name: str, unique: bool = True,
                  partial=None) -> None:
        try:
            kwargs = {"name": name, "unique": unique, "background": True}
            if partial is not None:
                kwargs["partialFilterExpression"] = partial
            await db[coll].create_index(keys, **kwargs)
            results.append({"collection": coll, "name": name, "ok": True})
            logger.info("[G6] ensured index %s on %s", name, coll)
        except OperationFailure as e:
            # An index conflict is only success when the live index is
            # demonstrably equivalent. Codes 68/85/86 alone do not prove
            # that the requested uniqueness/partial filter is installed.
            if getattr(e, "code", None) in (68, 85, 86):
                try:
                    existing = await db[coll].list_indexes().to_list(length=None)
                    actual = next((idx for idx in existing
                                   if idx.get("name") == name), None)
                    compatible = bool(
                        actual
                        and _index_keys_match(actual.get("key", {}), keys)
                        and bool(actual.get("unique", False)) == unique
                        and actual.get("partialFilterExpression") == partial
                    )
                    if compatible:
                        results.append({"collection": coll, "name": name,
                                        "ok": True, "existed": True})
                        logger.debug("[G6] verified existing index %s on %s",
                                     name, coll)
                    else:
                        results.append({
                            "collection": coll, "name": name, "ok": False,
                            "error": "existing index does not match requested keys/options",
                        })
                        logger.error(
                            "[G6] existing index %s on %s is incompatible",
                            name, coll,
                        )
                except Exception as verify_error:  # noqa: BLE001
                    results.append({
                        "collection": coll, "name": name, "ok": False,
                        "error": "could not verify conflicting index: "
                                 + str(verify_error)[:160],
                    })
                    logger.warning(
                        "[G6] could not verify index %s on %s: %r",
                        name, coll, verify_error,
                    )
            else:
                results.append({"collection": coll, "name": name, "ok": False,
                                "error": str(e.details or e)[:200]})
                logger.warning("[G6] index creation failed for %s on %s: %r",
                               name, coll, e)
        except Exception as e:                          # noqa: BLE001
            results.append({"collection": coll, "name": name, "ok": False,
                             "error": str(e)[:200]})
            logger.warning("[G6] failed to create %s on %s: %r", name, coll, e)

    # 1) Dedup Stripe/Tavily/etc critical-alert banner rows.
    await _mk("topup_alerts", [("integration_id", ASCENDING)],
              "uniq_integration_id", unique=True,
              partial={"integration_id": {"$exists": True, "$type": "string"}})

    # 2) One open incident per source_key (matches incident_log.upsert_incident).
    await _mk("incidents",
              [("source_key", ASCENDING), ("status", ASCENDING)],
              "uniq_open_source_key", unique=True,
              partial={"status": "open",
                        "source_key": {"$exists": True, "$type": "string"}})

    # 3) Signup email uniqueness (existing code already checks, but a
    # DB-level constraint is the belt-and-suspenders belt).
    await _mk("dev_users", [("email", ASCENDING)],
              "uniq_email", unique=True,
              partial={"email": {"$exists": True, "$type": "string"}})

    # 4) Chat session (user_id, session_id) — protects the turn-index
    # replay path against a duplicate-session write.
    await _mk("chat_sessions",
              [("user_id", ASCENDING), ("session_id", ASCENDING)],
              "uniq_user_session", unique=True,
              partial={"session_id": {"$exists": True, "$type": "string"}})

    # 5) Funnel "first_*" events — exactly one row per user per event
    # type. Reinforces the find_one_and_update pattern in chat/loop.
    await _mk("funnel_events", [("user_id", ASCENDING),
                                 ("event_type", ASCENDING)],
              "uniq_first_event", unique=True,
              partial={"event_type": {"$in": [
                  "signup_completed",   "first_chat_sent",
                  "first_loop_started", "first_task_shipped",
              ]}})

    # 6) Email-verification token — single-use, previously only
    # de-duped by app-level invalidation logic (services/verification_email.py).
    await _mk("email_verifications", [("token", ASCENDING)],
              "uniq_token", unique=True,
              partial={"token": {"$exists": True, "$type": "string"}})

    # 7) OAuth CSRF state nonce (github_app.py / github_oauth.py).
    await _mk("oauth_states", [("state", ASCENDING)],
              "uniq_state", unique=True,
              partial={"state": {"$exists": True, "$type": "string"}})

    # 8) OAuth 2.1 PKCE auth code — already TTL-purged via expires_at,
    # this adds a uniqueness backstop during its live window.
    await _mk("oauth_codes", [("code", ASCENDING)],
              "uniq_code", unique=True,
              partial={"code": {"$exists": True, "$type": "string"}})

    # 9) Funnel stage-nudge dedup — one send per (user, campaign, stage)
    # ever. 2026-08-20 — added after a real incident: a rolling-deploy
    # cutover briefly overlapped 2 pod boots, both running
    # `funnel_nudge_cron`'s first tick immediately (no startup delay),
    # and the old check-then-act dedup (read `onboarding_emails`, THEN
    # send, THEN write) raced — both pods' read happened before either
    # write landed, so ~30 real users got the same stage email twice.
    # This unique index + an atomic claim-insert (funnel_nudge_cron.py)
    # closes the race regardless of how many processes call it at once.
    #
    # A unique index CANNOT be built over existing duplicate rows —
    # and the incident above already wrote ~30 real dupes into this
    # exact collection. Self-heal once (best-effort, collapses each
    # dup group down to its earliest row) so the index build below
    # actually succeeds instead of silently no-op'ing.
    #
    # 2026-08-20 · deployment_agent flagged this as DESTRUCTIVE_DB_STARTUP:
    # the aggregate+delete_many ran unconditionally on EVERY boot (it was
    # a no-op after the first successful pass since the unique index
    # prevents new dupes from ever forming — but a bulk hard-delete
    # reachable from every restart is a real code-review policy hit
    # regardless of current no-op-ness). Fixed by gating it behind a
    # one-time migration marker in `db_migrations` — this cleanup now
    # runs at most ONCE ever, then permanently skips on every later boot.
    _MIGRATION_KEY = "g6_onboarding_emails_dedup_2026_08_20"
    try:
        already_ran = await db.db_migrations.find_one({"_id": _MIGRATION_KEY})
    except Exception:
        already_ran = None
    if not already_ran:
        try:
            dup_removed = 0
            pipeline = [
                {"$match": {"stage": {"$exists": True, "$type": "string"}}},
                {"$sort": {"sent_at": 1}},
                {"$group": {
                    "_id": {"user_id": "$user_id", "campaign": "$campaign", "stage": "$stage"},
                    "ids": {"$push": "$_id"}, "n": {"$sum": 1},
                }},
                {"$match": {"n": {"$gt": 1}}},
            ]
            async for grp in db.onboarding_emails.aggregate(pipeline):
                dupe_ids = grp["ids"][1:]   # keep the earliest, drop the rest
                if dupe_ids:
                    r = await db.onboarding_emails.delete_many({"_id": {"$in": dupe_ids}})
                    dup_removed += r.deleted_count
            if dup_removed:
                logger.warning(
                    "[G6] onboarding_emails: removed %d duplicate (user,campaign,stage) "
                    "rows before building uniq_user_campaign_stage", dup_removed,
                )
            await db.db_migrations.update_one(
                {"_id": _MIGRATION_KEY},
                {"$set": {"ran_at": time.time(), "dup_removed": dup_removed}},
                upsert=True,
            )
        except Exception as e:
            logger.warning("[G6] onboarding_emails dedup cleanup failed: %r", e)

    await _mk("onboarding_emails",
              [("user_id", ASCENDING), ("campaign", ASCENDING), ("stage", ASCENDING)],
              "uniq_user_campaign_stage", unique=True,
              partial={"stage": {"$exists": True, "$type": "string"}})

    # 10) "Resume your setup" magic-login token (2026-08-20) — single-use
    # opaque token embedded in stage-nudge emails (routers/auth.py's
    # /magic-login/exchange + /magic-login/refresh, services/
    # funnel_nudge_cron.py's magic_click_url()). Uniqueness backstop
    # during its 7-day live window, same rationale as oauth_codes above.
    await _mk("magic_login_tokens", [("token", ASCENDING)],
              "uniq_token", unique=True,
              partial={"token": {"$exists": True, "$type": "string"}})

    # 11) Win-back campaign send claim (2026-09-22, Revenue Recovery) —
    # services/winback_campaign.py::send_batch() claims a row here
    # BEFORE calling Resend, same claim-then-send shape as
    # onboarding_emails' uniq_user_campaign_stage above. Without this
    # unique index the claim insert always succeeds and a retried/
    # concurrent call could email the same user twice.
    await _mk("winback_campaign_state", [("user_id", ASCENDING), ("campaign", ASCENDING)],
              "uniq_user_campaign", unique=True,
              partial={"campaign": {"$exists": True, "$type": "string"}})

    # 12) FIX_one_branch_for_all_fixes (2026) — exactly ONE open fix
    # batch (shared branch + PR) per (user_id, project_id).
    # services/fix_batches.py::get_or_create_open_batch is the only
    # writer; this index is the cross-instance backstop behind its
    # in-process per-(user,project) lock — two workers racing to
    # create a batch for the same project get a duplicate-key error
    # on the loser, which re-reads the winner's row instead of
    # minting a second open batch.
    await _mk("fix_batches", [("user_id", ASCENDING), ("project_id", ASCENDING)],
              "uniq_open_fix_batch", unique=True,
              partial={"status": "open"})

    # 13) Robot Fix List (BE6) — one row per (user_id, project_id,
    # finding_id). Dedup FIRST (best-effort, never blocks the index
    # attempt below): group by the triple, keep the most-recently-
    # seen row per group, delete the rest. Real duplicates are
    # expected pre-fix (BE4 — chat-audit findings keyed off a free-
    # text title slug collapsed inconsistently before this change).
    #
    # 2026-11-11 · deployment_agent flagged this as DESTRUCTIVE_DB_STARTUP
    # (same class of bug already fixed for onboarding_emails above, at
    # #9): the aggregate+delete_many ran unconditionally on EVERY boot —
    # a no-op after the first successful pass since the unique index
    # built right after prevents new dupes from ever forming, but a bulk
    # hard-delete reachable from every restart is a real policy hit
    # regardless of current no-op-ness. Fixed by gating it behind a
    # one-time migration marker, mirroring #9 exactly — this cleanup now
    # runs at most ONCE ever, then permanently skips on every later boot.
    _FINDINGS_MIGRATION_KEY = "g6_cto_open_findings_dedup_2026_11_11"
    try:
        findings_already_ran = await db.db_migrations.find_one({"_id": _FINDINGS_MIGRATION_KEY})
    except Exception:
        findings_already_ran = None
    if not findings_already_ran:
        try:
            findings_dup_removed = 0
            cursor = db.cto_open_findings.aggregate([
                {"$group": {
                    "_id": {"user_id": "$user_id", "project_id": "$project_id",
                             "finding_id": "$finding_id"},
                    "ids": {"$push": "$_id"},
                    "count": {"$sum": 1},
                }},
                {"$match": {"count": {"$gt": 1}}},
            ])
            async for grp in cursor:
                doc_ids = grp.get("ids") or []
                if len(doc_ids) > 1:
                    # Keep the LAST _id (ObjectId is roughly insertion-
                    # ordered — newest row survives), delete the rest.
                    r = await db.cto_open_findings.delete_many(
                        {"_id": {"$in": doc_ids[:-1]}},
                    )
                    findings_dup_removed += r.deleted_count
            if findings_dup_removed:
                logger.warning(
                    "[G6] cto_open_findings: removed %d duplicate (user,project,finding) "
                    "rows before building uniq_user_project_finding", findings_dup_removed,
                )
            await db.db_migrations.update_one(
                {"_id": _FINDINGS_MIGRATION_KEY},
                {"$set": {"ran_at": time.time(), "dup_removed": findings_dup_removed}},
                upsert=True,
            )
        except Exception as e:                                 # noqa: BLE001
            logger.warning("[G6] cto_open_findings pre-dedup failed: %r", e)
    await _mk("cto_open_findings",
              [("user_id", ASCENDING), ("project_id", ASCENDING),
               ("finding_id", ASCENDING)],
              "uniq_user_project_finding", unique=True)

    # 14) Project Versions (Part 2c B1) — permanent per-project change
    # history. Two independent unique constraints:
    #   * (project_id, merged_sha) — a webhook REDELIVERY of the same
    #     merge event must insert nothing a second time.
    #   * (project_id, n)          — the version NUMBER is never
    #     reused or double-allocated, even under a concurrent-merge
    #     race (services/project_versions.py allocates `n` via an
    #     atomic $inc on the project doc; this index is the belt-and-
    #     suspenders backstop if two allocations ever raced anyway).
    await _mk("project_versions", [("project_id", ASCENDING), ("merged_sha", ASCENDING)],
              "uniq_project_merged_sha", unique=True)
    await _mk("project_versions", [("project_id", ASCENDING), ("n", ASCENDING)],
              "uniq_project_version_n", unique=True)

    # 15) Aurem Deploy — one Ora record per deployer deploy id
    # (services/aurem_deploy_service.py::start_deploy inserts it once, after
    # the deployer accepted the trigger). Backstop against a double insert.
    await _mk("aurem_deploys", [("deploy_id", ASCENDING)],
              "uniq_deploy_id", unique=True,
              partial={"deploy_id": {"$exists": True, "$type": "string"}})

    # 16) F1 discovery record — exactly one per task
    # (services/discovery_record.py::record_for_task_safe upserts on
    # task_id; this index makes a concurrent double-submit a no-op).
    await _mk("discovery_records", [("task_id", ASCENDING)],
              "uniq_discovery_task", unique=True,
              partial={"task_id": {"$exists": True, "$type": "string"}})

    # 17) Maxx monthly usage is one counter per user/month. Atomic
    # pipeline increments alone do not prevent concurrent first-use
    # upserts from inserting two documents when the collection lacks a
    # unique key; callers then read one partial counter (observed 49/50
    # under concurrency). No historical rows are deleted here: if old
    # duplicates exist, index creation reports failure for manual review.
    await _mk("cto_maxx_usage",
              [("user_id", ASCENDING), ("month", ASCENDING)],
              "uniq_user_month", unique=True,
              partial={"user_id": {"$exists": True, "$type": "string"},
                       "month": {"$exists": True, "$type": "string"}})

    return results


async def get_dedup_index_report(db) -> dict:
    """QA-panel snapshot: list every index we care about + whether it's
    present. Read-only — never installs.

    NOTE: topup_alerts already had an `alert_key_1` unique index before
    G6 shipped — that keys off `alert_key` (integration_id + kind + date
    triple) which is a stricter dedup than the raw `integration_id`
    we tried to install. Either is acceptable, so we accept the presence
    of ANY unique index on the collection for `topup_alerts`."""
    if db is None:
        return {"available": False}
    want = {
        "topup_alerts":  ["uniq_integration_id", "alert_key_1"],  # either
        "incidents":     ["uniq_open_source_key"],
        "dev_users":     ["uniq_email", "email_1"],
        "chat_sessions": ["uniq_user_session"],
        "funnel_events": ["uniq_first_event"],
        "email_verifications": ["uniq_token"],
        "oauth_states":  ["uniq_state"],
        "oauth_codes":   ["uniq_code"],
        "onboarding_emails": ["uniq_user_campaign_stage"],
        "magic_login_tokens": ["uniq_token"],
        "winback_campaign_state": ["uniq_user_campaign"],
        "fix_batches": ["uniq_open_fix_batch"],
        "cto_open_findings": ["uniq_user_project_finding"],
        "project_versions": ["uniq_project_merged_sha", "uniq_project_version_n"],
        "aurem_deploys": ["uniq_deploy_id"],
        "cto_maxx_usage": ["uniq_user_month"],
    }
    present: dict[str, bool] = {}
    dup_counts: dict[str, int] = {}
    for coll, want_names in want.items():
        try:
            info = await db[coll].index_information()
            present[coll] = any(n in info for n in want_names)
        except Exception:
            present[coll] = False
    # Report any actual duplicates surviving from before the index install.
    try:
        pipeline = [
            {"$group": {"_id": "$email", "n": {"$sum": 1}}},
            {"$match": {"n": {"$gt": 1}}}, {"$count": "dups"},
        ]
        async for row in db.dev_users.aggregate(pipeline):
            dup_counts["dev_users.email"] = int(row.get("dups", 0))
    except Exception:
        pass
    # Report pre-existing Maxx monthly-counter duplicates without
    # mutating or deleting any user data.
    try:
        pipeline = [
            {"$match": {"user_id": {"$type": "string"},
                        "month": {"$type": "string"}}},
            {"$group": {"_id": {"user_id": "$user_id", "month": "$month"},
                        "n": {"$sum": 1}}},
            {"$match": {"n": {"$gt": 1}}},
            {"$count": "dups"},
        ]
        async for row in db.cto_maxx_usage.aggregate(pipeline):
            dup_counts["cto_maxx_usage.user_id_month"] = int(row.get("dups", 0))
    except Exception:
        pass
    return {
        "available":       True,
        "indexes_present": present,
        "all_present":     all(present.values()),
        "dup_counts":      dup_counts,
    }


async def run_index_steps(db, steps) -> dict:
    """Run named `ensure_indexes`-style coroutines one by one, each isolated.

    One failing step (for example an index conflict on a collection that
    already has a differently-shaped index) must not skip the steps after it,
    and the failure must be visible. Returns {name: "ok" | "error"}.
    """
    results: dict = {}
    for name, fn in steps:
        try:
            await fn(db)
            results[name] = "ok"
        except Exception as e:  # noqa: BLE001
            results[name] = "error"
            logger.warning("index step %s failed (others still run): %r", name, e)
    return results
