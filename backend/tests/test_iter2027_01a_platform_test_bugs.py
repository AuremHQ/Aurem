"""Platform test 2027-01-01 — root-cause regressions (loop path)."""
import asyncio
import json
import sys
import types

import pytest

from services.interaction_contract import forbids_writes


def _run(coro):
    return asyncio.run(coro)


def _stub_llm(monkeypatch, meta):
    llm = types.ModuleType("services.llm")

    async def call_llm_with_meta(*a, **k):
        return dict(meta)

    llm.call_llm_with_meta = call_llm_with_meta
    identity = types.ModuleType("services.identity")
    identity.OR_IDENTITY = "You are ORA."
    monkeypatch.setitem(sys.modules, "services.llm", llm)
    monkeypatch.setitem(sys.modules, "services.identity", identity)


def _plan_meta(files):
    return {"ok": True, "content": json.dumps({
        "title": "T", "files_to_change": files, "bullets": ["look"],
        "estimated_time": "1m",
        "acceptance_criteria": [{"text": "a.py exists",
                                 "check": {"type": "file_exists", "path": "a.py"}}]})}


# ── Bug 1: "don't change anything" must never end in a file write ──
@pytest.mark.parametrize("text", [
    "Check my project but don't change anything",
    "Audit the login flow. Do not modify any files.",
    "Read-only: tell me why signup fails",
    "review the code without changing anything",
    "Login check karo, kuch change mat karo",
    "kuch bhi mat badlo, sirf batao payment kaise chalta hai",
    "Check my project and make no changes",
])
def test_regression_iter2027_01a_no_write_phrases_forbid_writes(text):
    assert forbids_writes(text) is True


@pytest.mark.parametrize("text", [
    "", None,
    "Fix the login bug",
    "Fix the login, don't change anything else",
    "Fix signup but don't touch the code of payments, change only auth.py",
    "Add a read-only field to the profile form",
    "Make the email input read only",
    'Fix the label that says "don\'t change anything"',
    "login theek karo, kuch aur change mat karo",
])
def test_regression_iter2027_01a_real_change_requests_still_write(text):
    assert forbids_writes(text) is False


def test_regression_iter2027_01a_plan_for_no_write_task_has_no_files(monkeypatch):
    from services.loop_engine_plan import _generate_plan
    _stub_llm(monkeypatch, _plan_meta(["a.py", "b.py"]))
    plan = _run(_generate_plan("u1", None, "Check login, don't change anything"))
    assert plan["files_to_change"] == []
    assert plan["read_only"] is True


def test_regression_iter2027_01a_client_cannot_force_read_only_off(monkeypatch):
    """The model's own read_only=false must not decide anything."""
    from services.loop_engine_plan import _generate_plan
    meta = _plan_meta(["a.py"])
    body = json.loads(meta["content"])
    body["read_only"] = True
    meta["content"] = json.dumps(body)
    _stub_llm(monkeypatch, meta)
    plan = _run(_generate_plan("u1", None, "Fix the login bug"))
    assert plan["files_to_change"] == ["a.py"]
    assert plan["read_only"] is False


def test_regression_iter2027_01a_execute_writes_nothing_even_with_stale_files(monkeypatch):
    """A stored plan that still lists files must not generate code."""
    from unittest.mock import AsyncMock, MagicMock

    from services import loop_engine as le
    db = MagicMock()
    monkeypatch.setattr(le, "_persist_session", AsyncMock())
    engine = le.LoopEngine(db, "loop_ro", "u1", None,
                           "Check login, don't change anything")
    engine.context["plan"] = {"files_to_change": ["a.py"]}
    engine._emit = AsyncMock()
    engine._narrate = AsyncMock()
    _run(engine._do_execute())
    assert engine.state == le.LoopState.COMPLETED
    assert engine._emit.await_args.kwargs["data"]["read_only"] is True
    assert "submitted_files" not in engine.context


