"""Iter 419 — Fix 4: `_retry` must log the RAW exception (server log)
and persist a SECRET-REDACTED copy on the task row.

2026-11-29, ref ORA-670e14: every AI-codegen attempt failed with
"An internal error occurred. Please try again." — a random ref id with
NO diagnostic info. `_retry` (cto_projects_helpers.py) logged only
the classified message, so the actual `AttributeError: module
'routers.cto_projects' has no attribute 'call_llm'` was invisible
until a human read the source. Never again: the raw exception type +
message goes to the server log, and a redacted copy lands on the task
row (get_task returns the whole task doc, so support can see it).
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

_TASK = "pytest_iter419_task"


def _mongo():
    from cto_services.db import get_db, set_db
    if get_db() is None:
        from motor.motor_asyncio import AsyncIOMotorClient
        set_db(AsyncIOMotorClient(
            os.environ.get("MONGO_URL", "mongodb://127.0.0.1:27017")
        )[os.environ.get("DB_NAME", "aurem_test_iter416")])
    return get_db()


@pytest.mark.asyncio
async def test_retry_persists_redacted_raw_error_on_task_row(caplog):
    db = _mongo()
    await db.cto_tasks.delete_many({"task_id": _TASK})
    await db.cto_tasks.insert_one({"task_id": _TASK, "user_id": "u1",
                                   "status": "running", "steps": []})
    try:
        from services.cto_projects_helpers import _retry

        fake_secret = "sk-ant-test-9876543210abcdef"
        calls = {"n": 0}

        async def always_fails():
            calls["n"] += 1
            raise AttributeError(
                "module 'routers.cto_projects' has no attribute 'call_llm'"
                f" (SECRET_KEY = \"{fake_secret}\")"
            )

        with caplog.at_level(logging.ERROR, logger="services.cto_projects_helpers"), \
                pytest.raises(AttributeError, match="call_llm"):
            await _retry(always_fails, what="AI codegen",
                         task_id=_TASK, attempts=1, base_sleep=0.01)

        assert calls["n"] == 1
        # Server log carries the RAW exception (diagnosable, not the
        # classified "internal error" placeholder).
        assert "call_llm" in caplog.text
        assert "AttributeError" in caplog.text

        # Task row carries a REDACTED copy — the cause is visible, the
        # secret value is not.
        doc = await db.cto_tasks.find_one({"task_id": _TASK}, {"_id": 0})
        detail = doc.get("last_error_detail") or ""
        assert "call_llm" in detail, f"task row must name the cause: {doc}"
        assert fake_secret not in detail, "raw secret must never hit the row"
        assert fake_secret not in str(doc), (
            "no raw secret anywhere on the task row"
        )
    finally:
        await db.cto_tasks.delete_many({"task_id": _TASK})


@pytest.mark.asyncio
async def test_retry_success_still_returns_without_persisting_error():
    db = _mongo()
    await db.cto_tasks.delete_many({"task_id": _TASK})
    await db.cto_tasks.insert_one({"task_id": _TASK, "user_id": "u1",
                                   "status": "running", "steps": []})
    try:
        from services.cto_projects_helpers import _retry

        async def succeeds_second_time():
            return "ok"

        out = await _retry(succeeds_second_time, what="probe",
                           task_id=_TASK, attempts=2, base_sleep=0.01)
        assert out == "ok"
        doc = await db.cto_tasks.find_one({"task_id": _TASK}, {"_id": 0})
        assert not doc.get("last_error_detail")
    finally:
        await db.cto_tasks.delete_many({"task_id": _TASK})
