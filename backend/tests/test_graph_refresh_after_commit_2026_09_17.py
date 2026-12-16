"""
tests/test_graph_refresh_after_commit_2026_09_17.py

Founder-reported: Codebase Graph stayed stale (5.5 days old) despite
several real same-day commits. Root cause: the staleness-check-and-
rebuild ("if the graph is >30 min old, rebuild silently") only ever
lived inline inside `_generate_plan` (services/loop_engine.py) — the
full multi-step PLANNING loop. A simple one-shot chat fix (the git-
binary worker in worker_git.py, or the GitHub-API worker in
worker_api.py) never goes through `_generate_plan`, so its commits
never triggered a graph rebuild at all.

Fix: extracted the same check into
`services.graph_builder.refresh_graph_after_commit`, now called
(fire-and-forget) from both one-shot commit workers too.
"""
import time
from unittest.mock import AsyncMock, patch

import pytest

from services.graph_builder import refresh_graph_after_commit


class _FakeCollection:
    def __init__(self, doc):
        self._doc = doc

    async def find_one(self, _q, _proj):
        return self._doc


class _FakeDB:
    def __init__(self, doc):
        self.project_graphs = _FakeCollection(doc)


@pytest.mark.asyncio
async def test_never_built_before_triggers_a_build():
    db = _FakeDB(None)
    with patch("services.graph_builder.build_graph", new=AsyncMock()) as mock_build:
        await refresh_graph_after_commit(
            db=db, project_id="p1", user_id="u1", gh_token="tok",
            gh_owner="o", gh_repo="r", branch="main",
        )
    mock_build.assert_awaited_once()


@pytest.mark.asyncio
async def test_fresh_graph_under_30_minutes_does_not_rebuild():
    db = _FakeDB({"built_at": time.time() - 60})  # 1 minute old
    with patch("services.graph_builder.build_graph", new=AsyncMock()) as mock_build:
        await refresh_graph_after_commit(
            db=db, project_id="p1", user_id="u1", gh_token="tok",
            gh_owner="o", gh_repo="r", branch="main",
        )
    mock_build.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_graph_over_30_minutes_rebuilds():
    # Exact scenario reported: graph is days old, real commit just
    # happened via a one-shot worker — this must now trigger a rebuild.
    db = _FakeDB({"built_at": time.time() - 5.5 * 24 * 3600})  # 5.5 days
    with patch("services.graph_builder.build_graph", new=AsyncMock()) as mock_build:
        await refresh_graph_after_commit(
            db=db, project_id="p1", user_id="u1", gh_token="tok",
            gh_owner="o", gh_repo="r", branch="main",
        )
    mock_build.assert_awaited_once_with(
        db=db, project_id="p1", user_id="u1", gh_token="tok",
        gh_owner="o", gh_repo="r", branch="main",
    )


@pytest.mark.asyncio
async def test_missing_required_args_is_a_safe_noop():
    db = _FakeDB(None)
    with patch("services.graph_builder.build_graph", new=AsyncMock()) as mock_build:
        await refresh_graph_after_commit(
            db=db, project_id="p1", user_id="u1", gh_token="",  # no token
            gh_owner="o", gh_repo="r", branch="main",
        )
    mock_build.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_graph_exception_is_swallowed_never_raises():
    db = _FakeDB(None)
    with patch(
        "services.graph_builder.build_graph",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ):
        # Must not raise — a graph-refresh failure can never affect a
        # task that already shipped successfully.
        await refresh_graph_after_commit(
            db=db, project_id="p1", user_id="u1", gh_token="tok",
            gh_owner="o", gh_repo="r", branch="main",
        )


@pytest.mark.asyncio
async def test_none_db_is_a_safe_noop():
    with patch("services.graph_builder.build_graph", new=AsyncMock()) as mock_build:
        await refresh_graph_after_commit(
            db=None, project_id="p1", user_id="u1", gh_token="tok",
            gh_owner="o", gh_repo="r", branch="main",
        )
    mock_build.assert_not_awaited()


# ─── Wiring lock-in: both one-shot commit workers must call the
# shared helper right after marking the task "done", so a real commit
# through either path actually triggers this check. Source-level
# assertion (matching the existing convention in
# test_iter52_production_bug_fixes.py) — avoids needing to simulate a
# real `git`/GitHub-API commit end-to-end just to prove the wiring.

def _read_src(rel):
    import os
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", rel)
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_git_worker_calls_refresh_after_done_status():
    # Since the Fix #15 unification the git worker is a thin adapter: it
    # must delegate to the shared pipeline (which owns the refresh), not
    # carry its own commit path that could skip the graph refresh.
    src = _read_src("routers/cto_projects/worker_git.py")
    assert "from .worker_api import _run_task_via_api" in src
    assert 'commit_mode="git"' in src
    assert "_set_status" not in src, \
        "git worker grew its own completion path - it must also refresh the graph"


def test_api_worker_calls_refresh_after_done_status():
    src = _read_src("routers/cto_projects/worker_api.py")
    # The refresh follows the success `_set_status(... status="done" ...)`
    # of the shared pipeline (the LAST done-status write precedes it).
    call = src.index("asyncio.create_task(refresh_graph_after_commit(")
    done = src.rindex('status="done"', 0, call)
    assert 0 < call - done < 2500, "refresh must directly follow the done status"
    tail = src[call - 200:call + 700]
    assert "refresh_graph_after_commit" in tail
    assert "asyncio.create_task" in tail
    assert "except Exception" in src[call:call + 900], "must be fire-and-forget"