def test_regression_iter2027_01a_chat_write_tool_blocked(monkeypatch):
    from services import local_tools
    monkeypatch.delenv("INTERACTION_CONTRACT_V1", raising=False)
    ctx = {"user_prompt": "review my app but don't change anything"}
    out = _run(local_tools.invoke_local_tool("write_repo_file", {"path": "a.py"}, ctx))
    assert out["error_class"] == "read_only_request"


def test_regression_iter2027_01a_approve_fix_block_removed_for_no_write():
    from services.interaction_contract import strip_write_offer
    reply = "Found it.\n```aurem-handoff\nfix login\n```"
    assert strip_write_offer("check it, don't change anything", reply) == "Found it."
    assert strip_write_offer("fix the login", reply) == reply
    assert strip_write_offer("don't change anything", "plain answer") == "plain answer"


# ── Bug 2: plan failure message ──
@pytest.mark.parametrize("meta", [
    {"ok": True, "content": "I cannot plan this."},
    {"ok": True, "content": "  "},
])
def test_regression_iter2027_01a_plan_failure_is_plain(monkeypatch, meta):
    from unittest.mock import AsyncMock, MagicMock

    from services import loop_engine as le
    _stub_llm(monkeypatch, meta)
    monkeypatch.setattr(le, "_persist_session", AsyncMock())
    engine = le.LoopEngine(MagicMock(), "loop_pf", "u1", None, "Fix the PIN flow")
    engine._fail = AsyncMock()
    engine._emit = AsyncMock()
    engine._narrate = AsyncMock()
    engine._release_job = AsyncMock()

    async def plan_only():
        from services.loop_engine_plan import _generate_plan
        await _generate_plan("u1", None, "Fix the PIN flow")

    engine._do_plan = plan_only
    _run(_drain(engine))
    phase, reason = engine._fail.await_args.args[:2]
    assert phase == "plan"
    assert reason == "I couldn't make a clear plan. Nothing was changed. Try again."


async def _drain(engine):
    async for _ in engine.start():
        pass


def test_regression_iter2027_01a_provider_error_keeps_detail_once():
    from services.loop_engine_plan import plan_failure_message
    msg = plan_failure_message(RuntimeError(
        "Plan generation failed: model unavailable Try again shortly."))
    assert msg.count("Plan generation failed") == 1
    assert "unavailable" in msg and "Nothing was changed" in msg
    assert "Boom" not in plan_failure_message(ValueError("Boom /app/secret"))


# ── Bug 3: the loop verifier judged a .md file from its first 2,500 chars ──
def _verify_with(monkeypatch, files, reply, originals=None):
    from services import loop_independent_verifier as liv
    seen = {}

    async def fake_one_shot(**kw):
        seen["prompt"] = kw["messages"][1]["content"]
        return reply, {}, None

    async def fake_spec(db, loop_id):
        return {"original_task": "Write the guide", "acceptance_criteria": []}

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(liv, "_one_shot", fake_one_shot)
    monkeypatch.setattr(liv, "_get_spec", fake_spec)
    monkeypatch.setattr(liv, "_log_row", noop)
    monkeypatch.setattr(liv, "_mirror_to_shared_ledger", noop)
    row = _run(liv.verify(None, loop_id="L1", files=files, originals=originals))
    return row, seen["prompt"]


def test_regression_iter2027_01a_verifier_sees_whole_markdown(monkeypatch):
    doc = "# Guide\n" + ("line of text\n" * 600) + "## Final section\n"
    row, prompt = _verify_with(monkeypatch, [{"path": "docs/g.md", "content": doc}],
                               '{"verdict":"yes","reason":"ok"}')
    assert "## Final section" in prompt
    assert row["verdict"] == "yes"


def test_regression_iter2027_01a_verifier_sees_real_diff_of_edit(monkeypatch):
    old = "# Guide\n" + ("keep\n" * 900) + "tail\n"
    new = old.replace("tail", "Added install step")
    _, prompt = _verify_with(monkeypatch, [{"path": "g.md", "content": new}],
                             '{"verdict":"yes","reason":"ok"}', {"g.md": old})
    assert "+Added install step" in prompt and "-tail" in prompt


