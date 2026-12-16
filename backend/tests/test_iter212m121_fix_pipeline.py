"""
Iter 212m-121 — Bulk + SSE fix pipeline.

Verifies:
  • POST /fix-pipeline/preview returns correct cost split for paying
    user vs founder (is_unlimited bypass).
  • POST /fix-pipeline/bulk requires a project_id and enforces the
    50-finding hard cap.
  • Insufficient-token path returns 402 with shortfall.
  • fix_job_manager event ordering: queued → fix-done → done.
  • SSE stream rejects cross-tenant subscribers.

We deliberately do NOT exercise the live GitHub commit path — that
requires a real PAT + a real repo and is covered separately by the
existing iter 212m-114 finding_fix_applier integration tests.  Here
we mock apply_finding_fix to return a stub result so we can assert
the SSE event shape without burning real LLM/GitHub quota.
"""
from __future__ import annotations

import asyncio
import json
import os
import pytest
from fastapi.testclient import TestClient


class _FakeColl:
    def __init__(self, rows=None):
        self.rows = rows or []

    async def find_one(self, query, projection=None):
        for r in self.rows:
            ok = all(r.get(k) == v for k, v in query.items() if not isinstance(v, dict))
            if ok:
                return dict(r)
        return None

    async def update_one(self, query, update, upsert=False):
        for r in self.rows:
            if all(r.get(k) == v for k, v in query.items() if not isinstance(v, dict)):
                # Handle $inc
                inc = (update.get("$inc") or {})
                for k, v in inc.items():
                    r[k] = (r.get(k) or 0) + v
                class _R:
                    modified_count = 1
                    upserted_id = None
                return _R()
        class _R:
            modified_count = 0
            upserted_id = None
        return _R()

    async def insert_one(self, doc):
        self.rows.append(dict(doc))
        class _R:
            inserted_id = "fake"
        return _R()

    # Session G · Bucket A — production `fix_pipeline` code now calls
    # `db.cto_tasks.aggregate([...])` to compute per-repo counters.
    # Fake returns an empty aggregation result (matches "no prior
    # tasks" state, which is what all the preview/bulk tests want).
    def aggregate(self, pipeline):
        rows = self.rows
        class _AggCur:
            def __init__(self, items): self.items = items
            async def to_list(self, length=None):
                return list(self.items)[: (length or len(self.items))]
            def __aiter__(self):
                async def _gen():
                    for x in list(self.items):
                        yield x
                return _gen()
        # For preview/bulk tests, empty is the correct signal (no
        # prior tasks means no in-flight quota to subtract).
        return _AggCur([])

    async def count_documents(self, query):
        # Same intent as aggregate — no prior data.
        return 0

    # Part 2c C4 — reconcile_findings_against_stored_rows/
    # drop_unverified_findings (now called in strict=True mode by
    # start_bulk_fix) query cto_open_findings.find(...).to_list(...).
    # Same "empty is the correct signal" philosophy as aggregate()
    # above — these tests start from a clean cto_open_findings slate,
    # so every item is legitimately "no matching stored row".
    def find(self, query, projection=None):
        rows = [
            dict(r) for r in self.rows
            if all(r.get(k) == v for k, v in (query or {}).items() if not isinstance(v, dict))
        ]

        class _Cur:
            def __init__(self, items):
                self.items = items

            async def to_list(self, length=None):
                return list(self.items)[: (length if length is not None else len(self.items))]
        return _Cur(rows)


class _FakeDB:
    def __init__(self, user_doc=None, projects=None):
        self.dev_users = _FakeColl([user_doc] if user_doc else [])
        self.cto_projects = _FakeColl(projects or [])
        self.finding_fixes = _FakeColl()
        self.cto_tasks = _FakeColl()
        self.vanguard_ci_findings = _FakeColl()
        # Session G · Bucket A — new collections introduced after this
        # test was originally written; the production pipeline touches
        # each so the fake must present the same surface.  Empty-list
        # backing is fine (all tests here start from a clean slate).
        self.scan_fix_usage = _FakeColl()
        self.scan_fix_jobs = _FakeColl()
        self.topup_alerts = _FakeColl()
        self.incidents = _FakeColl()
        self.loop_events = _FakeColl()

    # Some new callers use `db.get_collection(name)` / `db["name"]` —
    # forward to an on-demand empty collection so a fresh attribute
    # never AttributeError-crashes the test. __getitem__ is the
    # subscript half of the same promise: the Iter 307 token
    # revocation gate in current_dev does db["revoked_tokens"], and
    # without it every authed request 503s with "Could not verify
    # token revocation — try again".
    def __getitem__(self, name):
        return getattr(self, name)

    def __getattr__(self, name):
        # Attribute is only reached when normal lookup fails — safe
        # to allocate a fresh empty _FakeColl.
        coll = _FakeColl()
        object.__setattr__(self, name, coll)
        return coll


