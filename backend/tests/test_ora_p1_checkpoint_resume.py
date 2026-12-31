"""ORA speed plan, Phase 1: checkpoint resume for the EXECUTE phase.

Behavioural tests over an in-memory fake Mongo. The flag defaults OFF;
when ON, a file generated before a timeout/restart is not generated again,
and checkpoints never cross users, loops or plans."""
from __future__ import annotations

import asyncio

import pytest

from services import loop_checkpoint as cp


def _match(doc, query):
    return all(doc.get(k) == v for k, v in query.items())


class _Cursor:
    def __init__(self, docs):
        self._docs = docs

    def __aiter__(self):
        async def gen():
            for d in self._docs:
                yield dict(d)
        return gen()


class _Coll:
    def __init__(self):
        self.docs: list[dict] = []
        self.fail = False

    async def update_one(self, flt, upd, upsert=False):
        if self.fail:
            raise RuntimeError("mongo down")
        for d in self.docs:
            if _match(d, flt):
                d.update(upd["$set"])
                return
        if upsert:
            self.docs.append({**flt, **upd["$set"]})

    def find(self, query, projection=None):
        if self.fail:
            raise RuntimeError("mongo down")
        q = {k: v for k, v in query.items() if not isinstance(v, dict)}
        paths = (query.get("path") or {}).get("$in")
        return _Cursor([d for d in self.docs if _match(d, q)
                        and (paths is None or d["path"] in paths)])

    async def delete_many(self, flt):
        self.docs = [d for d in self.docs if not _match(d, flt)]


class _Db:
    def __init__(self):
        self.loop_checkpoints = _Coll()


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("LOOP_CHECKPOINT_RESUME", "1")


def run(c):
    return asyncio.run(c)


# ── flag ────────────────────────────────────────────────────────────
def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("LOOP_CHECKPOINT_RESUME", raising=False)
    assert cp.is_enabled() is False


@pytest.mark.parametrize("v,exp", [("1", True), ("true", True), ("TRUE", True),
                                   ("0", False), ("", False), ("yes please", False)])
def test_flag_parsing(monkeypatch, v, exp):
    monkeypatch.setenv("LOOP_CHECKPOINT_RESUME", v)
    assert cp.is_enabled() is exp


# ── fingerprint ─────────────────────────────────────────────────────
def test_fingerprint_is_stable_and_plan_sensitive():
    a = cp.fingerprint({"files_to_change": ["a.py", "b.py"]}, "fix x")
    assert a == cp.fingerprint({"files_to_change": ["a.py", "b.py"]}, "fix x")
    assert a != cp.fingerprint({"files_to_change": ["a.py"]}, "fix x")
    assert a != cp.fingerprint({"files_to_change": ["a.py", "b.py"]}, "fix y")
    assert len(a) == 32


def test_fingerprint_handles_none_and_unicode():
    assert cp.fingerprint(None, None)
    assert cp.fingerprint({"k": "नमस्ते"}, "टास्क")


# ── save / load ─────────────────────────────────────────────────────
def test_save_then_load_roundtrip(on):
    db = _Db()
    run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": "x=1"}))
    got = run(cp.load_files(db, "L1", "u1", "fp", ["a.py", "b.py"]))
    assert got == {"a.py": {"path": "a.py", "content": "x=1"}}


def test_save_is_idempotent_upsert(on):
    db = _Db()
    for body in ("v1", "v2"):
        run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": body}))
    assert len(db.loop_checkpoints.docs) == 1
    assert run(cp.load_files(db, "L1", "u1", "fp", ["a.py"]))["a.py"]["content"] == "v2"


def test_flag_off_neither_saves_nor_loads(monkeypatch):
    monkeypatch.delenv("LOOP_CHECKPOINT_RESUME", raising=False)
    db = _Db()
    run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": "x"}))
    assert db.loop_checkpoints.docs == []
    db.loop_checkpoints.docs.append({"loop_id": "L1", "user_id": "u1",
                                     "fp": "fp", "path": "a.py", "content": "x"})
    assert run(cp.load_files(db, "L1", "u1", "fp", ["a.py"])) == {}


def test_oversize_content_is_not_checkpointed(on):
    db = _Db()
    big = "x" * (cp.MAX_CHECKPOINT_BYTES + 1)
    run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": big}))
    assert db.loop_checkpoints.docs == []


@pytest.mark.parametrize("bad", [None, {}, {"path": "a.py"}, {"content": "x"},
                                 {"path": 5, "content": "x"},
                                 {"path": "a.py", "content": 7}])
def test_malformed_results_are_ignored(on, bad):
    db = _Db()
    run(cp.save_file(db, "L1", "u1", "fp", bad))
    assert db.loop_checkpoints.docs == []


def test_mongo_failure_never_raises_and_loads_empty(on):
    db = _Db()
    db.loop_checkpoints.fail = True
    run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": "x"}))
    assert run(cp.load_files(db, "L1", "u1", "fp", ["a.py"])) == {}
    assert run(cp.clear(db, "L1", "u1")) is None