def test_regression_iter2027_01a_no_reject_from_a_cut_off_view(monkeypatch):
    big = "x" * 30_000
    row, prompt = _verify_with(monkeypatch, [{"path": "big.md", "content": big}],
                               '{"verdict":"no","reason":"file is incomplete"}')
    assert "omitted" in prompt
    assert row["verdict"] == "skipped_partial_view"
    assert "file is incomplete" in row["reason"]


def test_regression_iter2027_01a_full_view_no_still_blocks(monkeypatch):
    row, _ = _verify_with(monkeypatch, [{"path": "a.py", "content": "x = 1\n"}],
                          '{"verdict":"no","reason":"wrong thing"}')
    assert row["verdict"] == "no"


# ── Bug 4: ship history must report what actually happened to the repo ──
def _history(monkeypatch, sessions):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routers import loop as loop_router

    class _Cursor:
        def __init__(self, rows): self.rows = rows
        def sort(self, *a): return self
        def limit(self, n): return self
        async def __aiter__(self):
            for r in self.rows:
                yield r

    class _Sessions:
        def find(self, query, proj):
            return _Cursor([s for s in sessions
                            if s["user_id"] == query["user_id"]
                            and s["project_id"] == query["project_id"]])

    async def fake_dev(auth):
        from fastapi import HTTPException
        if not auth:
            raise HTTPException(401, "no")
        return {"user_id": auth.split()[-1]}

    monkeypatch.setattr(loop_router, "current_dev", fake_dev)
    monkeypatch.setattr(loop_router, "get_db",
                        lambda: types.SimpleNamespace(loop_sessions=_Sessions()))
    app = FastAPI()
    app.include_router(loop_router.router)
    client = TestClient(app)
    path = next(r.path for r in loop_router.router.routes if r.path.endswith("/history"))

    def get(user="u1", project="p1"):
        return client.get(path, params={"project_id": project},
                          headers={"Authorization": f"Bearer {user}"})
    return get


def _sess(state, commit=None, **extra):
    return {"user_id": "u1", "project_id": "p1", "loop_id": "l1", "state": state,
            "context": {"commit": commit} if commit else {}, **extra}


@pytest.mark.parametrize("session,state,passed", [
    (_sess("failed", {"sha": "abc1234"}), "completed", True),
    (_sess("aborted", {"full_sha": "a" * 40}), "completed", True),
    (_sess("completed", {"sha": "abc1234"}), "completed", True),
    (_sess("completed"), "no_changes", False),
    (_sess("failed", {"error": "GitHub refused the push"}), "failed", False),
    (_sess("aborted"), "cancelled", False),
])
def test_regression_iter2027_01a_history_outcome_follows_commit(monkeypatch, session, state, passed):
    item = _history(monkeypatch, [session])().json()["items"][0]
    assert (item["state"], item["all_passed"]) == (state, passed)
    if state == "failed":
        assert item["error"] == "GitHub refused the push"


def test_regression_iter2027_01a_history_marks_pr_ships(monkeypatch):
    s = _sess("completed", {"sha": "abc1234", "pr_url": "https://github.com/o/r/pull/1"})
    assert _history(monkeypatch, [s])().json()["items"][0]["via_pr"] is True


def test_regression_iter2027_01a_history_is_private(monkeypatch):
    get = _history(monkeypatch, [_sess("completed", {"sha": "abc1234"})])
    assert get(user="intruder").json()["items"] == []


