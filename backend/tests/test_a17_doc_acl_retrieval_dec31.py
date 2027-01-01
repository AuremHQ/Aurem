"""A17 — document-level permission (ACL) on retrieval, 2026-12-31.

Gap: ``ora_council_retriever`` scoped recall only by ``user_id`` bucket.
There was no document-level permission and no tenant check, so the ONLY
thing between user A and user B's past answer was the bucket lookup. One
index bug (or one future "shared" tier) and a restricted doc leaks.

Fix under test: ``services/doc_acl.py::can_read`` is a fail-closed
per-document gate, applied to every candidate row in
``get_council_few_shot`` AFTER the bucket lookup (defence in depth).

These tests drive the REAL retriever (``_rebuild_index`` ->
``_candidate_indices`` -> ``get_council_few_shot``). Only the Mongo edge
is faked, with a minimal cursor that honours find/sort/limit and async
iteration.
"""
from __future__ import annotations

import importlib

import pytest

from services import ora_council_retriever as R

QUERY = "kubernetes ingress tls certificate rotation schedule"
TARGET_MSG = "kubernetes ingress tls certificate rotation schedule for staging"
VIEWER = "user-a"
OTHER = "user-b"


def _acl():
    return importlib.import_module("services.doc_acl")


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, *_a, **_k):
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __aiter__(self):
        async def _gen():
            for d in self._docs:
                yield d
        return _gen()


class _Coll:
    def __init__(self, docs):
        self._docs = docs

    def find(self, *_a, **_k):
        return _Cursor(self._docs)


class _FakeDB:
    def __init__(self, docs):
        self._c = _Coll(docs)

    def __getitem__(self, name):
        assert name == "ora_council_logs"
        return self._c


def _filler(owner: str, n: int = 24):
    return [
        {
            "user_message": f"filler topic number {i} about widget{i} gadget{i}",
            "final_output": f"filler reply {i}",
            "mode": "A",
            "user_id": owner,
            "project_id": "p1",
        }
        for i in range(n)
    ]


def _doc(owner: str, reply: str, **acl):
    d = {
        "user_message": TARGET_MSG,
        "final_output": reply,
        "mode": "A",
        "user_id": owner,
        "project_id": "p1",
    }
    d.update(acl)
    return d


@pytest.fixture(autouse=True)
def _clean_index():
    R._reset_for_tests()
    yield
    R._reset_for_tests()


async def _recall(docs, *, user_id=VIEWER, tenant_id=None, force_all=False,
                  monkeypatch=None):
    if force_all:
        # Simulate a bucket/index bug: every row becomes a candidate.
        monkeypatch.setattr(
            R, "_candidate_indices",
            lambda mode, uid, pid: (list(range(len(R._index["rows"]))), "forced-all"),
        )
    kwargs = {"user_id": user_id, "project_id": "p1", "k": 5}
    if tenant_id is not None:
        kwargs["tenant_id"] = tenant_id
    return await R.get_council_few_shot(_FakeDB(docs), QUERY, mode="A", **kwargs)


