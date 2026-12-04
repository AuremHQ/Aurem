"""
services/harness_link.py — ORA harness link approvals.

Storage for the "Sign in with ORA" flow: the signed-in browser user
approves a harness-minted nonce (POST /api/harness/link-approve) and
the harness binary later asks whether that nonce — or any nonce — was
approved for its identity (POST /api/harness/link-status).

Contract (see ~/workspace/tmp/ora-endpoint/COORDINATOR.md):
* One Mongo collection, ``harness_link_approvals``:
  {nonce_hash, user_id, approved_at, expires_at}.
* ``nonce_hash`` is the SHA-256 of the nonce — the raw nonce is NEVER
  stored, matching the harness's own practice.
* ``expires_at = approved_at + 600`` (10 min, matching the harness
  nonce TTL). Expiry is compared in PYTHON here, never with a
  ``{"$gt": ...}`` query — the in-memory test fakes cannot match dict
  filter values, and an equality fetch + Python comparison is correct
  against real Mongo too.
* Re-approving the same nonce upserts: exactly ONE record per
  nonce_hash, with a refreshed expiry (idempotent).
* ``check_approval`` fails closed: any DB error returns False and
  logs a warning, matching ``verify_harness_identity``'s style.
"""
from __future__ import annotations

import hashlib
import logging
import time
from datetime import UTC, datetime

logger = logging.getLogger("aurem-dev.harness_link")

LINK_TTL_SECONDS = 600


def _hash_nonce(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def _as_epoch(value) -> float:
    """Normalize an approved_at/expires_at stored as an epoch
    float/int or as a datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.timestamp()
    return float(value)


def _is_live(record: dict, now: float) -> bool:
    try:
        return _as_epoch(record["expires_at"]) > now
    except (KeyError, TypeError, ValueError):
        return False


async def record_approval(db, user_id: str, nonce: str) -> dict:
    """Store (or refresh) the approval for ``nonce`` by ``user_id``.

    Upserts on nonce_hash so re-approving the same nonce leaves
    exactly one record and refreshes its expiry. Returns the stored
    record dict (nonce_hash, user_id, approved_at, expires_at) —
    never the raw nonce."""
    approved_at = time.time()
    record = {
        "nonce_hash": _hash_nonce(nonce),
        "user_id": user_id,
        "approved_at": approved_at,
        "expires_at": approved_at + LINK_TTL_SECONDS,
    }
    await db.harness_link_approvals.update_one(
        {"nonce_hash": record["nonce_hash"]},
        {
            "$setOnInsert": {
                "nonce_hash": record["nonce_hash"],
                "user_id": user_id,
            },
            "$set": {
                "user_id": user_id,
                "approved_at": approved_at,
                "expires_at": record["expires_at"],
            },
        },
        upsert=True,
    )
    return record


async def _fetch_user_approvals(db, user_id: str) -> list:
    """All approval records for user_id (equality fetch only).

    Real Mongo has a ``find`` cursor; the in-memory test fakes only
    implement ``find_one``, so fall back to that when ``find`` is
    absent."""
    coll = db.harness_link_approvals
    find = getattr(coll, "find", None)
    if callable(find):
        cursor = find({"user_id": user_id})
        docs = []
        async for doc in cursor:
            docs.append(doc)
        return docs
    doc = await coll.find_one({"user_id": user_id})
    return [doc] if doc else []


async def check_approval(db, user_id: str, nonce: str | None = None) -> bool:
    """True iff ``user_id`` has an unexpired approval.

    With a nonce: only the record for that nonce (by hash) counts.
    Without one: ANY unexpired approval for the user counts. Expiry
    is compared in Python (see module docstring). Fails closed —
    any DB error returns False."""
    try:
        now = time.time()
        if nonce is not None:
            record = await db.harness_link_approvals.find_one({
                "nonce_hash": _hash_nonce(nonce),
                "user_id": user_id,
            })
            return bool(record) and _is_live(record, now)
        records = await _fetch_user_approvals(db, user_id)
        return any(_is_live(record, now) for record in records)
    except Exception as e:                                       # noqa: BLE001
        logger.warning("check_approval lookup failed (fail-closed): %r", e)
        return False


async def ensure_indexes(db) -> None:
    """Create the link-approval indexes (idempotent): a unique index
    on nonce_hash (makes the record_approval upsert atomic in real
    Mongo) and a (user_id, expires_at) lookup index for the no-nonce
    check. No TTL index: expires_at is stored as an epoch float (same
    as harness_auth's created_at), which Mongo TTL cannot consume —
    expiry is enforced in Python by check_approval instead."""
    await db.harness_link_approvals.create_index(
        "nonce_hash",
        unique=True,
        name="harness_link_approvals_nonce_hash_unique",
    )
    await db.harness_link_approvals.create_index(
        [("user_id", 1), ("expires_at", 1)],
        name="harness_link_approvals_user_expires",
    )
