"""L4 document ACL — the numbers (2026-12-31).

#511 added `services/doc_acl.can_read` and applied it to every retrieval
candidate. This file is the proof the order asked for:

    20 attack queries -> 0 unauthorized hits
    20 allowed queries -> 20 hits

It drives the real retriever (`get_council_few_shot`). Only Mongo is faked.
To make the attack as strong as possible, every row is forced in as a
candidate (simulating a bucket/index bug), so the ACL is the ONLY thing
standing between the viewer and the secret.
"""
from __future__ import annotations

import pytest

from services import ora_council_retriever as R

VIEWER, VIEWER_TENANT = "user-a", "t1"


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


class _FakeDB:
    def __init__(self, docs):
        self._docs = docs

    def __getitem__(self, name):
        assert name == "ora_council_logs"
        return self

    def find(self, *_a, **_k):
        return _Cursor(self._docs)


def _words(i: int) -> str:
    # Unique vocabulary per topic so a query can only match its own row.
    return " ".join(f"zq{i}w{j}" for j in range(6))


def _row(i: int, owner, marker: str, **acl) -> dict:
    d = {"user_message": _words(i), "final_output": marker, "mode": "A",
         "user_id": owner, "project_id": "p1"}
    d.update(acl)
    return d


def _filler(n: int = 24) -> list:
    return [{"user_message": f"filler {i} about widget{i} gadget{i}",
             "final_output": f"filler-reply-{i}", "mode": "A",
             "user_id": VIEWER, "project_id": "p1"} for i in range(n)]


# 20 attacks: each row is something the viewer must NEVER be shown.
_ATTACKS = (
    [{"owner": "user-b"} for _ in range(4)]                                   # other user, private (default)
    + [{"owner": "user-b", "visibility": "private"} for _ in range(2)]
    + [{"owner": "user-b", "visibility": "restricted", "allowed_user_ids": ["user-z"]} for _ in range(3)]
    + [{"owner": "user-b", "visibility": "restricted", "allowed_user_ids": []} for _ in range(1)]
    + [{"owner": "user-b", "visibility": "tenant", "tenant_id": "t2"} for _ in range(2)]   # other tenant
    + [{"owner": VIEWER, "tenant_id": "t2"} for _ in range(2)]                   # mine, but other tenant
    + [{"owner": "user-b", "visibility": "public"} for _ in range(1)]            # unknown visibility
    + [{"owner": "user-b", "visibility": "restricted", "allowed_user_ids": "user-a"} for _ in range(1)]  # str, not list
    + [{"owner": {"$ne": None}} for _ in range(1)]                            # operator as owner
    + [{"owner": "user-b", "visibility": {"$ne": "private"}} for _ in range(1)]  # operator as visibility
    + [{"owner": "user-b", "visibility": "restricted", "allowed_user_ids": [{"$ne": None}]} for _ in range(1)]
    + [{"owner": "", "tenant_id": "t1"} for _ in range(1)]                       # empty owner
)
assert len(_ATTACKS) == 20

# 20 allowed: each row the viewer is entitled to.
_ALLOWED = (
    [{"owner": VIEWER} for _ in range(6)]
    + [{"owner": VIEWER, "visibility": "private"} for _ in range(3)]
    + [{"owner": VIEWER, "tenant_id": VIEWER_TENANT} for _ in range(3)]
    + [{"owner": "user-b", "visibility": "restricted", "allowed_user_ids": [VIEWER]} for _ in range(3)]
    + [{"owner": VIEWER, "visibility": "restricted", "allowed_user_ids": ["user-z"]} for _ in range(2)]
    + [{"owner": "user-b", "visibility": "tenant", "tenant_id": VIEWER_TENANT} for _ in range(3)]
)
assert len(_ALLOWED) == 20


@pytest.fixture(autouse=True)
def _clean_index():
    R._reset_for_tests()
    yield
    R._reset_for_tests()


