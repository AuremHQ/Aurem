"""Iter 417 — Fix 2: the dashboard chat needs a READ-ONLY findings
tool (list_findings) so "Fix the top finding" can work at all.

Retest 2026-11-29 (TJSNDHU/Aurem, test 3): the chat had NO way to
read findings — `local_tools.py` has `save_finding` (write-only) and
the findings readers (`get_backlog` etc.) live only in the admin /ora
chat. The model looped apologising about "formatting trouble" and
never named a finding, because no tool could return one.

Fix: add read-only `list_findings` to local_tools.py (function + spec
in _ALL_TOOL_SPECS + LOCAL_TOOLS entry, so TOOL_SPECS advertises it
to the dashboard chat), reusing `resolve_findings_scope` (level=read)
and `verified_only_filter()` — the same scope/filter every other
findings consumer uses.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

_USER = "pytest_iter417_user"


def _mongo():
    from cto_services.db import get_db, set_db
    if get_db() is None:
        from motor.motor_asyncio import AsyncIOMotorClient
        set_db(AsyncIOMotorClient(
            os.environ.get("MONGO_URL", "mongodb://127.0.0.1:27017")
        )[os.environ.get("DB_NAME", "aurem_test_iter416")])
    return get_db()


def _ctx(project_id):
    from services.bin_context import BINContext
    bc = BINContext(bin_id=_USER, pid=project_id, repo_owner="octocat",
                    repo_name="Hello-World", branch="main", pat="fake",
                    is_founder=False)
    return {"user_id": _USER, "bin_ctx": bc}


def test_list_findings_is_registered_and_read_only():
    from services.local_tools import _WRITE_TOOLS, LOCAL_TOOLS, TOOL_SPECS
    assert "list_findings" in LOCAL_TOOLS, (
        "list_findings must be dispatchable via invoke_local_tool"
    )
    assert any(s["name"] == "list_findings" for s in TOOL_SPECS), (
        "list_findings must be advertised to the dashboard chat via TOOL_SPECS"
    )
    assert "list_findings" not in _WRITE_TOOLS, (
        "list_findings is read-only and must never hit the write gates"
    )


@pytest.mark.asyncio
async def test_list_findings_returns_top_finding_first():
    db = _mongo()
    project_id = f"pytest_iter417_{int(time.time())}"
    try:
        await db.cto_projects.insert_one({
            "project_id": project_id, "user_id": _USER,
            "github_owner": "octocat", "github_repo": "Hello-World",
        })
        rows = [
            {"finding_id": "f-medium", "user_id": _USER, "project_id": project_id,
             "status": "open", "severity": "medium", "file": "a.py", "line": 3,
             "title": "Medium issue", "message": "m", "fix_hint": "h",
             "verified": True, "scanner": "x", "last_seen_at": 100},
            {"finding_id": "f-critical", "user_id": _USER, "project_id": project_id,
             "status": "open", "severity": "critical", "file": "b.py", "line": 9,
             "title": "Hardcoded secret in b.py", "message": "m", "fix_hint": "h",
             "verified": True, "scanner": "x", "last_seen_at": 50},
            {"finding_id": "f-high", "user_id": _USER, "project_id": project_id,
             "status": "open", "severity": "high", "file": "c.py", "line": 1,
             "title": "High issue", "message": "m", "fix_hint": "h",
             "verified": True, "scanner": "x", "last_seen_at": 200},
            # Explicitly-unverified chat-audit rows must NEVER surface.
            {"finding_id": "f-unverified", "user_id": _USER, "project_id": project_id,
             "status": "open", "severity": "critical", "file": "d.py", "line": 1,
             "title": "Unverified claim", "message": "m", "fix_hint": "h",
             "verified": False, "scanner": "ora_chat_audit", "last_seen_at": 300},
            # Resolved rows must not surface either.
            {"finding_id": "f-resolved", "user_id": _USER, "project_id": project_id,
             "status": "resolved", "severity": "critical", "file": "e.py", "line": 1,
             "title": "Already fixed", "message": "m", "fix_hint": "h",
             "verified": True, "scanner": "x", "last_seen_at": 400},
        ]
        await db.cto_open_findings.insert_many(rows)

        from services.local_tools import invoke_local_tool
        r = await invoke_local_tool("list_findings", {}, _ctx(project_id))
        assert r is not None and r.get("ok") is True, f"list_findings failed: {r}"
        found = r["findings"]
        assert [f["finding_id"] for f in found] == [
            "f-critical", "f-high", "f-medium",
        ], "severity-ranked, unverified + resolved rows excluded"
        assert r["total_open"] == 3
        assert r["top"]["finding_id"] == "f-critical"
        assert r["top"]["title"] == "Hardcoded secret in b.py"
        assert r["top"]["file"] == "b.py" and r["top"]["line"] == 9
    finally:
        await db.cto_open_findings.delete_many({"project_id": project_id})
        await db.cto_projects.delete_many({"project_id": project_id})


@pytest.mark.asyncio
async def test_list_findings_is_scoped_and_validates_input():
    db = _mongo()
    project_id = f"pytest_iter417_scope_{int(time.time())}"
    other_project = project_id + "_other"
    try:
        for pid, uid in ((project_id, _USER), (other_project, _USER)):
            await db.cto_projects.insert_one({
                "project_id": pid, "user_id": uid,
                "github_owner": "octocat", "github_repo": "Hello-World",
            })
        await db.cto_open_findings.insert_many([
            {"finding_id": "f-mine", "user_id": _USER, "project_id": project_id,
             "status": "open", "severity": "high", "file": "a.py", "line": 1,
             "title": "Mine", "message": "m", "fix_hint": "h",
             "verified": True, "scanner": "x"},
            # Another project's row must never leak across.
            {"finding_id": "f-other-proj", "user_id": _USER, "project_id": other_project,
             "status": "open", "severity": "critical", "file": "a.py", "line": 1,
             "title": "Other project", "message": "m", "fix_hint": "h",
             "verified": True, "scanner": "x"},
            # Another user's row on MY project must never leak either.
            {"finding_id": "f-other-user", "user_id": "someone_else",
             "project_id": project_id, "status": "open", "severity": "critical",
             "file": "a.py", "line": 1, "title": "Other user", "message": "m",
             "fix_hint": "h", "verified": True, "scanner": "x"},
        ])

        from services.local_tools import invoke_local_tool
        r = await invoke_local_tool("list_findings", {}, _ctx(project_id))
        assert r["ok"] is True
        assert [f["finding_id"] for f in r["findings"]] == ["f-mine"]

        # Severity filter narrows; unknown severity is rejected, and a
        # Mongo-operator payload must NOT match every row (injection).
        r2 = await invoke_local_tool(
            "list_findings", {"severity": "high"}, _ctx(project_id))
        assert r2["ok"] is True and len(r2["findings"]) == 1
        r3 = await invoke_local_tool(
            "list_findings", {"severity": {"$ne": "x"}}, _ctx(project_id))
        assert r3["ok"] is False, "operator payload must be rejected, not run"
        r4 = await invoke_local_tool(
            "list_findings", {"severity": "bogus"}, _ctx(project_id))
        assert r4["ok"] is False
    finally:
        await db.cto_open_findings.delete_many(
            {"project_id": {"$in": [project_id, other_project]}})
        await db.cto_projects.delete_many(
            {"project_id": {"$in": [project_id, other_project]}})
