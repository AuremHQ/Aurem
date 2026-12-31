"""ORA speed plan, Phase 1: checkpoint resume for the EXECUTE phase.

Problem: when EXECUTE times out (or the worker restarts) the whole phase is
redone and every already-generated file is paid for and waited on again.

Fix: each generated file is saved the moment it completes. A restarted
EXECUTE loads those and only generates the missing files.

Safety:
  * Flag LOOP_CHECKPOINT_RESUME, default OFF. Off = no read, no write.
  * Every read/write is scoped by (loop_id, user_id, plan fingerprint), so a
    checkpoint never crosses users, loops or a changed plan.
  * Ids are accepted only as plain strings (no Mongo operator objects).
  * Any Mongo failure degrades to "no checkpoint" and never raises.
  * Rows expire after 7 days (TTL index in scripts/init_prod_collections.py).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

COLLECTION = "loop_checkpoints"
MAX_CHECKPOINT_BYTES = 400_000  # per file; bigger results are simply regenerated


def is_enabled() -> bool:
    return os.environ.get("LOOP_CHECKPOINT_RESUME", "").strip().lower() in ("1", "true")


def fingerprint(plan: Any, user_message: Any) -> str:
    """Stable id of 'what this loop was asked to do'. A changed plan or task
    changes it, which invalidates older checkpoints."""
    blob = json.dumps({"p": plan, "m": user_message}, sort_keys=True,
                      default=str, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _ids_ok(*vals: Any) -> bool:
    return all(isinstance(v, str) and v for v in vals)


def _coll(db):
    return getattr(db, COLLECTION, None) if db is not None else None


async def save_file(db, loop_id: str, user_id: str, fp: str, result: Any) -> None:
    if not is_enabled() or not _ids_ok(loop_id, user_id, fp):
        return
    if not isinstance(result, dict):
        return
    path, content = result.get("path"), result.get("content")
    if not isinstance(path, str) or not path or not isinstance(content, str):
        return
    if len(content.encode("utf-8", "ignore")) > MAX_CHECKPOINT_BYTES:
        return
    coll = _coll(db)
    if coll is None:
        return
    try:
        await coll.update_one(
            {"loop_id": loop_id, "user_id": user_id, "path": path},
            {"$set": {"fp": fp, "content": content,
                      "created_at": datetime.now(UTC)}},
            upsert=True,
        )
    except Exception as exc:  # noqa: BLE001 - a checkpoint must never break the loop
        logger.warning("[loop %s] checkpoint save failed: %s", loop_id, type(exc).__name__)


def _row_to_result(row: Any) -> dict | None:
    if not isinstance(row, dict):
        return None
    path, content = row.get("path"), row.get("content")
    if isinstance(path, str) and isinstance(content, str):
        return {"path": path, "content": content}
    return None


def _clean_paths(paths: Any) -> list[str]:
    return [p for p in (paths or []) if isinstance(p, str) and p]


async def _query_rows(coll, loop_id: str, user_id: str, fp: str,
                      wanted: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    cursor = coll.find({"loop_id": loop_id, "user_id": user_id, "fp": fp,
                        "path": {"$in": wanted}},
                       {"_id": 0, "path": 1, "content": 1})
    async for row in cursor:
        res = _row_to_result(row)
        if res:
            out[res["path"]] = res
    return out


async def load_files(db, loop_id: str, user_id: str, fp: str,
                     paths: list[str]) -> dict[str, dict]:
    wanted = _clean_paths(paths)
    coll = _coll(db)
    if not is_enabled() or not _ids_ok(loop_id, user_id, fp):
        return {}
    if coll is None or not wanted:
        return {}
    try:
        return await _query_rows(coll, loop_id, user_id, fp, wanted)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[loop %s] checkpoint load failed: %s", loop_id, type(exc).__name__)
        return {}


async def clear(db, loop_id: str, user_id: str) -> None:
    if not _ids_ok(loop_id, user_id):
        return
    coll = _coll(db)
    if coll is None:
        return
    try:
        await coll.delete_many({"loop_id": loop_id, "user_id": user_id})
    except Exception as exc:  # noqa: BLE001
        logger.warning("[loop %s] checkpoint clear failed: %s", loop_id, type(exc).__name__)


async def generate_with_checkpoint(
    db, loop_id: str, user_id: str, fp: str, path: str,
    gen: Callable[[str], Awaitable[dict | None]],
    preloaded: dict[str, dict],
) -> dict | None:
    """Reuse a checkpointed file, otherwise generate it and checkpoint it.
    A failed generation (None) is never saved; exceptions propagate."""
    hit = preloaded.get(path)
    if hit is not None:
        return hit
    result = await gen(path)
    if result:
        await save_file(db, loop_id, user_id, fp, result)
    return result
