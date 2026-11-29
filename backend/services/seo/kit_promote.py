"""
services/seo/kit_promote.py — Visibility Kit 2.0: merge promotion (split from kit_engine.py).

P0-4: promote_kit_pr_merged() / promote_kit_pr_live() /
reconcile_kit_prs() + schedule_kit_merge_cron() — the merge
webhook's promotion logic (loop_safety.py calls the promote helper;
the cron is the 6h fallback). One function per transition, so the
webhook path and the cron path can never drift.

GitHub status reads go through the services.seo.kit_engine facade
namespace at call time (kit_engine.get_pr_status /
kit_engine.verify_kit_live) so the existing tests, which patch those
names on kit_engine, keep working unchanged. The repo token comes
from services.pat_vault at call time, as before.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Optional

import services.seo.kit_engine as _facade

logger = logging.getLogger(__name__)


async def promote_kit_pr_merged(
    db, *, pr_number: int, branch: str,
    merge_commit_sha: str | None = None,
) -> dict:
    """Promote a Kit application's items pr_created -> pr_merged.
    The webhook (loop_safety.py kit branch) and the 6h fallback cron
    both call this — one function, so the two paths can never drift.
    Matches on (pr_number, branch): pr_number alone can collide
    across repos. Only pr_created rows move; already-live rows are
    left alone. Returns counts for logging/tests."""
    app = await db.visibility_applications.find_one(
        {"pr_number": pr_number, "branch": branch})
    if not app:
        return {"promoted": 0, "project_id": None, "reason": "no_application"}
    now = time.time()
    res = await db.visibility_state.update_many(
        {"project_id": app["project_id"],
         "item_id": {"$in": app.get("items", [])},
         "status": "pr_created"},
        {"$set": {"status": "pr_merged",
                  "detail.merge_commit_sha": merge_commit_sha,
                  "updated_at": now}})
    await db.visibility_applications.update_one(
        {"_id": app["_id"]},
        {"$set": {"status": "merged", "merged_at": now,
                  "merge_commit_sha": merge_commit_sha}})
    matched = getattr(res, "modified_count", 0) or 0
    return {"promoted": matched, "project_id": app["project_id"],
            "items": app.get("items", [])}


async def promote_kit_pr_live(
    db, *, project: dict,
    http_get: Optional[Callable[[str], Any]] = None,
) -> dict:
    """pr_merged -> live, only once verify_kit_live() sees a Kit
    marker on the live site. A merge without a live marker stays
    pr_merged (deploy may lag the merge) — the score already pays
    full weight for pr_merged, so nothing is lost by waiting."""
    proof = await _facade.verify_kit_live(project, http_get=http_get)
    if not proof["live"]:
        return {"promoted": 0, "live": False, "project_id": project.get("project_id")}
    now = time.time()
    res = await db.visibility_state.update_many(
        {"project_id": project.get("project_id"), "status": "pr_merged"},
        {"$set": {"status": "live", "updated_at": now}})
    matched = getattr(res, "modified_count", 0) or 0
    return {"promoted": matched, "live": True,
            "project_id": project.get("project_id")}


async def _reconcile_one_app(
    db, app: dict, *, http_get: Optional[Callable[[str], Any]] = None,
) -> tuple[int, int, list[str]]:
    """Reconcile one still-open Kit application. Returns
    (promoted_merged, promoted_live, errors). A get_pr_status
    failure (ok=False) is 'could not verify', never 'unmerged' —
    the row is left alone for the next pass."""
    from services.pat_vault import get_repo_token_or_error

    pr_number = app.get("pr_number")
    project_id = app.get("project_id")
    try:
        proj = await db.cto_projects.find_one({"project_id": project_id})
        if not proj:
            return 0, 0, []
        owner = proj.get("github_owner") or proj.get("owner")
        repo = proj.get("github_repo") or proj.get("repo")
        token, _err, _detail = await get_repo_token_or_error(proj)
        if not token:
            return 0, 0, [f"{project_id}: no GitHub token"]
        status = await _facade.get_pr_status(
            owner=owner, repo=repo, pr_number=pr_number, token=token)
        if not status.get("ok"):
            return 0, 0, []  # could not verify — leave for the next pass
        if status.get("merged") or status.get("state") == "closed":
            if status.get("merged"):
                res = await promote_kit_pr_merged(
                    db, pr_number=pr_number, branch=app.get("branch"),
                    merge_commit_sha=status.get("merge_commit_sha"))
                live = await promote_kit_pr_live(
                    db, project=proj, http_get=http_get)
                return res["promoted"], live["promoted"], []
            await db.visibility_applications.update_one(
                {"_id": app["_id"]},
                {"$set": {"status": "closed_unmerged",
                          "updated_at": time.time()}})
        return 0, 0, []
    except Exception as e:                                # noqa: BLE001
        return 0, 0, [f"{project_id}#{pr_number}: {e!r}"]


async def reconcile_kit_prs(
    db, *, http_get: Optional[Callable[[str], Any]] = None,
) -> dict:
    """6h fallback cron body: for every still-open Kit application,
    ask GitHub whether its PR merged (get_pr_status); promote via
    the same helpers the webhook uses, then try pr_merged -> live."""
    checked = promoted_merged = promoted_live = 0
    errors: list[str] = []
    apps = await db.visibility_applications.find(
        {"status": "open"}).to_list(500)
    for app in apps:
        checked += 1
        merged, live, app_errors = await _reconcile_one_app(db, app, http_get=http_get)
        promoted_merged += merged
        promoted_live += live
        errors.extend(app_errors)
    return {"ok": True, "checked": checked,
            "promoted_merged": promoted_merged,
            "promoted_live": promoted_live, "errors": errors}


async def schedule_kit_merge_cron(db_getter, interval_s: int = 21600) -> None:
    """Background cron — 6h Kit PR reconciliation (same supervised
    shape as schedule_bot_pr_reaper_cron: boot stagger + PID-seeded
    jitter so a 2-worker pod does not run in lockstep). Wired in
    lifespan next to the other crons (EDITS.md, main.py anchor)."""
    from services.integration_health_cron import _startup_jitter_s

    await asyncio.sleep(420 + _startup_jitter_s())
    while True:
        try:
            db = db_getter()
            if db is not None:
                result = await reconcile_kit_prs(db)
                logger.info(
                    "[kit-merge-cron] checked=%s promoted_merged=%s "
                    "promoted_live=%s errors=%s",
                    result["checked"], result["promoted_merged"],
                    result["promoted_live"], len(result["errors"]))
        except Exception as e:                                # noqa: BLE001
            logger.warning("[kit-merge-cron] pass failed: %r", e)
        await asyncio.sleep(interval_s)