# ─────────────────────────── unit: can_read ────────────────────────────
class TestCanReadUnit:
    def test_owner_reads_legacy_doc_without_acl_fields(self):
        m = _acl()
        assert m.can_read(VIEWER, None, {"owner_id": VIEWER}) is True

    def test_other_user_denied_private_default(self):
        m = _acl()
        assert m.can_read(OTHER, None, {"owner_id": VIEWER}) is False

    def test_restricted_allows_listed_user_only(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "visibility": "restricted",
               "allowed_user_ids": [OTHER]}
        assert m.can_read(OTHER, None, acl) is True
        assert m.can_read("user-c", None, acl) is False

    def test_restricted_empty_allow_list_is_owner_only(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "visibility": "restricted",
               "allowed_user_ids": []}
        assert m.can_read(OTHER, None, acl) is False
        assert m.can_read(VIEWER, None, acl) is True

    def test_tenant_visibility_same_tenant_only(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "visibility": "tenant", "tenant_id": "t1"}
        assert m.can_read(OTHER, "t1", acl) is True
        assert m.can_read(OTHER, "t2", acl) is False
        assert m.can_read(OTHER, None, acl) is False

    def test_tenant_visibility_without_doc_tenant_is_denied(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "visibility": "tenant"}
        assert m.can_read(OTHER, "t1", acl) is False

    def test_tenant_boundary_beats_owner(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "tenant_id": "t2"}
        assert m.can_read(VIEWER, "t1", acl) is False
        assert m.can_read(VIEWER, None, acl) is False
        assert m.can_read(VIEWER, "t2", acl) is True

    @pytest.mark.parametrize("viewer", [None, "", 0, [], {}, {"$ne": None}])
    def test_bad_viewer_denied(self, viewer):
        m = _acl()
        assert m.can_read(viewer, None, {"owner_id": VIEWER}) is False

    @pytest.mark.parametrize("acl", [None, {}, [], "x", 0, {"owner_id": None},
                                     {"owner_id": ""}, {"owner_id": {"$ne": 1}}])
    def test_bad_acl_denied(self, acl):
        m = _acl()
        assert m.can_read(VIEWER, None, acl) is False

    def test_unknown_visibility_denied(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "visibility": "public"}
        assert m.can_read(OTHER, None, acl) is False

    def test_non_list_allow_list_denied(self):
        m = _acl()
        for bad in ("user-b", {"$ne": None}, {OTHER: True}, 5):
            acl = {"owner_id": VIEWER, "visibility": "restricted",
                   "allowed_user_ids": bad}
            assert m.can_read(OTHER, None, acl) is False

    def test_operator_dict_tenant_denied(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "tenant_id": "t1"}
        assert m.can_read(VIEWER, {"$ne": None}, acl) is False
        acl2 = {"owner_id": VIEWER, "tenant_id": {"$ne": None}}
        assert m.can_read(VIEWER, "t1", acl2) is False

    def test_unicode_and_case_are_exact(self):
        m = _acl()
        assert m.can_read("ਤੇਜਿੰਦਰ", None, {"owner_id": "ਤੇਜਿੰਦਰ"}) is True
        assert m.can_read("User-A", None, {"owner_id": "user-a"}) is False

    def test_duplicates_and_huge_allow_list(self):
        m = _acl()
        big = [f"u{i}" for i in range(20000)] + [OTHER, OTHER]
        acl = {"owner_id": VIEWER, "visibility": "restricted",
               "allowed_user_ids": big}
        assert m.can_read(OTHER, None, acl) is True
        assert m.can_read("u-nope", None, acl) is False

    def test_is_idempotent(self):
        m = _acl()
        acl = {"owner_id": VIEWER, "visibility": "restricted",
               "allowed_user_ids": [OTHER]}
        assert [m.can_read(OTHER, None, acl) for _ in range(3)] == [True] * 3
        assert acl == {"owner_id": VIEWER, "visibility": "restricted",
                       "allowed_user_ids": [OTHER]}