@pytest.fixture
def client_paying(monkeypatch):
    """User WITHOUT is_unlimited — pays tokens."""
    from main import app
    from cto_services import db as cto_db

    user_doc = {
        "user_id": "u_paying", "email": "pay@aurem.dev",
        "tokens_remaining": 100,
        "tier": "free", "is_admin": False, "is_unlimited": False,
    }
    db = _FakeDB(user_doc=user_doc)
    with TestClient(app) as c:
        cto_db.set_db(db)
        # Mint a token for the paying user.
        from cto_services.auth import create_token
        token = create_token("u_paying", "pay@aurem.dev")
        c.headers["Authorization"] = f"Bearer {token}"
        yield c, db


@pytest.fixture
def client_founder(monkeypatch):
    """Founder — is_unlimited=true, never charged."""
    from main import app
    from cto_services import db as cto_db

    user_doc = {
        "user_id": "u_founder", "email": "founder@aurem.dev",
        "tokens_remaining": 5,
        "tier": "founder", "is_admin": True, "is_unlimited": True,
    }
    db = _FakeDB(user_doc=user_doc)
    with TestClient(app) as c:
        cto_db.set_db(db)
        from cto_services.auth import create_token
        token = create_token("u_founder", "founder@aurem.dev", is_admin=True)
        c.headers["Authorization"] = f"Bearer {token}"
        yield c, db


_FINDINGS_2 = [
    {"id": "f1", "rule_id": "secret_aws_key",
     "file": "config.py", "line": 12, "vuln": "secret_leak",
     "severity": "critical", "category": "vanguard"},
    {"id": "f2", "rule_id": "sql_string_format",
     "file": "db.py", "line": 5, "vuln": "sql_injection",
     "severity": "high", "category": "vanguard"},
]


# ─── Preview ──────────────────────────────────────────────────────────
def test_preview_paying_user_returns_tokens_and_usd(client_paying):
    # Iter 212m-190 — task-quota model replaced token pricing: the
    # endpoint now returns task-quota fields only (no tokens_cost /
    # usd_cost / balance). A free-tier user cannot fix health-scan
    # (fix_tools = {"visibility-kit"} only), so can_proceed is False
    # with reason fix_not_available_on_tier; the monthly cap is 10.
    # Test name kept (avoid churn); assertions ported to the new shape.
    c, _ = client_paying
    r = c.post("/api/aurem-dev/fix-pipeline/preview",
               json={"project_id": "p1", "findings": _FINDINGS_2})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["count"] == 2
    assert body["tasks_needed"] == 2
    assert body["tasks_remaining"] == 10
    assert body["monthly_task_limit"] == 10
    assert body["is_unlimited"] is False
    assert body["tool_allowed"] is False
    assert body["can_proceed"] is False
    assert body["reason"] == "fix_not_available_on_tier"


def test_preview_founder_shows_zero_cost(client_founder):
    # Iter 212m-190 — founder is unlimited: no task cost, no cap,
    # tool and bulk allowed, can_proceed True (no tokens_cost /
    # usd_cost fields anymore).
    c, _ = client_founder
    r = c.post("/api/aurem-dev/fix-pipeline/preview",
               json={"project_id": "p1", "findings": _FINDINGS_2})
    assert r.status_code == 200
    body = r.json()
    assert body["is_unlimited"] is True
    assert body["tasks_remaining"] is None
    assert body["tool_allowed"] is True
    assert body["bulk_allowed"] is True
    assert body["can_proceed"] is True


def test_preview_rejects_empty_findings(client_paying):
    c, _ = client_paying
    r = c.post("/api/aurem-dev/fix-pipeline/preview",
               json={"project_id": "p1", "findings": []})
    assert r.status_code == 400


def test_preview_insufficient_shortfall(client_paying):
    # Iter 212m-190 — shortfall is now in TASKS, not tokens. Free
    # tier can fix visibility-kit (1 finding, bulk gate passes) but
    # the seeded scan_fix_usage row burns all 10 monthly tasks, so
    # remaining=0 and 1 finding shortfalls by 1.
    from datetime import datetime, timezone
    c, db = client_paying
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    db.scan_fix_usage.rows.append(
        {"user_id": "u_paying", "month": month, "count": 10})
    r = c.post("/api/aurem-dev/fix-pipeline/preview",
               json={"project_id": "p1", "findings": [_FINDINGS_2[0]],
                     "tool": "visibility-kit"})
    assert r.status_code == 200
    body = r.json()
    assert body["can_proceed"] is False
    assert body["reason"] == "insufficient_tasks"
    assert body["tasks_remaining"] == 0
    assert body["shortfall"] == 1


