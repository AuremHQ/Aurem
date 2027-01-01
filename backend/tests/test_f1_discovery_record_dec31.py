"""F1 — "teen log" discovery record (2026-12-31).

Three roles (payer = paisa wala, doer = kaam wala, data_owner = data wala),
the pain, and the data access, auto-filled from what ORA already knows
(account, project, task text, files). The user is asked ONLY when there is a
real blocker. Deterministic, no LLM. Flag DISCOVERY_RECORD_ENABLED, default OFF.

Real module, Mongo edge faked with an in-memory collection that honours
upsert / $setOnInsert / equality filters.
"""
from __future__ import annotations

import asyncio
import importlib
import logging

import pytest


def _m():
    return importlib.import_module("services.discovery_record")


USER = {"user_id": "u-1", "email": "dev@example.com", "tier": "free"}
PROJECT = {"project_id": "p-1", "user_id": "u-1", "github_owner": "acme-dev",
           "repo_name": "shop"}
TASK = "fix the signup form validation in Signup.jsx"


class _Coll:
    def __init__(self):
        self.docs: list[dict] = []
        self.queries: list[dict] = []
        self.fail = False

    async def update_one(self, flt, upd, upsert=False):
        if self.fail:
            raise RuntimeError("mongo down")
        self.queries.append(flt)
        for d in self.docs:
            if all(d.get(k) == v for k, v in flt.items()):
                return
        if upsert:
            self.docs.append({**flt, **upd.get("$setOnInsert", {})})

    async def find_one(self, flt, proj=None):
        self.queries.append(flt)
        for d in self.docs:
            if all(d.get(k) == v for k, v in flt.items()):
                return {k: v for k, v in d.items() if k != "_id"}
        return None


class _DB:
    def __init__(self):
        self.discovery_records = _Coll()


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("DISCOVERY_RECORD_ENABLED", "1")


