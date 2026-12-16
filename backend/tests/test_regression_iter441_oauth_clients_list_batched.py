"""iter441: list_ora_chat_oauth_clients did find_one + count_documents per
client (2N queries). Fixed query count, same output."""
import pytest

from routers import oauth

RES = oauth.MCP_ORA_CHAT_RESOURCE_PATH


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    async def to_list(self, n):
        return self.rows


class _Keys:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls

    async def distinct(self, field, flt):
        self.calls.append("distinct")
        return sorted({r[field] for r in self.rows
                       if all(r.get(k) == v for k, v in flt.items())})

    def aggregate(self, pipeline):
        self.calls.append("aggregate")
        match = pipeline[0]["$match"]
        ids = match["client_id"]["$in"]
        counts = {}
        for r in self.rows:
            if (r.get("client_id") in ids and r.get("source") == match["source"]
                    and r.get("resource") == match["resource"]
                    and r.get("active") is True):
                counts[r["client_id"]] = counts.get(r["client_id"], 0) + 1
        return _Cur([{"_id": k, "n": v} for k, v in counts.items()])

    async def count_documents(self, flt):
        self.calls.append("count")
        return sum(1 for r in self.rows
                   if all(r.get(k) == v for k, v in flt.items()))


class _Dcr:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls

    async def find_one(self, flt, proj=None):
        self.calls.append("dcr_find_one")
        return next((dict(r) for r in self.rows
                     if r["client_id"] == flt["client_id"]), None)

    def find(self, flt, proj=None):
        self.calls.append("dcr_find")
        ids = flt["client_id"]["$in"]
        return _Cur([dict(r) for r in self.rows if r["client_id"] in ids])


class _DB:
    def __init__(self, keys, dcr):
        self.calls = []
        self.api_keys = _Keys(keys, self.calls)
        self.oauth_dcr_clients = _Dcr(dcr, self.calls)


def _world(n):
    keys, dcr = [], []
    for i in range(n):
        cid = f"client-{i:03d}-abcdefghijklmnopqrstuvwxyz"
        for j in range(3):
            keys.append({"client_id": cid, "source": "oauth", "resource": RES,
                         "active": j != 2})
        if i % 2 == 0:
            dcr.append({"client_id": cid, "client_name": f"App {i}"})
    keys.append({"client_id": "unknown", "source": "oauth", "resource": RES,
                 "active": True})
    keys.append({"client_id": "other", "source": "oauth", "resource": "/other",
                 "active": True})
    return keys, dcr


@pytest.fixture
def patch_db(monkeypatch):
    def _set(db):
        monkeypatch.setattr(oauth, "get_db", lambda: db)
        return db
    return _set


@pytest.mark.asyncio
async def test_fixed_query_count_for_40_clients(patch_db):
    db = patch_db(_DB(*_world(40)))
    out = await oauth.list_ora_chat_oauth_clients()
    assert len(out) == 40
    assert len(db.calls) <= 3, db.calls


@pytest.mark.asyncio
async def test_output_unchanged(patch_db):
    keys, dcr = _world(5)
    patch_db(_DB(keys, dcr))
    out = await oauth.list_ora_chat_oauth_clients()
    by = {o["client_id"]: o for o in out}
    assert "unknown" not in by and "other" not in by
    c0, c1 = "client-000-abcdefghijklmnopqrstuvwxyz", "client-001-abcdefghijklmnopqrstuvwxyz"
    assert by[c0] == {"client_id": c0, "client_name": "App 0", "active_access_tokens": 2}
    assert by[c1]["client_name"] == c1[:24]
    assert by[c1]["active_access_tokens"] == 2


@pytest.mark.asyncio
async def test_client_with_no_active_tokens_reports_zero(patch_db):
    keys = [{"client_id": "c1", "source": "oauth", "resource": RES, "active": False}]
    patch_db(_DB(keys, []))
    out = await oauth.list_ora_chat_oauth_clients()
    assert out == [{"client_id": "c1", "client_name": "c1", "active_access_tokens": 0}]


@pytest.mark.asyncio
async def test_no_clients_makes_no_followup_queries(patch_db):
    db = patch_db(_DB([], []))
    assert await oauth.list_ora_chat_oauth_clients() == []
    assert db.calls == ["distinct"]


@pytest.mark.asyncio
async def test_db_unavailable_returns_empty(monkeypatch):
    monkeypatch.setattr(oauth, "get_db", lambda: None)
    assert await oauth.list_ora_chat_oauth_clients() == []
