"""
services/loop_outcomes.py — Iter 272 Feature 2.1

Every shipped commit gets one row here. This is the substrate every
downstream drift detector reads.

The two questions this collection answers:
  1. "Did we ship a fix for THIS file recently, and now the same file
     is being touched again?" → `repeat_touch` marker on the newer
     row, referencing the earlier commit_sha.
  2. "Was a previously-shipped commit reverted?" → `reverted: true`
     + `reverted_at` on the earlier row (marked by whoever pushes
     the revert commit through `github_api_writer.revert_commit`).

Public surface:
    record_shipped_commit(db, ...) → dict
        Called from loop_engine.confirm_ship() right after the GitHub
        push succeeds. Also runs the repeat_touch check inline (cheap
        — one indexed query).
    mark_reverted(db, *, commit_sha) → dict
        Called from github_api_writer.revert_commit() when a revert
        completes.

The 14-day and 30-day windows referenced by later drift jobs are
computed from `shipped_at`. `shipped_at` is stored as ISO UTC string
for portability with the rest of the codebase (`_now()` returns ISO
strings elsewhere).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

_COLL = "loop_outcomes"
_REPEAT_WINDOW_DAYS = 14


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _since_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


async def record_shipped_commit(db, *,
                                 loop_id: str,
                                 task_id: Optional[str],
                                 user_id: str,
                                 project_id: Optional[str],
                                 commit_sha: str,
                                 file_paths: Iterable[str],
                                 owner: str,
                                 repo: str,
                                 branch: str,
                                 meter: Optional[dict] = None,
                                 pr_url: Optional[str] = None,
                                 pr_number: Optional[int] = None,
                                 ship_branch: Optional[str] = None) -> dict:
    """Insert one outcome row and inline-check for repeat_touch. Never
    raises. Returns the (possibly-decorated) inserted row.

    `meter` (Overnight T1) — optional {lines_added, lines_removed,
    files_touched, new_dependencies_added} from services.ship_meter,
    computed by the caller with zero LLM/network cost. Defaulted to 0s
    when the caller couldn't compute it (fail-open, never blocks ship).

    `pr_url`/`pr_number`/`ship_branch` (Overnight T7) — only set when
    the `ship_via_pr` flag was on for this ship. `pr_status` starts at
    "open" and is later flipped to "merged"/"closed" by the GitHub
    webhook's label-dispatch handler (routers/github_app.py) matching
    on `ship_branch`."""
    paths = sorted({str(p or "").strip() for p in (file_paths or []) if p})
    meter = meter or {}
    row = {
        "commit_sha":   commit_sha,
        "loop_id":      loop_id,
        "task_id":      task_id or loop_id,
        "user_id":      user_id,
        "project_id":   project_id,
        "owner":        owner,
        "repo":         repo,
        "branch":       branch,
        "file_paths":   paths,
        "shipped_at":   _now(),
        "repeat_touch": False,
        "reverted":     False,
        "lines_added":            int(meter.get("lines_added") or 0),
        "lines_removed":          int(meter.get("lines_removed") or 0),
        "files_touched":          int(meter.get("files_touched") or len(paths)),
        "new_dependencies_added": int(meter.get("new_dependencies_added") or 0),
        "pr_url":       pr_url,
        "pr_number":    pr_number,
        "ship_branch":  ship_branch,
        "pr_status":    ("open" if pr_url else None),
    }

    # ── Repeat-touch scan (indexed, cheap) ────────────────────────
    if paths and project_id:
        since = _since_iso(_REPEAT_WINDOW_DAYS)
        prior = await db[_COLL].find_one(
            {
                "project_id":   project_id,
                "shipped_at":   {"$gte": since},
                "file_paths":   {"$in": paths},
                "commit_sha":   {"$ne": commit_sha},
            },
            sort=[("shipped_at", -1)],
        )
        if prior:
            row["repeat_touch"] = True
            row["repeat_of"] = {
                "commit_sha": prior.get("commit_sha"),
                "shipped_at": prior.get("shipped_at"),
                "overlap":    sorted(
                    set(paths) & set(prior.get("file_paths") or [])
                )[:20],
            }
            logger.info(
                "[loop %s] outcome: REPEAT_TOUCH against %s (overlap=%d)",
                loop_id, prior.get("commit_sha"),
                len(row["repeat_of"]["overlap"]),
            )

    try:
        await db[_COLL].insert_one(dict(row))
    except Exception as e:                                    # noqa: BLE001
        # Race on unique index → we already recorded this commit_sha.
        logger.warning("[loop %s] outcome insert failed (%r) — "
                       "returning row unpersisted", loop_id, e)
    return row


async def mark_reverted(db, *,
                         commit_sha: str,
                         reverted_by: Optional[str] = None,
                         sim_path=None) -> dict:
    """Called when someone pushes a revert of `commit_sha`. Idempotent.
    Returns {marked: bool, commit_sha, prior}. Never raises.

    SIM (2026-12-01): a reverted commit is a failed attempt — the
    SIM entry behind it (looked up via the finding_fixes row for
    this commit) is recorded as reverted with the measured reason,
    so the same proposal is not re-proposed without a new reason.
    `sim_path` points the record at a specific log (tests); None
    means the default log."""
    if not commit_sha:
        return {"marked": False, "commit_sha": commit_sha,
                "reason": "empty_sha"}
    now = _now()
    try:
        prior = await db[_COLL].find_one_and_update(
            {"commit_sha": commit_sha, "reverted": {"$ne": True}},
            {"$set": {"reverted":    True,
                       "reverted_at": now,
                       "reverted_by": reverted_by}},
        )
        if prior:
            try:
                from services.ora_fix_learning import (
                    sim_record_revert_for_commit,
                )
                await sim_record_revert_for_commit(
                    db, commit_sha,
                    "reverted commit %s%s"
                    % (commit_sha[:7],
                       (" by %s" % reverted_by) if reverted_by else ""),
                    path=sim_path)
            except Exception:                          # noqa: BLE001
                logger.warning("mark_reverted SIM record failed for %s",
                               commit_sha)
        return {
            "marked":     bool(prior),
            "commit_sha": commit_sha,
            "prior":      bool(prior),
        }
    except Exception as e:                                    # noqa: BLE001
        logger.warning("mark_reverted failed for %s: %r", commit_sha, e)
        return {"marked": False, "commit_sha": commit_sha,
                "reason": f"{type(e).__name__}"}


async def ensure_indexes(db) -> None:
    """Create every index; one failure (e.g. duplicate commit_sha rows blocking
    the unique index) must not stop the others."""
    specs = [
        ("commit_sha", {"unique": True}),
        ("project_id", {}),
        ("user_id", {}),
        ("shipped_at", {}),
        ([("project_id", 1), ("shipped_at", -1)], {}),
        ("file_paths", {}),
        ("repeat_touch", {}),
        ("reverted", {}),
        # iter438 - loop_safety.py looks an outcome up by the shipped branch.
        ("ship_branch", {"sparse": True}),
    ]
    for spec, kw in specs:
        try:
            await db[_COLL].create_index(spec, **kw)
        except Exception as e:  # noqa: BLE001
            logger.warning("loop_outcomes index %r failed: %r", spec, e)