# ─── Bulk start ───────────────────────────────────────────────────────
def test_bulk_start_returns_job_id(client_founder, monkeypatch):
    c, _ = client_founder

    # Part 2b F2 — the bulk job resolves per FILE now; config.py and
    # db.py are different files, so each gets its own apply_file_fixes
    # call, both resolving their one finding successfully.
    async def fake_apply_file(**kw):
        findings = kw["findings"]
        file = kw["file"]
        return {"ok": True, "file": file, "commit_sha": "abc1234",
                "full_sha": "abc1234" + "0" * 33,
                "html_url": "https://github.com/x/y/commit/abc1234",
                "pr_url": "https://github.com/x/y/pull/1",
                "branch": "aurem/fixes-x", "batch_id": "fb_1",
                "results": [{"finding_id": f.get("id"), "rule_id": f.get("rule_id"),
                             "file": file, "status": "resolved"}
                            for f in findings]}

    monkeypatch.setattr(
        "routers.fix_pipeline.apply_file_fixes", fake_apply_file,
    )
    # Skip the live GitHub verification call.
    monkeypatch.setattr(
        "routers.fix_pipeline._verify_commit_exists",
        lambda **kw: _async_return(True),
    )

    r = c.post("/api/aurem-dev/fix-pipeline/bulk",
               json={"project_id": "p1", "findings": _FINDINGS_2})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["job_id"].startswith("fx_")
    assert body["count"] == 2
    assert body["stream"].endswith(body["job_id"])

    # Poll the summary endpoint until the worker finishes (it runs
    # in the same event loop as the TestClient — TestClient pumps
    # background tasks during sleep).
    import time
    summary = None
    for _ in range(20):
        time.sleep(0.1)
        s = c.get(f"/api/aurem-dev/fix-pipeline/summary/{body['job_id']}")
        if s.status_code == 200:
            summary = s.json()
            if summary.get("closed_at"):
                break
    assert summary is not None
    assert summary["total"] == 2
    # Founder path → 2 completed, 0 failed (apply_finding_fix stubbed ok).
    assert summary["completed"] == 2
    assert summary["failed"] == 0
    assert len(summary["results"]) == 2
    assert summary["results"][0]["ok"] is True
    assert summary["results"][0]["commit_sha"] == "abc1234"


def _async_return(x):
    async def _f():
        return x
    return _f()


def test_bulk_rejects_no_project(client_founder):
    c, _ = client_founder
    r = c.post("/api/aurem-dev/fix-pipeline/bulk",
               json={"findings": _FINDINGS_2})
    assert r.status_code == 400


def test_bulk_hard_cap_at_rate_limit_max(client_founder):
    # Iter 212m-179 — cap dropped from 500 to _BULK_MAX_FINDINGS
    # (GitHub secondary rate-limit protection, empirically probed).
    from routers.fix_pipeline import _BULK_MAX_FINDINGS
    c, _ = client_founder
    too_many = [{"id": f"f{i}", "rule_id": "x", "file": "a.py",
                 "category": "vanguard"}
                for i in range(_BULK_MAX_FINDINGS + 1)]
    r = c.post("/api/aurem-dev/fix-pipeline/bulk",
               json={"project_id": "p1", "findings": too_many})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert detail["error"] == "bulk_limit_exceeded"
    assert detail["max"] == _BULK_MAX_FINDINGS


def test_interleave_by_severity_mixes_buckets():
    """Verify the round-robin shuffler produces a mix of severities
    at every position rather than 'all criticals first'."""
    from routers.fix_pipeline import _interleave_by_severity
    raw = (
        [{"id": f"c{i}", "severity": "critical"} for i in range(4)] +
        [{"id": f"h{i}", "severity": "high"}     for i in range(3)] +
        [{"id": f"m{i}", "severity": "medium"}   for i in range(2)] +
        [{"id": f"l{i}", "severity": "low"}      for i in range(1)] +
        [{"id": "u0",  "severity": "info"}]     # trailing unknown
    )
    out = _interleave_by_severity(raw)
    assert len(out) == len(raw)
    # First batch of 4 must contain one of each known severity.
    first4 = [x["severity"] for x in out[:4]]
    assert set(first4) == {"critical", "high", "medium", "low"}
    # Unknown severity sinks to the end.
    assert out[-1]["id"] == "u0"
    # Bucket-internal order preserved (c0 appears before c1).
    crits = [x["id"] for x in out if x["severity"] == "critical"]
    assert crits == ["c0", "c1", "c2", "c3"]