# ─────────────────────────────── unit: build ──────────────────────────────
class TestBuild:
    def test_normal_task_fills_all_three_roles_and_asks_nothing(self):
        r = _m().build(TASK, USER, PROJECT)
        assert r["roles"]["payer"]["who"] == "dev@example.com"
        assert r["roles"]["doer"]["who"] == "dev@example.com"
        assert r["roles"]["data_owner"]["who"] == "acme-dev"
        assert r["questions"] == []

    def test_roles_fall_back_to_user_id_when_no_email(self):
        r = _m().build(TASK, {"user_id": "u-9"}, PROJECT)
        assert r["roles"]["payer"]["who"] == "u-9"

    def test_missing_user_id_raises(self):
        with pytest.raises(ValueError):
            _m().build(TASK, {"email": "x@y.z"}, PROJECT)

    @pytest.mark.parametrize("text,kind", [
        ("fix the crash in checkout.py", "bug"),
        ("add a dark mode toggle", "feature"),
        ("patch the XSS vulnerability in comments", "security"),
        ("the dashboard is slow, speed it up", "performance"),
        ("make the button blue on the landing page", "ui"),
        ("rename things", "other"),
    ])
    def test_pain_kind_from_task_text(self, text, kind):
        assert _m().build(text, USER, PROJECT)["pain"]["kind"] == kind

    def test_pain_text_is_first_sentence_capped(self):
        r = _m().build("Fix login. Then also do a lot of other things.", USER, PROJECT)
        assert r["pain"]["text"] == "Fix login."
        r = _m().build("x" * 10_000, USER, PROJECT)
        assert len(r["pain"]["text"]) <= 200

    @pytest.mark.parametrize("bad", ["", None, 0, [], {"$ne": None}])
    def test_empty_or_non_string_task_does_not_crash(self, bad):
        r = _m().build(bad, USER, PROJECT)
        assert r["pain"] == {"text": "", "kind": "other", "source": "task_text"}

    def test_unicode_task(self):
        r = _m().build("ਸਾਈਨਅਪ ਫਾਰਮ ਠੀਕ ਕਰੋ — fix the form", USER, PROJECT)
        assert r["pain"]["kind"] == "bug"

    def test_pain_text_never_stores_a_secret(self):
        tok = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
        r = _m().build(f"fix login using token {tok} please", USER, PROJECT)
        assert tok not in repr(r)

    @pytest.mark.parametrize("text", [
        "explain how the login works", "review this PR", "audit the repo",
        "why is checkout slow"])
    def test_read_only_verbs_mean_read_mode(self, text):
        assert _m().build(text, USER, PROJECT)["data_access"]["mode"] == "read"

    def test_default_mode_is_write(self):
        assert _m().build(TASK, USER, PROJECT)["data_access"]["mode"] == "write"

    @pytest.mark.parametrize("text,sens", [
        ("rotate the stripe key in billing", "payments"),
        ("change the password reset flow", "auth"),
        ("write a migration for the users table", "db"),
        ("update the README typo", "none"),
    ])
    def test_sensitivity_from_text(self, text, sens):
        assert _m().build(text, USER, PROJECT)["data_access"]["sensitivity"] == sens

    def test_sensitivity_from_files_list(self):
        r = _m().build("tidy this", USER, PROJECT, files=["backend/.env"])
        assert r["data_access"]["sensitivity"] == "secrets"
        r = _m().build("tidy this", USER, PROJECT,
                       files=["backend/routers/payments.py"])
        assert r["data_access"]["sensitivity"] == "payments"

    def test_secrets_plus_write_is_a_blocker_question(self):
        r = _m().build("update the .env values", USER, PROJECT)
        assert [q["id"] for q in r["questions"]] == ["secrets_write"]

    def test_secrets_but_read_only_is_not_a_blocker(self):
        r = _m().build("explain what is in .env", USER, PROJECT)
        assert r["questions"] == []

    def test_unknown_data_owner_on_write_is_a_blocker(self):
        r = _m().build(TASK, USER, {"project_id": "p-1"})
        assert [q["id"] for q in r["questions"]] == ["owner_unknown"]
        assert r["roles"]["data_owner"]["source"] == "unknown"

    def test_unknown_data_owner_on_read_is_not_a_blocker(self):
        r = _m().build("explain the login", USER, {"project_id": "p-1"})
        assert r["questions"] == []

    def test_no_project_is_unknown_owner(self):
        assert _m().build(TASK, USER, None)["roles"]["data_owner"]["who"] is None

    def test_two_blockers_are_both_listed_once_each(self):
        r = _m().build("update the .env values", USER, None)
        assert sorted(q["id"] for q in r["questions"]) == [
            "owner_unknown", "secrets_write"]

    def test_record_keeps_only_whitelisted_user_fields(self):
        u = {**USER, "pat": "ghp_SECRETPAT", "password_hash": "abc",
             "api_key": "sk-1"}
        assert "SECRETPAT" not in repr(_m().build(TASK, u, PROJECT))
        assert "password_hash" not in repr(_m().build(TASK, u, PROJECT))

    @pytest.mark.parametrize("email", [{"$ne": None}, ["a"], 5, ""])
    def test_non_string_email_falls_back_to_user_id(self, email):
        r = _m().build(TASK, {"user_id": "u-1", "email": email}, PROJECT)
        assert r["roles"]["payer"]["who"] == "u-1"

    def test_is_pure_and_deterministic(self):
        a = _m().build(TASK, USER, PROJECT)
        b = _m().build(TASK, USER, PROJECT)
        a.pop("created_at", None), b.pop("created_at", None)
        assert a == b