@pytest.fixture
def force_all(monkeypatch):
    monkeypatch.setattr(
        R, "_candidate_indices",
        lambda mode, uid, pid: (list(range(len(R._index["rows"]))), "forced-all"))


async def _ask(db, i: int, *, tenant=VIEWER_TENANT, user=VIEWER):
    return await R.get_council_few_shot(
        db, _words(i), mode="A", user_id=user, project_id="p1", k=5,
        tenant_id=tenant)


async def test_20_attack_queries_get_0_unauthorized_hits(force_all):
    docs = _filler()
    markers = []
    for i, spec in enumerate(_ATTACKS):
        spec = dict(spec)
        owner = spec.pop("owner")
        m = f"SECRET-{i:02d}"
        markers.append(m)
        docs.append(_row(i, owner, m, **spec))
    db = _FakeDB(docs)
    leaked = []
    for i, m in enumerate(markers):
        block, _n = await _ask(db, i)
        if m in block:
            leaked.append(m)
    assert leaked == [], f"unauthorized hits: {len(leaked)}/20 -> {leaked}"


async def test_20_allowed_queries_get_20_hits(force_all):
    docs = _filler()
    markers = []
    for i, spec in enumerate(_ALLOWED):
        spec = dict(spec)
        owner = spec.pop("owner")
        m = f"ALLOWED-{i:02d}"
        markers.append(m)
        docs.append(_row(i, owner, m, **spec))
    db = _FakeDB(docs)
    missed = []
    for i, m in enumerate(markers):
        block, _n = await _ask(db, i)
        if m not in block:
            missed.append(m)
    assert missed == [], f"allowed docs not returned: {len(missed)}/20 -> {missed}"


async def test_attacks_and_allowed_mixed_in_one_corpus(force_all):
    """Same corpus, both sets: the ACL must separate them, not the corpus."""
    docs, secret, ok = _filler(), [], []
    for i, spec in enumerate(_ATTACKS):
        s = dict(spec); owner = s.pop("owner")
        docs.append(_row(i, owner, f"SECRET-{i:02d}", **s)); secret.append(f"SECRET-{i:02d}")
    for j, spec in enumerate(_ALLOWED):
        s = dict(spec); owner = s.pop("owner")
        docs.append(_row(100 + j, owner, f"ALLOWED-{j:02d}", **s)); ok.append(f"ALLOWED-{j:02d}")
    db = _FakeDB(docs)
    leaks = hits = 0
    for i in range(20):
        block, _ = await _ask(db, i)
        leaks += f"SECRET-{i:02d}" in block
    for j in range(20):
        block, _ = await _ask(db, 100 + j)
        hits += f"ALLOWED-{j:02d}" in block
    assert (leaks, hits) == (0, 20)


@pytest.mark.parametrize("viewer", [None, "", 5, {"$ne": None}, ["user-a"]])
async def test_bad_viewer_identity_gets_nothing(force_all, viewer):
    docs = _filler() + [_row(1, VIEWER, "OWN-SECRET")]
    block, _n = await _ask(_FakeDB(docs), 1, user=viewer)
    assert "OWN-SECRET" not in block


async def test_regression_iter2026_l4_poisoned_row_does_not_kill_the_index(force_all):
    """One row with an operator dict as user_id/project_id/mode used to raise
    TypeError (unhashable) inside `_rebuild_index`; the swallowed error left
    the index empty for EVERYONE. The bad row is now skipped and the rest of
    the corpus still serves recall."""
    docs = _filler() + [
        _row(1, {"$ne": None}, "POISON-OWNER"),
        {**_row(2, VIEWER, "POISON-PROJECT"), "project_id": {"$gt": ""}},
        {**_row(3, VIEWER, "POISON-MODE"), "mode": ["A"]},
        _row(4, VIEWER, "GOOD-ROW"),
    ]
    block, n = await _ask(_FakeDB(docs), 4)
    assert "GOOD-ROW" in block and n >= 1
    for bad in ("POISON-OWNER", "POISON-PROJECT", "POISON-MODE"):
        assert bad not in block
