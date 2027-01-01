"""A16 — the shared enqueue door refuses an empty problem (2026-12-31).

Real `_enqueue_cto_task`. The empty-problem check runs before any DB
access, so no database is needed to prove the STOP: nothing is queued,
nothing is charged, and the caller gets a plain reason.
"""
from __future__ import annotations

import pytest

from routers.cto_projects import tasks as tasks_mod


@pytest.mark.parametrize("text", ["", "   ", "\n", None, 5, {"$ne": None}])
async def test_empty_problem_is_stopped_before_any_db_or_spend(text, monkeypatch):
    touched = []

    def _boom():
        touched.append("get_db")
        raise AssertionError("db must not be touched for an empty problem")

    monkeypatch.setattr(tasks_mod._pkg, "get_db", _boom)
    out = await tasks_mod._enqueue_cto_task("user-1", "proj-1", text)
    assert out == {"ok": False, "reason": "empty_problem",
                   "message": out["message"]}
    assert out["message"]
    assert touched == []