def test_bulk_paying_user_insufficient_tokens(client_paying):
    # Iter 212m-190 — the 402 branch is now insufficient_tasks (task
    # quota), reached only past the tier gates: free tier can fix
    # visibility-kit but not in bulk, so a single finding with all 10
    # monthly tasks already used is what reaches the 402.
    from datetime import datetime, timezone
    c, db = client_paying
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    db.scan_fix_usage.rows.append(
        {"user_id": "u_paying", "month": month, "count": 10})
    r = c.post("/api/aurem-dev/fix-pipeline/bulk",
               json={"project_id": "p1", "findings": [_FINDINGS_2[0]],
                     "tool": "visibility-kit"})
    assert r.status_code == 402
    detail = r.json()["detail"]
    assert detail["error"] == "insufficient_tasks"
    assert detail["needed"] == 1
    assert detail["remaining"] == 0
    assert detail["monthly_task_limit"] == 10


# ─── Job manager unit ─────────────────────────────────────────────────
def test_job_manager_emit_and_subscribe():
    """Verify the in-memory job manager emits + delivers events in
    order, and the terminal sentinel closes the subscription."""
    from services import fix_job_manager as fjm

    async def go():
        job_id = await fjm.create_job(
            db=None, user_id="u1", kind="single", total=1,
        )
        fjm.emit(job_id, "queued", finding_id="f1")
        fjm.emit(job_id, "reading", finding_id="f1")
        fjm.emit(job_id, "fix-done", ok=True, finding_id="f1",
                 commit_sha="abc1234", file="x.py", rule_id="r1")
        await fjm.close(None, job_id, ok=True)
        events = []
        async for ev in fjm.subscribe(job_id):
            events.append(ev["phase"])
        return events

    events = asyncio.run(go())
    assert events[0] == "queued"
    assert "reading" in events
    assert "fix-done" in events
    assert events[-1] == "done"


def test_summary_owner_check(client_founder, client_paying, monkeypatch):
    """A paying user must NOT be able to read a founder's job
    summary (fail-closed 404) but the founder admin reads everyone's."""
    c_f, db_f = client_founder
    _, db_p = client_paying

    # Fixture collision — both fixtures call cto_db.set_db() on the
    # same global and the paying one wins, so the founder's /bulk
    # call would look the founder up in the paying user's fake DB
    # and fail (KeyError 'job_id'). Merge both users into one fake
    # DB so both tokens resolve.
    from cto_services import db as cto_db
    db_p.dev_users.rows.append(db_f.dev_users.rows[0])
    cto_db.set_db(db_p)

    # Part 2b F2 — the bulk job resolves per FILE via
    # apply_file_fixes now (apply_finding_fix no longer exists on
    # the router); same per-file fake shape as
    # test_bulk_start_returns_job_id.
    async def fake_apply_file(**kw):
        findings = kw["findings"]
        file = kw["file"]
        return {"ok": True, "file": file, "commit_sha": "abc1234",
                "full_sha": "abc1234" + "0" * 33,
                "html_url": "https://github.com/x/y/commit/abc1234",
                "pr_url": "https://github.com/x/y/pull/1",
                "branch": "aurem/fixes-x", "batch_id": "fb_1",
                "results": [{"finding_id": f.get("id"), "rule_id": f.get("rule_id"),
                             "file": file, "status": "resolved"}
                            for f in findings]}
    monkeypatch.setattr(
        "routers.fix_pipeline.apply_file_fixes", fake_apply_file,
    )
    monkeypatch.setattr(
        "routers.fix_pipeline._verify_commit_exists",
        lambda **kw: _async_return(True),
    )
    r = c_f.post("/api/aurem-dev/fix-pipeline/bulk",
                 json={"project_id": "p1",
                       "findings": [_FINDINGS_2[0]]})
    job_id = r.json()["job_id"]

    # Same admin can fetch.
    assert c_f.get(f"/api/aurem-dev/fix-pipeline/summary/{job_id}"
                   ).status_code == 200

    # Now log in as a paying user — must NOT read the founder's job.
    # Part 2b R5 fail-closed: a non-owner gets 404 "Job not found"
    # (not 403) so job existence never leaks to a non-owner.
    from main import app
    from cto_services.auth import create_token
    from cto_services import db as cto_db
    db2 = _FakeDB(user_doc={
        "user_id": "u_paying", "email": "pay@aurem.dev",
        "tokens_remaining": 100, "tier": "free",
        "is_admin": False, "is_unlimited": False,
    })
    with TestClient(app) as c2:
        cto_db.set_db(db2)
        c2.headers["Authorization"] = f"Bearer {create_token('u_paying', 'pay@aurem.dev')}"
        r2 = c2.get(f"/api/aurem-dev/fix-pipeline/summary/{job_id}")
        assert r2.status_code == 404