# ───────────── integration: real retriever, Mongo edge faked ─────────────
class TestRetrievalAcl:
    async def test_allowed_own_doc_hits(self):
        docs = _filler(VIEWER) + [_doc(VIEWER, "OWN-ANSWER-ALPHA")]
        block, n = await _recall(docs)
        assert n >= 1
        assert "OWN-ANSWER-ALPHA" in block

    async def test_restricted_doc_of_other_user_zero_hit(self):
        docs = _filler(VIEWER) + [
            _doc(OTHER, "SECRET-RESTRICTED-BETA", visibility="restricted",
                 allowed_user_ids=["user-z"]),
        ]
        block, _n = await _recall(docs)
        assert "SECRET-RESTRICTED-BETA" not in block

    async def test_other_tenant_doc_of_viewer_zero_hit(self):
        docs = _filler(VIEWER) + [
            _doc(VIEWER, "OTHER-TENANT-GAMMA", tenant_id="t2"),
        ]
        block, _n = await _recall(docs, tenant_id="t1")
        assert "OTHER-TENANT-GAMMA" not in block

    async def test_same_tenant_doc_of_viewer_hits(self):
        docs = _filler(VIEWER) + [
            _doc(VIEWER, "SAME-TENANT-DELTA", tenant_id="t1"),
        ]
        block, n = await _recall(docs, tenant_id="t1")
        assert n >= 1 and "SAME-TENANT-DELTA" in block

    async def test_tenant_doc_but_viewer_has_no_tenant_zero_hit(self):
        docs = _filler(VIEWER) + [
            _doc(VIEWER, "NEEDS-TENANT-EPS", tenant_id="t1"),
        ]
        block, _n = await _recall(docs)
        assert "NEEDS-TENANT-EPS" not in block

    async def test_defence_in_depth_bucket_bug_cannot_leak_private(
        self, monkeypatch
    ):
        docs = _filler(VIEWER) + [
            _doc(OTHER, "B-PRIVATE-ZETA"),
            _doc(OTHER, "B-RESTRICTED-ETA", visibility="restricted",
                 allowed_user_ids=["user-z"]),
            _doc(OTHER, "B-TENANT-OTHER-THETA", visibility="tenant",
                 tenant_id="t9"),
        ]
        block, _n = await _recall(docs, tenant_id="t1", force_all=True,
                                  monkeypatch=monkeypatch)
        for leaked in ("B-PRIVATE-ZETA", "B-RESTRICTED-ETA",
                       "B-TENANT-OTHER-THETA"):
            assert leaked not in block

    async def test_defence_in_depth_still_returns_explicitly_shared(
        self, monkeypatch
    ):
        docs = _filler(VIEWER) + [
            _doc(OTHER, "B-SHARED-WITH-A-IOTA", visibility="restricted",
                 allowed_user_ids=[VIEWER]),
            _doc(OTHER, "B-TENANT-SAME-KAPPA", visibility="tenant",
                 tenant_id="t1"),
        ]
        block, n = await _recall(docs, tenant_id="t1", force_all=True,
                                 monkeypatch=monkeypatch)
        assert n >= 1
        assert "B-SHARED-WITH-A-IOTA" in block
        assert "B-TENANT-SAME-KAPPA" in block

    async def test_denied_text_never_reaches_log_or_block(
        self, monkeypatch, caplog
    ):
        caplog.set_level("DEBUG")
        docs = _filler(VIEWER) + [_doc(OTHER, "LOG-LEAK-LAMBDA")]
        block, _n = await _recall(docs, force_all=True, monkeypatch=monkeypatch)
        assert "LOG-LEAK-LAMBDA" not in block
        assert "LOG-LEAK-LAMBDA" not in caplog.text

    async def test_operator_injection_in_tenant_id_is_zero_hit_no_raise(self):
        docs = _filler(VIEWER) + [_doc(VIEWER, "INJECT-MU", tenant_id="t1")]
        block, _n = await _recall(docs, tenant_id={"$ne": None})
        assert "INJECT-MU" not in block

    async def test_operator_injection_in_user_id_returns_empty_no_raise(self):
        docs = _filler(VIEWER) + [_doc(VIEWER, "INJECT-NU")]
        block, n = await _recall(docs, user_id={"$ne": None})
        assert (block, n) == ("", 0) or "INJECT-NU" not in block

    async def test_mass_assignment_acl_fields_on_log_cannot_widen(
        self, monkeypatch
    ):
        # A log row claiming visibility=public / allowed_user_ids=["*"]
        # is not a valid grant.
        docs = _filler(VIEWER) + [
            _doc(OTHER, "WIDEN-XI", visibility="public",
                 allowed_user_ids=["*"]),
        ]
        block, _n = await _recall(docs, force_all=True, monkeypatch=monkeypatch)
        assert "WIDEN-XI" not in block