@pytest.mark.parametrize("state,commit,code", [
    ("executing", {"sha": "abc1234"}, 400),
    ("failed", {"error": "nothing landed"}, 400),
    ("failed", {"sha": "abc1234", "files": []}, None),
])
def test_regression_iter2027_01a_rollback_allowed_only_when_commit_landed(monkeypatch, state, commit, code):
    from unittest.mock import AsyncMock, MagicMock

    from fastapi import BackgroundTasks, HTTPException

    from routers import loop as loop_router
    db = MagicMock()
    db.loop_sessions.find_one = AsyncMock(return_value={
        "loop_id": "l1", "user_id": "u1", "state": state,
        "context": {"commit": commit}, "rollback_sha": "done_already"})
    monkeypatch.setattr(loop_router, "current_dev", AsyncMock(return_value={"user_id": "u1"}))
    monkeypatch.setattr(loop_router, "get_db", lambda: db)
    with pytest.raises(HTTPException) as err:
        _run(loop_router.rollback_loop(
            "l1", loop_router.LoopRollbackBody(confirm="ROLLBACK"), BackgroundTasks(), "Bearer u1"))
    # A landed commit gets past the state gate to the "already rolled back" check.
    assert err.value.status_code == (code or 409)


def _rollback_db(monkeypatch):
    """Sessions that honour the query filter, so ownership and claims are real."""
    from unittest.mock import AsyncMock

    from routers import loop as loop_router
    from services import pat_vault
    doc = {"loop_id": "l1", "user_id": "u1", "project_id": "p1", "state": "failed",
           "context": {"commit": {"sha": "abc1234"}}}

    class _Sessions:
        async def find_one(self, query, *a):
            await asyncio.sleep(0)
            ok = query["loop_id"] == doc["loop_id"] and query["user_id"] == doc["user_id"]
            return dict(doc) if ok else None

        async def update_one(self, query, update):
            await asyncio.sleep(0)
            blocked = query.get("rollback_status", {}).get("$nin", [])
            if doc.get("rollback_status") in blocked:
                return types.SimpleNamespace(modified_count=0)
            doc.update(update["$set"])
            return types.SimpleNamespace(modified_count=1)

    db = types.SimpleNamespace(
        loop_sessions=_Sessions(),
        cto_projects=types.SimpleNamespace(find_one=AsyncMock(return_value={"project_id": "p1"})))

    async def fake_dev(auth):
        return {"user_id": auth.split()[-1]}

    monkeypatch.setattr(loop_router, "current_dev", fake_dev)
    monkeypatch.setattr(loop_router, "get_db", lambda: db)
    monkeypatch.setattr(pat_vault, "get_repo_token_or_error",
                        AsyncMock(return_value=("t", None, None)))
    return loop_router, doc


def _rollback(loop_router, user, tasks):
    return loop_router.rollback_loop(
        "l1", loop_router.LoopRollbackBody(confirm="ROLLBACK"), tasks, f"Bearer {user}")


def test_regression_iter2027_01a_rollback_is_private(monkeypatch):
    from fastapi import BackgroundTasks, HTTPException
    loop_router, doc = _rollback_db(monkeypatch)
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as err:
        _run(_rollback(loop_router, "u2", tasks))
    assert err.value.status_code == 404
    assert not tasks.tasks and "rollback_status" not in doc


def test_regression_iter2027_01a_double_rollback_queues_one_revert(monkeypatch):
    from fastapi import BackgroundTasks, HTTPException
    loop_router, _ = _rollback_db(monkeypatch)
    tasks = BackgroundTasks()

    async def twice():
        return await asyncio.gather(
            _rollback(loop_router, "u1", tasks), _rollback(loop_router, "u1", tasks),
            return_exceptions=True)

    results = _run(twice())
    assert len(tasks.tasks) == 1
    assert [r.status_code for r in results if isinstance(r, HTTPException)] == [409]


# ── bug 6 — simple modes are enforced by the server, not just relabelled ──
@pytest.mark.parametrize("bad", ["write", "", {"$ne": None}, ["answer"], 1])
def test_regression_iter2027_01a_simple_mode_rejects_other_values(bad):
    from pydantic import ValidationError

    from routers.chat.turn import ChatBody
    with pytest.raises(ValidationError):
        ChatBody(prompt="hi", simple_mode=bad)