# ─────────────── integration: flag, persistence, IDOR, races ──────────────
class TestPersistence:
    async def test_flag_off_by_default_writes_nothing(self, monkeypatch):
        monkeypatch.delenv("DISCOVERY_RECORD_ENABLED", raising=False)
        db = _DB()
        out = await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
        assert out is None and db.discovery_records.docs == []

    async def test_one_task_one_record_zero_questions(self, on):
        db = _DB()
        out = await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
        assert len(db.discovery_records.docs) == 1
        doc = db.discovery_records.docs[0]
        assert doc["task_id"] == "t1" and doc["user_id"] == "u-1"
        assert out["questions"] == [] and out["asked"] == 0

    async def test_resubmit_same_task_id_is_idempotent(self, on):
        db = _DB()
        a = await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
        b = await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text="changed")
        assert len(db.discovery_records.docs) == 1
        assert db.discovery_records.docs[0]["pain"]["text"] == TASK
        assert a["task_id"] == b["task_id"]

    async def test_concurrent_submits_leave_one_record(self, on):
        db = _DB()
        await asyncio.gather(*[
            _m().record_for_task_safe(
                db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
            for _ in range(20)])
        assert len(db.discovery_records.docs) == 1

    async def test_db_failure_never_raises_into_submit(self, on, caplog):
        db = _DB()
        db.discovery_records.fail = True
        caplog.set_level(logging.WARNING)
        out = await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
        assert out is None
        assert "discovery_record: skipped" in caplog.text
        assert "mongo down" not in caplog.text

    async def test_bad_user_never_raises_into_submit(self, on):
        db = _DB()
        out = await _m().record_for_task_safe(
            db, task_id="t1", user={}, project=PROJECT, task_text=TASK)
        assert out is None and db.discovery_records.docs == []

    @pytest.mark.parametrize("tid", ["", None, {"$ne": None}, 5])
    async def test_bad_task_id_is_refused(self, on, tid):
        db = _DB()
        out = await _m().record_for_task_safe(
            db, task_id=tid, user=USER, project=PROJECT, task_text=TASK)
        assert out is None and db.discovery_records.docs == []

    async def test_owner_can_read_own_record(self, on):
        db = _DB()
        await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
        got = await _m().get_for_task(db, "t1", "u-1")
        assert got and got["task_id"] == "t1"
        assert "_id" not in got

    async def test_other_user_cannot_read_record_idor(self, on):
        db = _DB()
        await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
        assert await _m().get_for_task(db, "t1", "u-2") is None

    @pytest.mark.parametrize("bad", [{"$ne": None}, {"$gt": ""}, None, "", 5])
    async def test_operator_injection_in_ids_never_reaches_mongo(self, on, bad):
        db = _DB()
        await _m().record_for_task_safe(
            db, task_id="t1", user=USER, project=PROJECT, task_text=TASK)
        before = len(db.discovery_records.queries)
        assert await _m().get_for_task(db, bad, "u-1") is None
        assert await _m().get_for_task(db, "t1", bad) is None
        assert len(db.discovery_records.queries) == before

    async def test_stored_record_has_no_secret_from_task_text(self, on):
        db = _DB()
        tok = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
        await _m().record_for_task_safe(
            db, task_id="t2", user=USER, project=PROJECT,
            task_text=f"fix auth, token {tok}")
        assert tok not in repr(db.discovery_records.docs)


def test_flag_parsing(monkeypatch):
    m = _m()
    for v, want in (("1", True), ("true", True), ("ON", True), ("yes", True),
                    ("0", False), ("", False), ("off", False), ("maybe", False)):
        monkeypatch.setenv("DISCOVERY_RECORD_ENABLED", v)
        assert m.enabled() is want, v
    monkeypatch.delenv("DISCOVERY_RECORD_ENABLED", raising=False)
    assert m.enabled() is False


async def test_unique_task_index_is_registered():
    from unittest.mock import AsyncMock, MagicMock

    from tests.test_2026_11_11_cto_open_findings_dedup_migration_gate import (
        _make_fake_db,
    )
    db = _make_fake_db([], migration_doc={"ran_at": 0.0})
    created = {}

    def _coll(name):
        col = MagicMock()

        async def _ci(keys, **kw):
            created.setdefault(name, []).append((keys, kw))
            return kw.get("name")
        col.create_index = AsyncMock(side_effect=_ci)
        return col

    cols = {}
    db.__getitem__ = MagicMock(
        side_effect=lambda n: cols.setdefault(n, _coll(n)))
    from services.db_indexes import ensure_dedup_indexes
    await ensure_dedup_indexes(db)
    keys, kw = created["discovery_records"][0]
    assert keys == [("task_id", 1)]
    assert kw["name"] == "uniq_discovery_task" and kw["unique"] is True
