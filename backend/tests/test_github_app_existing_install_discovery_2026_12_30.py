"""Existing GitHub App installation, missing workspace record (2026-12-30).

Live root cause: AUREM DevOps was already installed on AuremHQ and
covered AuremHQ/spg-hospitality, but the polarisbuiltinc workspace had
no github_installations row. Add Project therefore showed "No GitHub
App access granted" and the grant wizard could not finish, because
GitHub routes an already-installed app through Configure and drops
state. /github/app/status only read existing DB rows; it never asked
GitHub which installations the signed-in GitHub user can access.

Fix chain: status discovers installations via the user's stored
GitHub OAuth token (GET /user/installations — GitHub-verified access,
never a client-supplied installation_id), links unlinked/missing
rows to the workspace, and returns their repos so Add Project is
allowed. An installation owned by another Aurem account is never
re-pointed.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def to_list(self, length=None):
        return list(self._rows[: length or len(self._rows)])


class _Collection:
    def __init__(self, rows=None):
        self.rows = list(rows or [])

    @staticmethod
    def _match(row, query):
        for k, v in query.items():
            if k == "$or":
                if not any(_Collection._match(row, sub) for sub in v):
                    return False
            elif isinstance(row.get(k), list):
                if v not in row[k]:
                    return False
            elif row.get(k) != v:
                return False
        return True

    async def find_one(self, query, projection=None):
        for row in self.rows:
            if self._match(row, query):
                return dict(row)
        return None

    def find(self, query, projection=None):
        return _Cursor([dict(r) for r in self.rows if self._match(r, query)])

    async def update_one(self, query, update):
        for row in self.rows:
            if self._match(row, query):
                row.update(update.get("$set") or {})
                for k, v in (update.get("$addToSet") or {}).items():
                    row.setdefault(k, [])
                    if v not in row[k]:
                        row[k].append(v)
                return
        raise AssertionError(f"update_one matched nothing: {query}")

    async def find_one_and_update(self, query, update, upsert=False,
                                  return_document=None):
        for row in self.rows:
            if self._match(row, query):
                row.update(update.get("$set") or {})
                return dict(row)
        if not upsert:
            return None
        row = dict(update.get("$setOnInsert") or {})
        row.update(update.get("$set") or {})
        self.rows.append(row)
        return dict(row)


class _Db:
    def __init__(self, installations=None, users=None):
        self.github_installations = _Collection(installations)
        self.dev_users = _Collection(users)


def _wire(monkeypatch, db, user_id="ws-user-1"):
    import routers.github_app as gha
    import services.team_permissions as tp

    async def _fake_current_dev(authorization=None):
        return {"user_id": user_id}

    async def _fake_check_permission(user, *_a, **_k):
        return {"effective_account_id": user_id}

    monkeypatch.setattr(gha, "current_dev", _fake_current_dev)
    monkeypatch.setattr(gha, "require_db", lambda: db)
    monkeypatch.setattr(tp, "check_permission", _fake_check_permission)
    if hasattr(gha, "_DISCOVERY_LAST_ATTEMPT"):
        gha._DISCOVERY_LAST_ATTEMPT.clear()
    return gha


async def test_existing_installation_missing_workspace_record_is_discovered_and_linked(monkeypatch):
    db = _Db(users=[{
        "user_id": "ws-user-1",
        "github": {"login": "polarisbuiltinc-wq", "access_token": "gho_test"},
    }])
    gha = _wire(monkeypatch, db)

    async def _fake_user_installations(token):
        assert token == "gho_test"
        return [{
            "id": 164054940,
            "account": {"login": "AuremHQ", "type": "Organization", "id": 1},
            "target_type": "Organization",
            "repository_selection": "selected",
            "permissions": {"contents": "write"},
            "events": [],
            "suspended_at": None,
        }]

    async def _fake_repos(installation_id):
        assert installation_id == 164054940
        return [{"id": 9, "full_name": "AuremHQ/spg-hospitality",
                 "private": True, "default_branch": "main"}]

    monkeypatch.setattr(gha._ga, "list_installations_for_user",
                        _fake_user_installations)
    monkeypatch.setattr(gha._ga, "list_installation_repos", _fake_repos)

    result = await gha.connect_status(authorization="Bearer x")

    assert result["state"] == "connected"
    assert result["installations"][0]["installation_id"] == 164054940
    assert result["repos"][0]["full_name"] == "AuremHQ/spg-hospitality"
    row = db.github_installations.rows[0]
    assert row["user_id"] == "ws-user-1"
    assert row["github_login"] == "AuremHQ"


async def test_discovery_links_second_workspace_without_stealing_primary(monkeypatch):
    db = _Db(
        installations=[{
            "installation_id": 164054940, "user_id": "other-user",
            "active": True, "github_login": "AuremHQ",
            "repositories": [{"id": 9, "full_name": "AuremHQ/spg-hospitality"}],
        }],
        users=[{"user_id": "ws-user-1",
                "github": {"login": "polarisbuiltinc-wq",
                           "access_token": "gho_test"}}],
    )
    gha = _wire(monkeypatch, db)

    async def _fake_user_installations(token):
        return [{"id": 164054940,
                 "account": {"login": "AuremHQ", "type": "Organization"},
                 "suspended_at": None}]

    monkeypatch.setattr(gha._ga, "list_installations_for_user",
                        _fake_user_installations)

    async def _fake_repos(installation_id):
        return [{"id": 9, "full_name": "AuremHQ/spg-hospitality",
                 "private": True, "default_branch": "main"}]

    monkeypatch.setattr(gha._ga, "list_installation_repos", _fake_repos)

    result = await gha.connect_status(authorization="Bearer x")

    # 2026-12-31 SPG heal: GitHub proved access, so the second
    # workspace links as additional account; primary owner unchanged.
    assert result["state"] == "connected"
    assert result["repos"][0]["full_name"] == "AuremHQ/spg-hospitality"
    assert db.github_installations.rows[0]["user_id"] == "other-user"
    assert db.github_installations.rows[0]["linked_account_ids"] == ["ws-user-1"]


async def test_no_github_token_stays_pending_without_discovery(monkeypatch):
    db = _Db(users=[{"user_id": "ws-user-1", "github": {}}])
    gha = _wire(monkeypatch, db)

    async def _must_not_call(token):  # pragma: no cover
        raise AssertionError("discovery without a token")

    monkeypatch.setattr(gha._ga, "list_installations_for_user", _must_not_call)

    result = await gha.connect_status(authorization="Bearer x")
    assert result["state"] == "pending"
    assert result["installations"] == []
