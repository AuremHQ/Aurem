"""Scope record + cost-before + tool selection (Teji 2026-12-31).

Written BEFORE the code (fail-first). Mongo = mongomock; the route is
driven through the real FastAPI router with auth/wallet patched at the
package level like the other cto_projects tests.
"""
import asyncio
import json
import math
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
CASES = json.loads((BACKEND / "evals" / "tool_select_cases.json").read_text("utf-8"))["cases"]


# ------------------------------------------------------------------ scope
class TestScope:
    def test_scope_has_task_not_success_risk(self):
        from services import task_brief as tb
        s = tb.build_scope("fix the login button color in Header.jsx", files=["Header.jsx"])
        assert s["task"].startswith("fix the login button")
        assert s["not_doing"] and s["success"] and isinstance(s["risks"], list)
        assert any("Header.jsx" in x or "named" in x for x in s["not_doing"])

    def test_protected_paths_listed_in_not_doing(self):
        from services import task_brief as tb
        s = tb.build_scope("add a small helper")
        blob = " ".join(s["not_doing"]).lower()
        assert "auth" in blob and "payment" in blob and ".env" in blob

    def test_user_negation_is_captured(self):
        from services import task_brief as tb
        s = tb.build_scope("update the footer text but do not touch the pricing page")
        assert any("pricing page" in x for x in s["not_doing"])

    def test_risk_detected_with_mitigation(self):
        from services import task_brief as tb
        s = tb.build_scope("change the stripe payment webhook and delete old users")
        ids = " ".join(r["risk"] for r in s["risks"]).lower()
        assert "payment" in ids and "delet" in ids
        assert all(r["mitigation"].strip() for r in s["risks"])
        assert tb.validate_scope(s) == []

    def test_validate_fails_when_a_mitigation_is_empty(self):
        from services import task_brief as tb
        s = tb.build_scope("change the stripe payment webhook and delete old users")
        s["risks"][0]["mitigation"] = "  "
        probs = tb.validate_scope(s)
        assert probs and "mitigation" in probs[0]

    def test_validate_fails_on_missing_success(self):
        from services import task_brief as tb
        s = tb.build_scope("x")
        s["success"] = []
        assert tb.validate_scope(s)

    @pytest.mark.parametrize("bad", [None, "", "   ", 12, ["a"], {"$ne": 1}])
    def test_odd_inputs_never_crash(self, bad):
        from services import task_brief as tb
        s = tb.build_scope(bad)
        assert isinstance(s["task"], str) and len(s["task"]) <= 300

    def test_huge_and_unicode_prompt_is_cut(self):
        from services import task_brief as tb
        s = tb.build_scope("बटन ठीक करो " * 500)
        assert len(s["task"]) <= 300

    def test_out_of_scope_write_is_flagged_via_drift_guard(self):
        from services import task_brief as tb
        s = tb.build_scope("fix Header.jsx", files=["src/Header.jsx"])
        assert tb.is_out_of_scope(s, "src/Footer.jsx") is True
        assert tb.is_out_of_scope(s, "src/Header.jsx") is False
        assert tb.is_out_of_scope(s, "backend/routers/payments.py") is True  # protected

    def test_no_files_named_means_no_file_drift_only_protected(self):
        from services import task_brief as tb
        s = tb.build_scope("fix the button")
        assert tb.is_out_of_scope(s, "src/x.jsx") is False
        assert tb.is_out_of_scope(s, ".env") is True


