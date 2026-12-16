"""iter446 — the hourly Stripe reconcile did one Mongo find_one per PaymentIntent
and per Subscription (up to 1000 round trips). It now reads the local rows with
one `$in` query per 100 ids. Findings must be identical to the per-row version."""
import sys
import types

import pytest

from services import payment_reconciliation as pr


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Coll:
    def __init__(self, rows, key):
        self.rows, self.key = rows, key
        self.find_one_calls = 0
        self.find_calls = 0

    async def find_one(self, q, proj=None):
        self.find_one_calls += 1
        return next((r for r in self.rows if r.get(self.key) == q.get(self.key)), None)

    def find(self, q, proj=None):
        self.find_calls += 1
        cond = q.get(self.key)
        if isinstance(cond, dict) and "$in" in cond:
            ids = set(cond["$in"])
            out = [r for r in self.rows if r.get(self.key) in ids]
        else:
            out = []
        return _Cursor(out)


class _Cursor:
    def __init__(self, rows):
        self.rows = list(rows)

    def __aiter__(self):
        self._it = iter(self.rows)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class _Log:
    async def insert_one(self, *_a, **_k):
        return None

    async def find_one(self, *_a, **_k):
        return None


class _DB:
    def __init__(self, payments, subs):
        self.payments = _Coll(payments, "stripe_id")
        self.subscriptions = _Coll(subs, "stripe_subscription_id")
        self.payment_reconciliation_log = _Log()

    def __getattr__(self, name):
        # pending-payments sweep etc.
        coll = _Coll([], "x")
        return coll


def _install_stripe(monkeypatch, pis, subs):
    class _List:
        def __init__(self, items):
            self.items = items

        def auto_paging_iter(self):
            return iter(self.items)

    mod = types.ModuleType("stripe")
    mod.PaymentIntent = types.SimpleNamespace(list=lambda **k: _List(pis))
    mod.Subscription = types.SimpleNamespace(list=lambda **k: _List(subs))
    mod.api_key = None
    monkeypatch.setitem(sys.modules, "stripe", mod)
    monkeypatch.setenv("STRIPE_API_KEY", "sk_test_not_real")


def _world(n):
    pis = [_Obj(id=f"pi_{i}", status="succeeded", amount=100 + i, customer=f"c{i}") for i in range(n)]
    pis.append(_Obj(id="pi_open", status="requires_payment_method", amount=1, customer="c"))
    # local: even ids paid, 1 mod 4 mismatched status, 3 mod 4 missing
    payments = []
    for i in range(n):
        if i % 4 == 0:
            payments.append({"stripe_id": f"pi_{i}", "status": "paid"})
        elif i % 4 == 1:
            payments.append({"stripe_id": f"pi_{i}", "status": "pending"})
    subs = [_Obj(id=f"sub_{i}") for i in range(n)]
    local_subs = [{"stripe_subscription_id": f"sub_{i}", "status": "canceled" if i % 3 == 0 else "active",
                   "user_id": f"u{i}"} for i in range(n)]
    return pis, payments, subs, local_subs


def _key(f):
    return tuple(sorted((k, str(v)) for k, v in f.items()))


@pytest.mark.asyncio
async def test_findings_identical_and_reads_are_batched(monkeypatch):
    pis, payments, subs, local_subs = _world(250)
    _install_stripe(monkeypatch, pis, subs)
    db = _DB(payments, local_subs)
    out = await pr.run_reconciliation(db)
    kinds = [f["kind"] for f in out["findings"]]
    # 250 PIs: 63 ok(0 mod 4), 63 mismatch, 124 missing -> expected counts
    assert kinds.count("local_status_mismatch") == sum(1 for i in range(250) if i % 4 == 1)
    assert kinds.count("stripe_paid_missing_locally") == sum(1 for i in range(250) if i % 4 in (2, 3))
    assert kinds.count("stripe_active_local_canceled") == sum(1 for i in range(250) if i % 3 == 0)
    assert out["checked_pi"] == 251 and out["checked_sub"] == 250
    # the point of the change: no per-row reads
    assert db.payments.find_one_calls == 0
    assert db.subscriptions.find_one_calls == 0
    assert db.payments.find_calls <= 1 + 3      # 1 = the stuck-pending sweep, + ceil(250/100)
    assert db.subscriptions.find_calls <= 3


@pytest.mark.asyncio
async def test_empty_stripe_makes_no_local_reads(monkeypatch):
    _install_stripe(monkeypatch, [], [])
    db = _DB([], [])
    out = await pr.run_reconciliation(db)
    assert out["findings"] == []
    assert db.payments.find_calls == 1 and db.subscriptions.find_calls == 0   # 1 = stuck-pending sweep


@pytest.mark.asyncio
async def test_non_succeeded_intents_are_never_looked_up(monkeypatch):
    pis = [_Obj(id=f"pi_{i}", status="canceled", amount=1, customer="c") for i in range(50)]
    _install_stripe(monkeypatch, pis, [])
    db = _DB([], [])
    await pr.run_reconciliation(db)
    assert db.payments.find_calls == 1          # only the stuck-pending sweep


@pytest.mark.asyncio
async def test_batch_read_failure_degrades_to_per_row(monkeypatch):
    pis, payments, subs, local_subs = _world(8)
    _install_stripe(monkeypatch, pis, subs)
    db = _DB(payments, local_subs)

    def _boom(*_a, **_k):
        raise RuntimeError("mongo down")
    db.payments.find = _boom
    out = await pr.run_reconciliation(db)
    # per-row fallback still reaches the same verdicts
    assert sum(1 for f in out["findings"] if f["kind"] == "local_status_mismatch") == 2
    assert db.payments.find_one_calls > 0
