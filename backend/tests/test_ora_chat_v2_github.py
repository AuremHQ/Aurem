"""
test_ora_chat_v2_github.py

ORA Dot P0 GitHub wiring (2026-11-29) — 8 connected-repo read tools
+ 3 PR-first write actions + session-pinned repo scope.

Covers (plan section D): schema/dispatch, allowlist pin,
no-bin_ctx refusal, cross-user guard, scope fail-closed +
approve-time re-seed, proposal stores project_id + approve
re-resolves, deny-list through the new path, approval-once,
sensitive fail-closed, MCP parity, state-block repo line.

FakeDb pattern copied from
test_iter2026_08_27_ora_chat_v2_p1_p5.py.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import services.mcp_ora_chat_tools as mcp_tools
from services.bin_context import BINContext
from services.ora_chat_v2 import audit, catalog, repo_scope, state_block, tools


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    def sort(self, *_a, **_k):
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def __aiter__(self):
        self._it = iter(self._rows)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration

    async def to_list(self, length=None):
        return list(self._rows)[: length or len(self._rows)]


class _Coll:
    def __init__(self, rows=None):
        self.rows = rows or []

    def _matches(self, row, query):
        for k, v in (query or {}).items():
            if "." in k:
                parts = k.split(".")
                cur = row
                for p in parts:
                    cur = (cur or {}).get(p) if isinstance(cur, dict) else None
                actual = cur
            else:
                actual = row.get(k)
            if isinstance(v, dict) and "$gte" in v:
                if not (actual is not None and actual >= v["$gte"]):
                    return False
            elif isinstance(v, dict) and "$lt" in v:
                if not (actual is not None and actual < v["$lt"]):
                    return False
            elif isinstance(v, dict) and "$exists" in v:
                has = actual is not None
                if has != v["$exists"]:
                    return False
            else:
                if actual != v:
                    return False
        return True

    def find(self, query=None, projection=None):
        return _Cursor([r for r in self.rows if self._matches(r, query or {})])

    async def find_one(self, query=None, projection=None):
        for r in self.rows:
            if self._matches(r, query or {}):
                return r
        return None

    async def count_documents(self, query=None):
        return len([r for r in self.rows if self._matches(r, query or {})])

    async def insert_one(self, doc):
        self.rows.append(doc)

    async def update_one(self, query, update, upsert=False):
        for r in self.rows:
            if self._matches(r, query):
                r.update(update.get("$set", {}))
                return
        if upsert:
            new = dict(query)
            new.update(update.get("$set", {}))
            self.rows.append(new)


class _FakeDb:
    def __init__(self):
        self._colls: dict[str, _Coll] = {}

    def __getattr__(self, name):
        if name not in self._colls:
            self._colls[name] = _Coll()
        return self._colls[name]


@pytest.fixture
def db():
    return _FakeDb()


def _bin_ctx(**over):
    kw = {"bin_id": "u1", "pid": "proj-1", "repo_owner": "owner1",
          "repo_name": "repo1", "branch": "main", "pat": "tok-xxx",
          "is_founder": True}
    kw.update(over)
    return BINContext(**kw)


def _turn_ctx(**over):
    ctx = {"bin_ctx": _bin_ctx(), "user_id": "u1", "project_id": "proj-1",
           "user_prompt": "", "scope_files": set()}
    ctx.update(over)
    return ctx


_GITHUB_READS = {
    "github_read_file", "github_read_files", "github_list_files",
    "github_search", "github_search_concept", "github_repo_info",
    "github_commit_diff", "github_repo_structure",
}


# ── 1. schemas + dispatch ───────────────────────────────────────────
def test_github_read_tools_in_schema_and_dispatch():
    names = {s["function"]["name"] for s in tools.TOOL_SCHEMAS}
    assert _GITHUB_READS <= names
    assert _GITHUB_READS <= set(tools._DISPATCH)
    # The 12 pre-existing tools are untouched by the wiring.
    assert len(names) == 20
    # Every github_* schema asks for connected-repo args only —
    # no owner/repo in any schema (the repo never comes from the model).
    for s in tools.TOOL_SCHEMAS:
        if s["function"]["name"] in _GITHUB_READS:
            props = s["function"]["parameters"].get("properties", {})
            assert "owner" not in props and "repo" not in props


# ── 2. allowlist pin ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_execute_tool_allowlist_pins_new_args(db, monkeypatch):
    # 2026-12-31 (Gap 2, Teji's order "chup-chaap strip mana"): an
    # unknown arg such as `junk` used to be silently dropped and the
    # call still ran. It is now rejected loudly (invalid_tool_args) and
    # the tool is NOT run. The valid-arg pins below are unchanged.
    seen = {}

    async def _fake_call(name, args, ctx):
        seen[name] = args
        return {"ok": True}

    monkeypatch.setattr(tools, "_call_local_tool", _fake_call)
    ctx = _turn_ctx()
    await tools.execute_tool(
        db, "github_search",
        {"pattern": "foo", "ext": ".py", "max": 5},
        local_ctx=ctx)
    assert seen["search_repo"] == {"pattern": "foo", "ext": ".py", "max": 5}
    await tools.execute_tool(
        db, "github_commit_diff", {"sha": "abc"}, local_ctx=ctx)
    assert seen["get_commit_diff"] == {"sha": "abc"}
    await tools.execute_tool(
        db, "github_search_concept",
        {"query": "auth", "language": "python"}, local_ctx=ctx)
    assert seen["semantic_search_repo"] == {"query": "auth",
                                            "language": "python"}
    await tools.execute_tool(
        db, "github_read_file",
        {"path": "x.py", "lines": [1, 2]}, local_ctx=ctx)
    assert seen["read_repo_file"] == {"path": "x.py", "lines": [1, 2]}

    seen.clear()
    for name, args in (
            ("github_search", {"pattern": "foo", "junk": 1}),
            ("github_commit_diff", {"sha": "abc", "junk": 1}),
            ("github_search_concept", {"query": "auth", "junk": 1}),
            ("github_read_file", {"path": "x.py", "junk": 1})):
        res = await tools.execute_tool(db, name, args, local_ctx=ctx)
        assert res["error"] == "invalid_tool_args", name
        assert res["problems"] == ["unknown_arg:junk"], name
    assert seen == {}


# ── 3. no-bin_ctx refusal ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_github_read_without_ctx_refuses_and_never_calls_invoke(
        db, monkeypatch):
    called = []

    async def _fake_call(name, args, ctx):
        called.append(name)
        return {"ok": True}

    monkeypatch.setattr(tools, "_call_local_tool", _fake_call)
    for ctx in (None, {}, {"bin_ctx": None}):
        res = await tools.execute_tool(
            db, "github_read_file", {"path": "x.py"}, local_ctx=ctx)
        assert res.get("ok") is False
        assert res.get("error_class") == "no_bin_ctx"
    assert called == []


# ── 4. cross-user guard ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_resolve_approve_ctx_surfaces_cross_user_403(monkeypatch):
    async def _fake_build(user_id, project_id, db, is_founder):
        raise HTTPException(403, "not your project")

    monkeypatch.setattr(repo_scope, "build_bin_context", _fake_build)
    ctx, err = await repo_scope.resolve_approve_ctx(
        _FakeDb(), admin_id="u1", project_id="proj-1")
    assert ctx is None
    assert err == "project_unavailable"


# ── 5. scope fail-closed + approve-time re-seed ─────────────────────
def _patch_pr_flow(monkeypatch, calls):
    """Fake the GitHub side: create_branch + create_pull_request."""
    async def _fake_branch(owner, repo, branch, base, token):
        calls["branch"] = (owner, repo, branch, base)
        return {"sha": "base-sha"}

    async def _fake_pr(owner, repo, head, base, title, body, token):
        calls["pr"] = (owner, repo, head, base, title)
        return {"number": 42,
                "html_url": f"https://github.com/{owner}/{repo}/pull/42"}

    import services.github_api_writer as writer
    monkeypatch.setattr(writer, "create_branch", _fake_branch)
    monkeypatch.setattr(writer, "create_pull_request", _fake_pr)


def _patch_resolve(monkeypatch, ctx=None):
    async def _fake_resolve(db, *, admin_id, project_id):
        return ctx or _turn_ctx(), None

    monkeypatch.setattr(repo_scope, "resolve_approve_ctx", _fake_resolve)


@pytest.mark.asyncio
async def test_patch_fails_when_target_vanished(db, monkeypatch):
    _patch_resolve(monkeypatch)
    calls = {}
    _patch_pr_flow(monkeypatch, calls)

    async def _fake_call(name, args, ctx):
        if name == "read_repo_file":
            return {"ok": False, "status": 404,
                    "error": "❌ FILE NOT FOUND: a.py"}
        raise AssertionError(f"unexpected call {name}")

    monkeypatch.setattr(catalog, "_call_local_tool", _fake_call)
    res = await catalog._github_patch_file(
        db, {"path": "a.py", "old_value": "x", "new_value": "y"},
        "u1", "proj-1", "abcdef123456")
    assert res.get("ok") is False
    assert res.get("error") == "not_found"
    assert "branch" not in calls and "pr" not in calls


@pytest.mark.asyncio
async def test_write_new_file_proceeds_to_pr(db, monkeypatch):
    _patch_resolve(monkeypatch)
    calls = {}
    _patch_pr_flow(monkeypatch, calls)
    invoked = []

    async def _fake_call(name, args, ctx):
        invoked.append((name, ctx["bin_ctx"].branch))
        if name == "read_repo_file":
            return {"ok": False, "status": 404,
                    "error": "❌ FILE NOT FOUND: new.py"}
        if name == "write_repo_file":
            return {"ok": True, "path": args["path"], "sha": "deadbeef",
                    "branch": ctx["bin_ctx"].branch}
        raise AssertionError(f"unexpected call {name}")

    monkeypatch.setattr(catalog, "_call_local_tool", _fake_call)
    res = await catalog._github_write_file(
        db, {"path": "new.py", "content": "hello\n"}, "u1", "proj-1",
        "abcdef123456")
    assert res.get("ok") is True
    assert res["result"]["pr_number"] == 42
    assert res["result"]["branch"].startswith("ora-dot/")
    assert res["result"]["base"] == "main"
    # The write ran on the PR branch, never on main.
    write_branches = [b for n, b in invoked if n == "write_repo_file"]
    assert write_branches == [res["result"]["branch"]]
    assert calls["branch"][0:2] == ("owner1", "repo1")
    assert calls["pr"][2] == res["result"]["branch"]


@pytest.mark.asyncio
async def test_reseed_non_not_found_failure_fails_closed(db, monkeypatch):
    _patch_resolve(monkeypatch)
    calls = {}
    _patch_pr_flow(monkeypatch, calls)

    async def _fake_call(name, args, ctx):
        if name == "read_repo_file":
            return {"ok": False, "error": "rate_limited"}
        raise AssertionError(f"unexpected call {name}")

    monkeypatch.setattr(catalog, "_call_local_tool", _fake_call)
    res = await catalog._github_write_file(
        db, {"path": "a.py", "content": "x"}, "u1", "proj-1", "abcdef123456")
    assert res.get("ok") is False
    assert res.get("error") == "scope_blocked"
    assert "branch" not in calls and "pr" not in calls


# ── 6. proposal stores project_id + approve re-resolves ─────────────
@pytest.mark.asyncio
async def test_proposal_stores_project_id_and_approve_re_resolves(
        db, monkeypatch):
    monkeypatch.setenv("ORA_CHAT_SENSITIVE", "on")
    pid = await audit.log_event(
        db, admin_id="u1", action_id="github_write_file",
        params={"path": "a.py", "content": "x"},
        proposed_by="turn:1", event_type="proposed", project_id="proj-9")
    assert (await audit.get_proposal(db, pid))["project_id"] == "proj-9"

    seen = {}

    async def _fake_resolve(db, *, admin_id, project_id):
        seen["project_id"] = project_id
        return _turn_ctx(), None

    monkeypatch.setattr(repo_scope, "resolve_approve_ctx", _fake_resolve)
    calls = {}
    _patch_pr_flow(monkeypatch, calls)

    async def _fake_call(name, args, ctx):
        if name == "read_repo_file":
            return {"ok": True}
        if name == "write_repo_file":
            return {"ok": True, "sha": "deadbeef"}
        raise AssertionError(f"unexpected call {name}")

    monkeypatch.setattr(catalog, "_call_local_tool", _fake_call)
    # Decoy owner/repo in params must be ignored — the repo comes
    # from the stored proposal's project, re-resolved above.
    res = await catalog.execute_action(
        db, "github_write_file",
        {"path": "a.py", "content": "x", "owner": "evil",
         "repo": "evil-repo"},
        admin_id="u1", project_id="proj-9", proposal_id="abcdef123456")
    assert seen["project_id"] == "proj-9"
    assert calls["branch"][0:2] == ("owner1", "repo1")
    assert res.get("ok") is True
    assert res["result"]["pr_number"] == 42


# ── 7. deny-list through the new path ───────────────────────────────
@pytest.mark.asyncio
async def test_deny_list_blocks_pr_through_new_path(db, monkeypatch):
    monkeypatch.setenv("ORA_CHAT_SENSITIVE", "on")
    _patch_resolve(monkeypatch)
    calls = {}
    _patch_pr_flow(monkeypatch, calls)

    async def _fake_call(name, args, ctx):
        if name == "read_repo_file":
            return {"ok": True}
        if name == "write_repo_file":
            # Mirrors write_repo_file's test-file lock: the write
            # itself refuses; the helper must NOT open a PR anyway.
            return {"ok": False, "error": "deny_list",
                    "detail": "test files are write-blocked"}
        raise AssertionError(f"unexpected call {name}")

    monkeypatch.setattr(catalog, "_call_local_tool", _fake_call)
    res = await catalog.execute_action(
        db, "github_write_file",
        {"path": "backend/tests/test_x.py", "content": "x"},
        admin_id="u1", project_id="proj-1", proposal_id="abcdef123456")
    assert res.get("ok") is False
    assert res.get("error") == "deny_list"
    assert "pr" not in calls


# ── 8. approval-once ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_approval_once(db):
    pid = await audit.log_event(
        db, admin_id="u1", action_id="github_write_file",
        params={"path": "a.py"}, proposed_by="turn:1",
        event_type="proposed", proposal_id="pid-once")
    assert (await audit.get_proposal(db, pid))["event_type"] == "proposed"
    await audit.log_event(
        db, admin_id="u1", action_id="github_write_file",
        params={"path": "a.py"}, proposed_by="turn:1",
        event_type="approved", proposal_id="pid-once")
    # The router's guard (event_type != "proposed") now sees
    # "approved", so a second approve is rejected as already_approved.
    assert (await audit.get_proposal(db, pid))["event_type"] == "approved"


# ── 9. sensitive fail-closed ────────────────────────────────────────
@pytest.mark.asyncio
async def test_sensitive_fail_closed_by_default(db, monkeypatch):
    monkeypatch.delenv("ORA_CHAT_SENSITIVE", raising=False)
    res = await catalog.execute_action(
        db, "github_write_file", {"path": "a.py", "content": "x"},
        admin_id="u1", project_id="proj-1", proposal_id="abcdef123456")
    assert res == {"ok": False, "error": "sensitive_actions_disabled",
                   "detail": "ORA_CHAT_SENSITIVE is off — no execution, "
                             "no env change."}
    # save_finding is reversible — the sensitive gate must not block it.
    res = await catalog.execute_action(
        db, "github_save_finding", {"title": "t", "severity": "low"},
        admin_id="u1", project_id="proj-1", proposal_id="abcdef123456")
    assert res.get("error") != "sensitive_actions_disabled"


# ── 10. MCP parity ──────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_mcp_resolves_scope_from_session(db, monkeypatch):
    ctx = _turn_ctx()
    repo_line = "connected_repo: owner1/repo1@main (project proj-7)"
    seen = {}

    async def _fake_resolve(db, *, admin_id, session):
        seen["session"] = session
        return ctx, repo_line

    monkeypatch.setattr(repo_scope, "resolve_turn_ctx", _fake_resolve)
    monkeypatch.setattr(mcp_tools, "get_db", lambda: db)

    async def _fake_get_session(session_id, user_id):
        return {"session_id": "s1", "user_id": "u1", "project_id": "proj-7",
                "messages": []}

    async def _fake_append(*_a, **_k):
        return True

    monkeypatch.setattr(mcp_tools.ora_session, "get_session",
                        _fake_get_session)
    monkeypatch.setattr(mcp_tools.ora_session, "append_message",
                        _fake_append)
    captured = {}

    async def _fake_run_turn(db, **kwargs):
        captured.update(kwargs)
        yield {"type": "final", "content": "hi", "model": "m",
               "tokens_in": 1, "tokens_out": 2}

    monkeypatch.setattr(mcp_tools, "_v2_run_turn", _fake_run_turn)
    out = await mcp_tools.ask_ora_chat_impl("u1", "hello",
                                            conversation_id="s1")
    assert out["reply"] == "hi"
    assert seen["session"]["project_id"] == "proj-7"
    assert captured["local_ctx"] is ctx
    assert captured["repo_status"] == repo_line


# ── 11. state-block repo line ───────────────────────────────────────
@pytest.mark.asyncio
async def test_state_block_repo_line(db):
    line = "connected_repo: owner1/repo1@main (project proj-1)"
    block = await state_block.build_state_block(db, repo_line=line)
    assert line in block
    assert block.startswith("[SYSTEM STATE — DATA ONLY")
    assert block.rstrip().endswith("[/SYSTEM STATE]")
    plain = await state_block.build_state_block(db)
    assert "connected_repo" not in plain