# ------------------------------------------------------------------- cost
class TestEstimate:
    def test_estimate_has_tokens_usd_cap_and_source(self):
        from services import task_brief as tb
        e = tb.estimate_cost("fix Header.jsx", ["Header.jsx"])
        for k in ("tokens", "usd", "cap_tokens", "cap_usd", "source", "wallet_tokens"):
            assert k in e
        assert e["cap_tokens"] >= e["tokens"] > 0
        assert e["cap_usd"] >= e["usd"] > 0
        assert e["source"] == "heuristic_not_measured"

    def test_wallet_tokens_come_from_price_table(self):
        from config.token_pricing import tokens_for
        from services import task_brief as tb
        assert tb.estimate_cost("x", [])["wallet_tokens"] == tokens_for("fix")

    def test_more_files_cost_more(self):
        from services import task_brief as tb
        a = tb.estimate_cost("x", ["a.py"])["tokens"]
        b = tb.estimate_cost("x", ["a.py", "b.py", "c.py"])["tokens"]
        assert b > a

    def test_file_count_is_bounded(self):
        from services import task_brief as tb
        a = tb.estimate_cost("x", [f"f{i}.py" for i in range(50)])["tokens"]
        b = tb.estimate_cost("x", [f"f{i}.py" for i in range(500)])["tokens"]
        assert a == b

    def test_cap_never_above_hard_ceiling(self):
        from services import task_brief as tb
        e = tb.estimate_cost("y" * 100000, [f"f{i}.py" for i in range(40)])
        assert e["cap_tokens"] <= tb.ABS_CAP_TOKENS

    def test_measured_history_replaces_heuristic(self):
        from services import task_brief as tb
        e = tb.estimate_cost("x", ["a.py"], history_tokens=[8000, 9000, 10000, 11000, 12000])
        assert e["source"] == "measured_median_of_5"
        assert e["tokens"] == 10000

    def test_short_history_is_not_trusted(self):
        from services import task_brief as tb
        e = tb.estimate_cost("x", ["a.py"], history_tokens=[1, 2, 3, 4])
        assert e["source"] == "heuristic_not_measured"

    @pytest.mark.parametrize("bad", [[-5, 0, None, "x", 10], [float("nan")] * 6, [10**12] * 6])
    def test_garbage_history_is_ignored_or_bounded(self, bad):
        from services import task_brief as tb
        e = tb.estimate_cost("x", ["a.py"], history_tokens=bad)
        assert math.isfinite(e["usd"]) and 0 < e["tokens"] <= tb.ABS_CAP_TOKENS

    def test_maxx_costs_more_than_plain(self):
        from services import task_brief as tb
        assert tb.estimate_cost("x", ["a.py"], maxx=True)["usd"] > tb.estimate_cost("x", ["a.py"])["usd"]

    def test_over_cap(self):
        from services import task_brief as tb
        e = tb.estimate_cost("x", ["a.py"])
        assert tb.over_cap(e["cap_tokens"] + 1, e) is True
        assert tb.over_cap(e["cap_tokens"], e) is False
        assert tb.over_cap(None, e) is False
        assert tb.over_cap(-3, e) is False

    def test_actual_vs_estimate_reports_real_numbers(self):
        from services import task_brief as tb
        e = tb.estimate_cost("x", ["a.py"])
        r = tb.actual_vs_estimate(e, e["tokens"] * 2)
        assert r["estimate_tokens"] == e["tokens"] and r["actual_tokens"] == e["tokens"] * 2
        assert r["diff_pct"] == 100.0 and r["actual_usd"] > 0
        assert tb.actual_vs_estimate(e, None)["actual_tokens"] == "NOT MEASURED"


class TestScreen:
    def test_three_lines_with_numbers_and_no_raw_error(self):
        from services import task_brief as tb
        s = tb.build_scope("fix Header.jsx", files=["Header.jsx"])
        e = tb.estimate_cost("fix Header.jsx", ["Header.jsx"])
        txt = tb.render_screen(s, e)
        assert len(txt.splitlines()) == 3
        assert str(e["tokens"]) in txt.replace(",", "") and "$" in txt
        assert "heuristic" in txt.lower() or "andaaz" in txt.lower()
        assert "Traceback" not in txt and "Exception" not in txt


# ---------------------------------------------------------- wired: submit


