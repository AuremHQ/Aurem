"""Iter 420 — Fix 5: a project whose background indexing never
produced a derived doc must report "index missing — re-index",
never "0 files / CRITICAL RISK".

Retest 2026-11-29 (TJSNDHU/Aurem): the dashboard showed 0 files and
CRITICAL RISK for a repo with 1,292 commits — the file count lives
ONLY in derived docs (project_brains_v2 / project_graphs /
cto_codebase_index) built by fire-and-forget jobs at project-add
time, and a failed job leaves no doc, so every consumer rendered
absence as 0. Worse, `project_indexing_status` defaulted legacy rows
with no indexing_status to "ready".

Fix: `get_project_index_state` (helpers) derives the honest state
from the project doc + derived-doc presence; `indexing-status`
reports it; `POST /projects/{id}/reindex` re-fires the project-add
indexing jobs (brain + graph) as a working re-trigger.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "aurem_test_iter416")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_USER = "pytest_iter420_user"
_PID = f"pytest_iter420_{int(time.time())}"
_MONGO_URL = os.environ["MONGO_URL"]
_DB_NAME = os.environ["DB_NAME"]


def _fresh_motor_db():
    from motor.motor_asyncio import AsyncIOMotorClient
    return AsyncIOMotorClient(_MONGO_URL)[_DB_NAME]


def _sync_db():
    from pymongo import MongoClient
    return MongoClient(_MONGO_URL, serverSelectionTimeoutMS=5000)[_DB_NAME]


async def _seed_project(db, project_id, **fields):
    doc = {"project_id": project_id, "user_id": _USER,
           "github_owner": "octocat", "github_repo": "Hello-World",
           "branch": "main", "name": "Hello-World"}
    doc.update(fields)
    await db.cto_projects.insert_one(doc)


async def _cleanup(db, project_id):
    await db.cto_projects.delete_many({"project_id": project_id})
    await db.project_graphs.delete_many({"project_id": project_id})
    await db.project_brains_v2.delete_many({"project_id": project_id})
    await db.cto_codebase_index.delete_many({"project_id": project_id})


@pytest.mark.asyncio
async def test_index_state_missing_when_nothing_was_ever_built():
    db = _fresh_motor_db()
    pid = _PID + "_missing"
    try:
        # Legacy row: no indexing_status at all, no derived docs.
        await _seed_project(db, pid)
        from services.cto_projects_helpers import get_project_index_state
        st = await get_project_index_state(db, pid, _USER)
        assert st["index_state"] == "missing", f"must be missing, got {st}"
        assert st["has_brain"] is False
        assert st["has_graph"] is False
        assert st["file_count"] is None
    finally:
        await _cleanup(db, pid)
        db.client.close()


@pytest.mark.asyncio
async def test_index_state_error_when_indexing_failed():
    db = _fresh_motor_db()
    pid = _PID + "_error"
    try:
        await _seed_project(db, pid, indexing_status="error",
                            indexing_error="GitHub tree fetch failed: 403")
        from services.cto_projects_helpers import get_project_index_state
        st = await get_project_index_state(db, pid, _USER)
        assert st["index_state"] == "error"
        assert "403" in (st["indexing_error"] or "")
    finally:
        await _cleanup(db, pid)
        db.client.close()


@pytest.mark.asyncio
async def test_index_state_ready_only_with_a_derived_doc():
    db = _fresh_motor_db()
    pid = _PID + "_ready"
    try:
        # Status says ready but NO derived doc exists -> still missing
        # (the status field alone is not proof anything was built).
        await _seed_project(db, pid, indexing_status="ready")
        from services.cto_projects_helpers import get_project_index_state
        st = await get_project_index_state(db, pid, _USER)
        assert st["index_state"] == "missing", f"ready-without-proof: {st}"

        # Now a real graph doc exists -> ready, with the true file count.
        await db.project_graphs.insert_one({
            "project_id": pid, "user_id": _USER,
            "file_count": 47, "files_total": 47, "status": "ready",
        })
        st = await get_project_index_state(db, pid, _USER)
        assert st["index_state"] == "ready"
        assert st["file_count"] == 47
        assert st["has_graph"] is True
    finally:
        await _cleanup(db, pid)
        db.client.close()


@pytest.fixture
def client(monkeypatch):
    """Minimal app with ONLY the cto_projects router + real local
    Mongo (fresh motor client per test so no loop binding leaks
    across tests), stubbed auth (same pattern as
    test_phase2c_cto_projects_router.py). Seeding/assertions use
    sync pymongo, which is loop-agnostic."""
    from cto_services import db as _dbmod
    from routers import cto_projects as router_mod

    motor_db = _fresh_motor_db()
    _dbmod.set_db(motor_db)

    async def _fake_current_dev(authorization: str = ""):
        if not authorization:
            from fastapi import HTTPException as _HE
            raise _HE(401, "Authorization header missing")
        return {"user_id": _USER, "email": "u@example.com", "tier": "pro",
                "is_admin": False, "is_unlimited": False, "track": "dev",
                "created_at": time.time()}

    old = router_mod.current_dev
    router_mod.current_dev = _fake_current_dev
    app = FastAPI()
    app.include_router(router_mod.router, prefix="/api/aurem-dev")
    # TestClient as a context manager: ONE portal loop serves every
    # request. Without `with`, each request gets a fresh portal that
    # closes afterwards — and the global Motor client, bound to the
    # first request's loop, then raises "Event loop is closed" on the
    # second (production runs a single loop, so this is test-only).
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c
    router_mod.current_dev = old
    _dbmod.set_db(None)
    motor_db.client.close()


AUTH = {"Authorization": "Bearer x"}


def test_indexing_status_reports_missing_not_ready(client):
    db = _sync_db()
    pid = _PID + "_status"
    try:
        db.cto_projects.insert_one({
            "project_id": pid, "user_id": _USER,
            "github_owner": "octocat", "github_repo": "Hello-World",
            "branch": "main", "name": "Hello-World",
        })
        r = client.get(f"/api/aurem-dev/cto/projects/{pid}/indexing-status",
                       headers=AUTH)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["index_state"] == "missing", body
        assert body["ready"] is False, body
        # The re-trigger the UI should offer is named in the payload.
        assert "reindex" in (body.get("reindex_url") or ""), body
    finally:
        db.cto_projects.delete_many({"project_id": pid})


def test_reindex_endpoint_refires_indexing_jobs(client, monkeypatch):
    db = _sync_db()
    pid = _PID + "_reindex"
    fired = {"brain": [], "graph": []}

    async def fake_indexing(*, db, project_id, user_id, github_token,
                            github_owner, github_repo, branch):
        fired["brain"].append((project_id, user_id))

    async def fake_graph(db, project_id, user_id, token, owner, repo,
                         branch="main"):
        fired["graph"].append((project_id, user_id))

    async def fake_token(proj):
        return "fake-token", None, None

    try:
        db.cto_projects.insert_one({
            "project_id": pid, "user_id": _USER,
            "github_owner": "octocat", "github_repo": "Hello-World",
            "branch": "main", "name": "Hello-World",
            "indexing_status": "error", "indexing_error": "boom",
        })
        import routers.cto_projects.management as mgmt
        monkeypatch.setattr(mgmt, "_run_project_indexing", fake_indexing)
        import services.graph_builder as gb
        monkeypatch.setattr(gb, "build_graph_guarded", fake_graph)
        import services.pat_vault as pv
        monkeypatch.setattr(pv, "get_repo_token_or_error", fake_token)

        r = client.post(f"/api/aurem-dev/cto/projects/{pid}/reindex",
                        headers=AUTH)
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        # Both background jobs were (re-)fired for THIS project/user.
        # create_task runs them after the response, so poll briefly.
        deadline = time.time() + 5.0
        while (len(fired["brain"]) < 1 or len(fired["graph"]) < 1) \
                and time.time() < deadline:
            time.sleep(0.05)
        assert fired["brain"] == [(pid, _USER)]
        assert fired["graph"] == [(pid, _USER)]
        # Status flipped back to indexing in the real DB.
        proj = db.cto_projects.find_one({"project_id": pid},
                                        {"_id": 0, "indexing_status": 1})
        assert proj["indexing_status"] == "indexing"

        # Second call while indexing is fresh -> guarded, no double-fire.
        r2 = client.post(f"/api/aurem-dev/cto/projects/{pid}/reindex",
                         headers=AUTH)
        assert r2.status_code == 200
        assert "already" in r2.json()["message"].lower()
        assert len(fired["brain"]) == 1 and len(fired["graph"]) == 1
    finally:
        db.cto_projects.delete_many({"project_id": pid})
        db.project_graphs.delete_many({"project_id": pid})


def test_reindex_requires_ownership(client):
    db = _sync_db()
    pid = _PID + "_foreign"
    try:
        db.cto_projects.insert_one({
            "project_id": pid, "user_id": "someone_else",
            "github_owner": "octocat", "github_repo": "Hello-World",
            "branch": "main", "name": "Hello-World",
        })
        r = client.post(f"/api/aurem-dev/cto/projects/{pid}/reindex",
                        headers=AUTH)
        assert r.status_code == 404, r.text
    finally:
        db.cto_projects.delete_many({"project_id": pid})
