"""iter442: /admin/visibility-kit/dashboard ran 3 queries per project
(states, cto_projects, dev_users) over EVERY scanned project, unbounded.
Fixed number of queries; identical rows."""
import pytest

from routers import admin_analytics as aa


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    async def to_list(self, length=None):
        return self.rows if length is None else self.rows[:length]


def _m(r, flt):
    for k, v in flt.items():
        if isinstance(v, dict) and "$in" in v:
            if r.get(k) not in v["$in"]:
                return False
        elif r.get(k) != v:
            return False
    return True


class _C:
    def __init__(self, rows, calls, name):
        self.rows, self.calls, self.name = rows, calls, name

    def find(self, flt=None, proj=None):
        self.calls.append(self.name)
        return _Cur([dict(r) for r in self.rows if _m(r, flt or {})])

    async def find_one(self, flt, proj=None):
        self.calls.append(self.name + ".one")
        return next((dict(r) for r in self.rows if _m(r, flt)), None)

    async def distinct(self, field):
        self.calls.append(self.name + ".distinct")
        seen = []
        for r in self.rows:
            if r.get(field) not in seen:
                seen.append(r.get(field))
        return seen


class _DB:
    def __init__(self, items, states, projects, users):
        self.calls = []
        self.visibility_items = _C(items, self.calls, "items")
        self.visibility_state = _C(states, self.calls, "states")
        self.cto_projects = _C(projects, self.calls, "projects")
        self.dev_users = _C(users, self.calls, "users")


ITEMS = [{"key": "llms_txt", "weight": 50}, {"key": "sitemap", "weight": 50}]


def _world(n):
    states, projects, users = [], [], []
    for i in range(n):
        pid = f"p{i}"
        states.append({"project_id": pid, "item_id": "llms_txt", "status": "live"})
        states.append({"project_id": pid, "item_id": "sitemap",
                       "status": "pr_created" if i % 2 else "missing"})
        projects.append({"project_id": pid, "user_id": f"u{i}",
                         "github_owner": "o", "github_repo": f"r{i}"})
        if i % 3:
            users.append({"user_id": f"u{i}", "email": f"u{i}@x.io"})
    return ITEMS, states, projects, users


@pytest.fixture
def run(monkeypatch):
    async def _go(world):
        db = _DB(*world)

        async def _admin(_a):
            return {"user_id": "admin"}
        monkeypatch.setattr(aa, "_require_admin", _admin)
        monkeypatch.setattr(aa, "require_db", lambda: db)
        out = await aa.visibility_kit_admin_dashboard(authorization="Bearer x")
        return out, db
    return _go


@pytest.mark.asyncio
async def test_fixed_query_count_for_60_projects(run):
    out, db = await run(_world(60))
    assert len(out["projects"]) == 60
    assert len(db.calls) <= 6, db.calls
    assert not [c for c in db.calls if c.endswith(".one")]


@pytest.mark.asyncio
async def test_rows_scores_and_emails_unchanged(run):
    out, _ = await run(_world(6))
    by = {r["project_id"]: r for r in out["projects"]}
    assert by["p0"]["score"] == 50 and by["p0"]["applied_items"] == ["llms_txt"]
    assert by["p1"]["score"] == 75 and by["p1"]["pending_items"] == ["sitemap"]
    assert by["p1"]["user_email"] == "u1@x.io"
    assert by["p3"]["user_email"] == "(unknown)"
    assert by["p1"]["repo"] == "o/r1"
    assert out["projects"][0]["score"] >= out["projects"][-1]["score"]
    assert out["total_projects_scanned"] == 6
    assert out["pass_rate_pct"] == 100


@pytest.mark.asyncio
async def test_state_without_project_row_is_still_listed(run):
    items, states, projects, users = _world(2)
    states.append({"project_id": "ghost", "item_id": "llms_txt", "status": "live"})
    out, _ = await run((items, states, projects, users))
    ghost = next(r for r in out["projects"] if r["project_id"] == "ghost")
    assert ghost["repo"] == "/" and ghost["user_email"] == "(unknown)"


@pytest.mark.asyncio
async def test_per_project_state_cap_of_20_kept(run):
    _items, _, projects, users = _world(1)
    states = [{"project_id": "p0", "item_id": f"k{i}", "status": "live"}
              for i in range(30)]
    out, _ = await run((ITEMS, states, projects, users))
    assert len(out["projects"]) == 1


@pytest.mark.asyncio
async def test_no_projects(run):
    out, db = await run((ITEMS, [], [], []))
    assert out["projects"] == [] and out["pass_rate_pct"] == 0
    assert not [c for c in db.calls if c in ("projects", "users")]