class TestSubmitWiring:
    @pytest.fixture
    def env(self, monkeypatch):
        import mongomock
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import routers.cto_projects as pkg

        class AsyncCol:
            def __init__(self, col): self._c = col
            async def find_one(self, *a, **k): return self._c.find_one(*a, **k)
            async def insert_one(self, d): return self._c.insert_one(d)
            async def update_one(self, *a, **k): return self._c.update_one(*a, **k)
            async def find_one_and_update(self, *a, **k): return self._c.find_one_and_update(*a, **k)
            def find(self, *a, **k):
                cur = self._c.find(*a, **k)
                class It:
                    def sort(s, *x, **y): return It2(cur.sort(*x, **y))
                    def limit(s, n): return It2(cur.limit(n))
                    def __aiter__(s): return It2(cur).__aiter__()
                class It2:
                    def __init__(s, c): s.c = c
                    def sort(s, *x, **y): return It2(s.c.sort(*x, **y))
                    def limit(s, n): return It2(s.c.limit(n))
                    def __aiter__(s):
                        s.i = iter(list(s.c)); return s
                    async def __anext__(s):
                        try: return next(s.i)
                        except StopIteration: raise StopAsyncIteration
                    async def to_list(s, n=None): return list(s.c)
                return It()
        class DB:
            def __init__(s): s._d = mongomock.MongoClient().db
            def __getattr__(s, n): return AsyncCol(getattr(s._d, n))
        db = DB()
        db._d.cto_projects.insert_one({"project_id": "p1", "user_id": "u1", "repo_index_summary": "", "preview_url": None})
        monkeypatch.setattr(pkg, "require_db", lambda: db)
        monkeypatch.setattr(pkg, "get_db", lambda: db)

        async def dev(_a): return {"user_id": "u1", "email": "a@b.c", "tier": "pro", "is_admin": False}
        async def ok(*_a, **_k): return None
        monkeypatch.setattr(pkg, "current_dev", dev)
        monkeypatch.setattr(pkg, "assert_has_budget", ok)
        monkeypatch.setattr(pkg, "assert_has_task_budget", ok)
        ran = []
        async def fake_run(*a, **k): ran.append(a[0])
        monkeypatch.setattr(pkg, "_run_task", fake_run)
        import services.fix_entitlement as fe
        monkeypatch.setattr(fe, "assert_fix_entitled", ok)
        import services.wallet as w
        monkeypatch.setattr(w, "assert_wallet", lambda *a, **k: asyncio.sleep(0, {}))
        import services.ora_context as oc
        class Ctx:  # minimal BINContext
            pat = "x"
        async def bc(**k): return Ctx()
        monkeypatch.setattr(oc, "build_ora_context", bc)
        app = FastAPI(); app.include_router(pkg.router, prefix="/api/aurem-dev")
        return TestClient(app), db, ran

    def _post(self, c, path, **body):
        base = {"project_id": "p1", "task": "fix the login button color in Header.jsx", "files": ["Header.jsx"]}
        base.update(body)
        return c.post(path, json=base, headers={"Authorization": "Bearer t"})

    def test_flag_off_submit_unchanged_no_brief(self, env, monkeypatch):
        monkeypatch.delenv("TASK_BRIEF_ENABLED", raising=False)
        c, db, _ran = env
        r = self._post(c, "/api/aurem-dev/cto/tasks/submit")
        assert r.status_code == 200, r.text
        doc = db._d.cto_tasks.find_one({"task_id": r.json()["task_id"]})
        assert "brief" not in doc

    def test_brief_endpoint_returns_scope_estimate_screen(self, env, monkeypatch):
        monkeypatch.setenv("TASK_BRIEF_ENABLED", "1")
        c, db, ran = env
        r = self._post(c, "/api/aurem-dev/cto/tasks/brief")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["scope"]["success"] and j["estimate"]["tokens"] > 0 and len(j["screen"].splitlines()) == 3
        assert db._d.cto_tasks.count_documents({}) == 0     # preview spends nothing
        assert ran == []

    def test_submit_stores_brief_on_task(self, env, monkeypatch):
        monkeypatch.setenv("TASK_BRIEF_ENABLED", "1")
        c, db, _ran = env
        r = self._post(c, "/api/aurem-dev/cto/tasks/submit")
        assert r.status_code == 200, r.text
        doc = db._d.cto_tasks.find_one({"task_id": r.json()["task_id"]})
        assert doc["brief"]["scope"]["task"] and doc["brief"]["estimate"]["cap_tokens"] > 0

    def test_estimate_above_users_cap_stops_and_asks_no_task_no_spend(self, env, monkeypatch):
        monkeypatch.setenv("TASK_BRIEF_ENABLED", "1")
        c, db, ran = env
        r = self._post(c, "/api/aurem-dev/cto/tasks/submit", max_cost_usd=0.0001)
        assert r.status_code == 409
        d = r.json()["detail"]
        assert d["error"] == "cost_cap_confirm_needed" and d["screen"]
        assert db._d.cto_tasks.count_documents({}) == 0 and ran == []
        assert "Traceback" not in json.dumps(d)

    def test_explicit_ack_lets_it_through(self, env, monkeypatch):
        monkeypatch.setenv("TASK_BRIEF_ENABLED", "1")
        c, _db, _ran = env
        r = self._post(c, "/api/aurem-dev/cto/tasks/submit", max_cost_usd=0.0001, cost_ack=True)
        assert r.status_code == 200, r.text

    @pytest.mark.parametrize("bad", [-1, "abc", {"$ne": 1}, float("inf")])
    def test_bad_cap_values_rejected_cleanly(self, env, monkeypatch, bad):
        monkeypatch.setenv("TASK_BRIEF_ENABLED", "1")
        c, db, _ran = env
        try:
            r = self._post(c, "/api/aurem-dev/cto/tasks/submit", max_cost_usd=bad)
        except (ValueError, TypeError):   # json cannot carry inf: client side
            return
        assert r.status_code in (409, 422)
        assert db._d.cto_tasks.count_documents({}) == 0

    def test_brief_of_another_users_project_is_404(self, env, monkeypatch):
        monkeypatch.setenv("TASK_BRIEF_ENABLED", "1")
        c, _db, _ran = env
        r = self._post(c, "/api/aurem-dev/cto/tasks/brief", project_id="someone-elses")
        assert r.status_code in (403, 404)

    def test_brief_endpoint_off_when_flag_off(self, env, monkeypatch):
        monkeypatch.delenv("TASK_BRIEF_ENABLED", raising=False)
        c, _db, _ran = env
        assert self._post(c, "/api/aurem-dev/cto/tasks/brief").status_code == 404

    def test_client_cannot_inject_brief_or_cap_fields(self, env, monkeypatch):
        monkeypatch.setenv("TASK_BRIEF_ENABLED", "1")
        c, db, _ran = env
        r = self._post(c, "/api/aurem-dev/cto/tasks/submit",
                       brief={"estimate": {"cap_tokens": 10**9}}, cost_cap_tokens=10**9)
        assert r.status_code == 200
        doc = db._d.cto_tasks.find_one({"task_id": r.json()["task_id"]})
        assert doc["brief"]["estimate"]["cap_tokens"] <= 60000