def test_none_db_is_safe(on):
    run(cp.save_file(None, "L1", "u1", "fp", {"path": "a.py", "content": "x"}))
    assert run(cp.load_files(None, "L1", "u1", "fp", ["a.py"])) == {}


# ── isolation (security) ────────────────────────────────────────────
def test_other_user_cannot_read_a_checkpoint(on):
    db = _Db()
    run(cp.save_file(db, "L1", "alice", "fp", {"path": "a.py", "content": "secret"}))
    assert run(cp.load_files(db, "L1", "mallory", "fp", ["a.py"])) == {}


def test_other_loop_cannot_read_a_checkpoint(on):
    db = _Db()
    run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": "x"}))
    assert run(cp.load_files(db, "L2", "u1", "fp", ["a.py"])) == {}


def test_changed_plan_invalidates_checkpoint(on):
    db = _Db()
    run(cp.save_file(db, "L1", "u1", "fp-old", {"path": "a.py", "content": "x"}))
    assert run(cp.load_files(db, "L1", "u1", "fp-new", ["a.py"])) == {}


def test_operator_injection_in_ids_is_inert(on):
    db = _Db()
    run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": "x"}))
    for evil in ({"$ne": "x"}, {"$gt": ""}):
        assert run(cp.load_files(db, evil, "u1", "fp", ["a.py"])) == {}
        assert run(cp.load_files(db, "L1", evil, "fp", ["a.py"])) == {}
        assert run(cp.load_files(db, "L1", "u1", evil, ["a.py"])) == {}


def test_clear_only_removes_own_loop(on):
    db = _Db()
    run(cp.save_file(db, "L1", "u1", "fp", {"path": "a.py", "content": "x"}))
    run(cp.save_file(db, "L2", "u1", "fp", {"path": "a.py", "content": "y"}))
    run(cp.clear(db, "L1", "u1"))
    assert [d["loop_id"] for d in db.loop_checkpoints.docs] == ["L2"]


# ── the point of the phase: resume after a mid-execute timeout ──────
def test_resume_regenerates_only_missing_files(on):
    db = _Db()
    paths = ["a.py", "b.py", "c.py"]
    calls: list[str] = []

    async def gen_ok(p):
        calls.append(p)
        return {"path": p, "content": f"new {p}"}

    async def gen_slow(p):
        calls.append(p)
        await asyncio.sleep(10)
        return {"path": p, "content": "never"}

    async def first_attempt():
        pre = await cp.load_files(db, "L1", "u1", "fp", paths)
        tasks = [cp.generate_with_checkpoint(db, "L1", "u1", "fp", p,
                                             gen_slow if p == "c.py" else gen_ok, pre)
                 for p in paths]
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=0.2)

    with pytest.raises(asyncio.TimeoutError):
        run(first_attempt())
    assert sorted(calls) == ["a.py", "b.py", "c.py"]

    calls.clear()

    async def second_attempt():
        pre = await cp.load_files(db, "L1", "u1", "fp", paths)
        return await asyncio.gather(*[
            cp.generate_with_checkpoint(db, "L1", "u1", "fp", p, gen_ok, pre)
            for p in paths])

    out = run(second_attempt())
    assert calls == ["c.py"]                      # only the missing one
    assert [o["path"] for o in out] == paths
    assert out[0]["content"] == "new a.py"        # reused, not regenerated


def test_flag_off_regenerates_everything(monkeypatch):
    monkeypatch.delenv("LOOP_CHECKPOINT_RESUME", raising=False)
    db = _Db()
    calls = []

    async def gen(p):
        calls.append(p)
        return {"path": p, "content": "x"}

    async def twice():
        for _ in range(2):
            pre = await cp.load_files(db, "L1", "u1", "fp", ["a.py"])
            await cp.generate_with_checkpoint(db, "L1", "u1", "fp", "a.py", gen, pre)

    run(twice())
    assert calls == ["a.py", "a.py"]


def test_failed_generation_is_not_checkpointed(on):
    db = _Db()

    async def gen_none(p):
        return None

    assert run(cp.generate_with_checkpoint(db, "L1", "u1", "fp", "a.py", gen_none, {})) is None
    assert db.loop_checkpoints.docs == []


def test_generator_exception_propagates_and_saves_nothing(on):
    db = _Db()

    async def gen_boom(p):
        raise ValueError("llm blew up")

    with pytest.raises(ValueError):
        run(cp.generate_with_checkpoint(db, "L1", "u1", "fp", "a.py", gen_boom, {}))
    assert db.loop_checkpoints.docs == []


def test_bootstrap_spec_has_ttl_and_unique_key():
    from scripts.init_prod_collections import _BOOTSTRAP_SPEC
    spec = dict(_BOOTSTRAP_SPEC)["loop_checkpoints"]
    assert any(o.get("unique") for _, o in spec)
    assert any("expireAfterSeconds" in o for _, o in spec)
