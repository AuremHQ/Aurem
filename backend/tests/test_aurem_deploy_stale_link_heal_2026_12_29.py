"""Stale ora-p-* duplicate link must heal to the live hosted project.

SPG case (2026-12-29): Ora stored link -> duplicate proj_46130498b98a
(ora-p-119c18d923, default dirs, never live, no env/domains) while the
real hosted project "spg" proj_f5d7ed115702 (live, build/start commands,
app/api domains) pointed at the same repo. ensure_linked returned the
stored duplicate forever, and _link_as_owner preferred the name match
over the live repo match. Both are fixed; these tests pin the shape.
Rows below use the deployer's real public_project shape (no org_id).
"""
import asyncio

import pytest

from services import aurem_deploy_service as svc

DUP = {"id": "proj_46130498b98a", "name": "ora-p-119c18d923",
       "repo_url": "https://github.com/AuremHQ/spg-hospitality",
       "branch": "main", "live_sha": None, "live_slot": None,
       "build_command": None, "start_command": None,
       "created_at": "2026-12-21T04:44:53Z"}
SPG = {"id": "proj_f5d7ed115702", "name": "spg",
       "repo_url": "https://github.com/AuremHQ/spg-hospitality",
       "branch": "main", "live_sha": "827c6fa6c979", "live_slot": "a",
       "build_command": "npm run build", "start_command": "node dist/main",
       "created_at": "2026-12-20T20:50:32Z"}
PROJECT = {"project_id": "p119c18d923", "user_id": "u1"}


class _Res:
    def __init__(self, n):
        self.matched_count = n


class _Coll:
    def __init__(self, row):
        self.row = row

    async def find_one(self, _filter, _proj=None):
        return dict(self.row)

    async def update_one(self, filt, update):
        if ("aurem_deploy_project_id" in filt
                and filt["aurem_deploy_project_id"]
                != self.row.get("aurem_deploy_project_id")):
            return _Res(0)
        for key, value in update.get("$set", {}).items():
            self.row[key] = value
        for key in update.get("$unset", {}):
            self.row.pop(key, None)
        return _Res(1)


class _DB:
    def __init__(self, row):
        self.cto_projects = _Coll(row)
        self.dev_users = _Coll({})


@pytest.fixture
def rows(monkeypatch):
    state = {"rows": []}

    async def list_projects():
        return [dict(r) for r in state["rows"]]

    async def list_orgs():
        return [{"id": "org_1"}]

    monkeypatch.setattr(svc.client, "list_projects", list_projects)
    monkeypatch.setattr(svc.client, "list_orgs", list_orgs)
    monkeypatch.setattr(svc.client, "expected_org_id", lambda: None)
    return state


def _run(rows, linked, deployer_rows, create=True):
    rows["rows"] = deployer_rows
    row = {"project_id": PROJECT["project_id"], "user_id": "u1",
           "aurem_deploy_project_id": linked, "github_owner": "AuremHQ",
           "github_repo": "spg-hospitality", "branch": "main"}
    out = asyncio.run(svc.ensure_linked(_DB(row), dict(PROJECT), create=create))
    return out, row


def test_stale_duplicate_link_heals_to_live_hosted(rows):
    out, row = _run(rows, "proj_46130498b98a", [DUP, SPG])
    assert out == "proj_f5d7ed115702"
    assert row["aurem_deploy_project_id"] == "proj_f5d7ed115702"


def test_read_path_heals_too(rows):
    out, _ = _run(rows, "proj_46130498b98a", [DUP, SPG], create=False)
    assert out == "proj_f5d7ed115702"


def test_adopt_live_over_name_duplicate(rows):
    out, _ = _run(rows, None, [DUP, SPG])
    assert out == "proj_f5d7ed115702"


def test_live_link_never_healed_away(rows):
    out, _ = _run(rows, "proj_f5d7ed115702", [DUP, SPG])
    assert out == "proj_f5d7ed115702"


def test_live_duplicate_kept(rows):
    dup_live = dict(DUP, live_sha="abc123", live_slot="a")
    out, _ = _run(rows, "proj_46130498b98a", [dup_live, SPG])
    assert out == "proj_46130498b98a"


def test_no_live_alternative_kept(rows):
    out, _ = _run(rows, "proj_46130498b98a", [DUP])
    assert out == "proj_46130498b98a"


def test_own_project_never_healed(rows):
    own = dict(DUP, id="proj_aaaaaaaaaaaa", name="my-app")
    out, _ = _run(rows, "proj_aaaaaaaaaaaa", [own, SPG])
    assert out == "proj_aaaaaaaaaaaa"


def test_branch_mismatch_kept(rows):
    out, _ = _run(rows, "proj_46130498b98a", [DUP, dict(SPG, branch="dev")])
    assert out == "proj_46130498b98a"