# ------------------------------------------------------ runtime cap + actual
class TestRuntime:
    def test_guard_raises_when_tokens_used_over_cap(self):
        from services import task_brief as tb
        doc = {"tokens_used": 5000, "brief": {"estimate": {"cap_tokens": 4000}}}
        with pytest.raises(tb.CostCapReached):
            tb.assert_under_cap(doc)

    def test_guard_silent_under_cap_or_without_brief(self):
        from services import task_brief as tb
        tb.assert_under_cap({"tokens_used": 10, "brief": {"estimate": {"cap_tokens": 4000}}})
        tb.assert_under_cap({"tokens_used": 10**9})
        tb.assert_under_cap(None)

    def test_guard_respects_ack_extra(self):
        from services import task_brief as tb
        tb.assert_under_cap({"tokens_used": 5000, "cost_ack": True, "brief": {"estimate": {"cap_tokens": 4000}}})

    def test_cost_cap_reached_message_has_no_raw_error(self):
        from services import task_brief as tb
        assert "Traceback" not in str(tb.CostCapReached())

    def test_record_actual_writes_estimate_vs_actual(self):
        import mongomock

        from services import task_brief as tb
        d = mongomock.MongoClient().db
        e = tb.estimate_cost("x", ["a.py"])
        d.cto_tasks.insert_one({"task_id": "t1", "tokens_used": e["tokens"] * 2, "brief": {"estimate": e}})
        class A:
            async def find_one(s, *a, **k): return d.cto_tasks.find_one(*a, **k)
            async def update_one(s, *a, **k): return d.cto_tasks.update_one(*a, **k)
        class DB:
            cto_tasks = A()
        r = asyncio.get_event_loop().run_until_complete(tb.record_actual(DB(), "t1")) \
            if False else asyncio.run(tb.record_actual(DB(), "t1"))
        assert r["actual_tokens"] == e["tokens"] * 2
        assert d.cto_tasks.find_one({"task_id": "t1"})["brief_actual"]["diff_pct"] == 100.0

    def test_record_actual_without_brief_is_noop(self):
        import mongomock

        from services import task_brief as tb
        d = mongomock.MongoClient().db
        d.cto_tasks.insert_one({"task_id": "t2", "tokens_used": 5})
        class A:
            async def find_one(s, *a, **k): return d.cto_tasks.find_one(*a, **k)
            async def update_one(s, *a, **k): return d.cto_tasks.update_one(*a, **k)
        class DB:
            cto_tasks = A()
        assert asyncio.run(tb.record_actual(DB(), "t2")) is None

    def test_worker_regenerate_sites_call_the_guard(self):
        src = (BACKEND / "routers" / "cto_projects" / "worker_api.py").read_text("utf-8")
        assert src.count("task_brief.assert_under_cap") >= 2 or src.count("_cost_guard(") >= 2
        assert "record_actual" in src