@pytest.mark.parametrize("mode,read_only,answers", [
    (None, False, False), ("answer", True, True),
    ("check", True, True), ("change", True, False),
])
def test_regression_iter2027_01a_simple_mode_rules(mode, read_only, answers):
    from routers.chat.turn import ChatBody, answers_only, blocks_direct_writes
    body = ChatBody(prompt="fix my login", simple_mode=mode)
    assert blocks_direct_writes(body) is read_only
    assert answers_only(body) is answers


@pytest.mark.parametrize("mode,read_only", [(None, False), ("answer", True), ("change", True)])
async def test_regression_iter2027_01a_stream_turn_blocks_direct_commit(
        monkeypatch, mode, read_only):
    from types import SimpleNamespace

    from routers.chat import worker
    from routers.chat.turn import ChatBody
    seen = {}

    async def fake_llm(**kw):
        seen.update(kw)
        return {"content": "ok", "tool_invocations": []}

    monkeypatch.setattr(worker, "chat_with_tools", fake_llm)
    state = SimpleNamespace(
        body=ChatBody(prompt="fix my login", simple_mode=mode), user_id="u", jwt_token="j",
        bin_ctx=None, q=asyncio.Queue(), activity={}, sys_for_advisor="", is_founder=False,
        task_state=None, user_tz=None)
    await worker._run_orchestrator(state, "swift", 2, [], {}, "casual")
    assert seen["force_read_only"] is read_only


async def test_regression_iter2027_01a_silent_retry_never_commits(monkeypatch):
    from services import chat_helpers
    seen = {}

    async def fake_llm(**kw):
        seen.update(kw)
        return {"content": "ok"}

    monkeypatch.setattr(chat_helpers, "chat_with_tools", fake_llm)
    await chat_helpers._regenerate_without_recall(
        prompt="p", jwt_token="", extra_sys_no_council="", max_iters=1, session_id="s",
        user_id="u", project_id=None, mode="swift", task_type=None,
        is_founder=False, bin_ctx=None)
    assert seen["force_read_only"] is True


@pytest.mark.parametrize("tool", ["write_repo_file", "patch_repo_file"])
async def test_regression_iter2027_01a_forced_read_only_blocks_both_write_tools(tool):
    from services.local_tools import invoke_local_tool
    ctx = {"force_read_only": True, "user_prompt": "fix it", "user_id": "u"}
    res = await invoke_local_tool(tool, {"path": "a.py", "content": "x"}, ctx)
    assert res["ok"] is False and res["error_class"] == "read_only_request"


def test_regression_iter2027_01a_answer_modes_offer_no_change_card():
    from services.interaction_contract import strip_write_offer
    reply = "Here is why.\n```aurem-handoff\n{\"brief\":\"x\"}\n```"
    assert "aurem-handoff" not in strip_write_offer("fix my login", reply, force=True)
    assert "aurem-handoff" in strip_write_offer("fix my login", reply)


@pytest.mark.parametrize("mode,kept", [("answer", "prompt"), ("check", "prompt"), ("change", "loop")])
async def test_regression_iter2027_01a_answer_modes_never_start_a_loop(monkeypatch, mode, kept):
    from routers.chat import stream
    from routers.chat.turn import ChatBody
    from services import loop_beta

    async def no(*_a, **_k):
        return False

    async def nothing(*_a, **_k):
        return None

    monkeypatch.setattr(loop_beta, "is_user_allowed", lambda _u: (True, None))
    monkeypatch.setattr(loop_beta, "is_kill_switch_on_async", no)
    monkeypatch.setattr(loop_beta, "log_gate_decision", nothing)
    monkeypatch.setattr(stream, "get_db", lambda: None)
    body = ChatBody(prompt="fix my login", execution_mode="loop", simple_mode=mode)
    await stream._chat_stream_handle_loop_mode(body, {"user_id": "u"})
    assert body.execution_mode == kept