# ------------------------------------------------------------ tool select
class TestToolSelect:
    def test_fixture_has_20_cases_with_real_tool_names(self):
        from services import local_tools as lt
        names = {t["name"] for t in lt.TOOL_SPECS}
        assert len(CASES) == 20
        for c in CASES:
            assert c["required"] and set(c["required"]) <= names, c

    @pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
    def test_v2_gives_at_most_7_tools_and_all_required(self, case, monkeypatch):
        from core import tool_select as ts
        got = ts.select_tools(case["prompt"], case["tier"])
        assert 1 <= len(got) <= 7, got
        assert len(set(got)) == len(got)
        miss = set(case["required"]) - set(got)
        assert not miss, f"{case['id']} missing {miss} from {got}"

    def test_every_returned_tool_exists_in_catalog(self):
        from core import tool_select as ts
        from services import local_tools as lt
        names = {t["name"] for t in lt.TOOL_SPECS}
        for c in CASES:
            assert set(ts.select_tools(c["prompt"], c["tier"])) <= names

    def test_query_tier_never_gets_write_tools(self):
        from core import tool_select as ts
        for c in CASES:
            if c["tier"] == "query":
                got = set(ts.select_tools(c["prompt"], "query"))
                assert not got & {"write_repo_file", "patch_repo_file", "execute_bash"} or c["id"] == "T19"

    def test_destructive_vercel_tools_need_explicit_words(self):
        from core import tool_select as ts
        for c in CASES:
            got = set(ts.select_tools(c["prompt"], c["tier"]))
            assert not got & {"vercel_delete_project", "vercel_pause_project"}, c["id"]
        got = set(ts.select_tools("delete my vercel project old-site", "agentic"))
        assert "vercel_delete_project" in got

    def test_casual_gets_nothing(self):
        from core import tool_select as ts
        assert ts.select_tools("hello there", "casual") == []

    @pytest.mark.parametrize("bad", [None, "", "   ", 5, "a" * 100000, "🔥" * 500])
    def test_odd_prompts_never_crash_and_stay_bounded(self, bad):
        from core import tool_select as ts
        got = ts.select_tools(bad, "agentic")
        assert len(got) <= 7

    def test_every_tool_has_a_capability_tag(self):
        from core import tool_select as ts
        from services import local_tools as lt
        for t in lt.TOOL_SPECS:
            assert ts.CAPABILITY_TAGS.get(t["name"]), f"untagged tool {t['name']}"

    def test_lint_fails_for_untagged_tool(self):
        from core import tool_select as ts
        assert ts.lint_tags(["read_repo_file", "brand_new_tool"]) == ["brand_new_tool"]

    def test_router_delegates_when_flag_on_and_keeps_v1_when_off(self, monkeypatch):
        from core import tool_router as tr
        monkeypatch.delenv("TOOL_SELECT_V2", raising=False)
        v1 = tr.get_tools_for_task("fix the bug in a.py", "agentic")
        assert len(v1) > 7
        monkeypatch.setenv("TOOL_SELECT_V2", "1")
        v2 = tr.get_tools_for_task("fix the bug in a.py", "agentic")
        assert 1 <= len(v2) <= 7

    def test_miss_rate_v2_not_worse_than_v1_and_measured(self, monkeypatch):
        from core import tool_router as tr
        from core import tool_select as ts
        monkeypatch.delenv("TOOL_SELECT_V2", raising=False)
        m1 = sum(1 for c in CASES if set(c["required"]) - set(tr.get_tools_for_task(c["prompt"], c["tier"])))
        m2 = sum(1 for c in CASES if set(c["required"]) - set(ts.select_tools(c["prompt"], c["tier"])))
        assert m2 <= m1
        assert m2 == 0


class TestMutationSurvivors:
    """Added after mutation check: these two were not pinned before."""

    def test_cap_never_above_literal_60000_even_for_huge_history(self):
        from services import task_brief as tb
        e = tb.estimate_cost("x", ["a.py"], history_tokens=[10**9] * 6)
        assert e["cap_tokens"] <= 60000
        assert e["tokens"] <= 60000

    def test_guard_called_before_both_extra_llm_calls(self):
        import pathlib
        src = (pathlib.Path(__file__).parent.parent / "routers" / "cto_projects" / "worker_api.py").read_text()
        assert src.count("await _cost_guard(task_id)") == 2
        # each guard call sits right before its retry call
        assert "await _cost_guard(task_id)\n                    fill = await _retry(" in src
        assert "await _cost_guard(task_id)\n                    _vg_reply = await _retry(" in src
