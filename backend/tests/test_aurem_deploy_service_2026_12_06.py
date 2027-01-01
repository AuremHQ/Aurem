"""Unit tests for services/aurem_deploy_service.py (validators, link, deploy state).

The deployer client is replaced by an in-memory fake; Mongo is mongomock behind
an async facade (real query / update-operator semantics, no server needed).
"""
from __future__ import annotations

import asyncio
import re
import time

import pytest

from services import aurem_deploy_client as client
from services import aurem_deploy_config as cfg
from services import aurem_deploy_service as svc
from tests._aio_mongomock import AsyncMongoDB

SHA = "a" * 40


# ── validators ───────────────────────────────────────────────────────
@pytest.mark.parametrize("url,expected", [
    ("https://github.com/acme/app", ("acme", "app")),
    ("https://github.com/Acme-Inc/my.app_2", ("Acme-Inc", "my.app_2")),
])
def test_validate_repo_url_accepts_exact_github_shape(url, expected):
    assert svc.validate_repo_url(url) == expected


@pytest.mark.parametrize("url", [
    "http://github.com/acme/app",                    # not https
    "https://github.com.evil.io/acme/app",           # suffix trick
    "https://evilgithub.com/acme/app",               # prefix trick
    "https://gist.github.com/acme/app",              # other host
    "https://GITHUB.com/acme/app",                   # not an exact match
    "https://user:pw@github.com/acme/app",           # credentials
    "https://github.com@evil.io/acme/app",           # userinfo trick
    "https://github.com:8443/acme/app",              # odd port
    "https://github.com/acme/app?x=1",               # query
    "https://github.com/acme/app#frag",              # fragment
    "https://github.com/acme/app/",                  # trailing slash is not the shape
    "https://github.com/acme/app/tree/main",         # extra path
    "https://github.com/acme",                       # no repo
    "https://github.com//app",                       # empty owner
    "https://github.com/acme/..",                    # dot-dot
    "https://github.com/acme/.",
    "https://github.com/-acme/app",                  # owner may not start with dash
    "https://github.com/acme/app.git",               # .git suffix is ambiguous
    "https://github.com/acme/app\\@evil.io",         # backslash trick
    "https://github.com/acme/ap p",
    "https://github.com/acme/app\n",
    "git@github.com:acme/app.git",
    "file:///etc/passwd",
    "ssh://github.com/acme/app",
    "https://github.com/" + "a" * 40 + "/app",       # owner too long
    "https://github.com/acme/" + "a" * 101,          # repo too long
    "", None, 123, ["https://github.com/a/b"], {"url": "x"},
])
def test_validate_repo_url_rejects_everything_else(url):
    with pytest.raises(ValueError):
        svc.validate_repo_url(url)


def test_build_repo_url_roundtrips_and_validates_parts():
    assert svc.build_repo_url("acme", "app") == "https://github.com/acme/app"
    for owner, repo in [("a/b", "app"), ("acme", "a/b"), ("", "app"), ("acme", ""), ("ac me", "app"),
                        ("acme", "app?x=1"), ("acme", ".."), (None, "app"), ("acme", None)]:
        with pytest.raises(ValueError):
            svc.build_repo_url(owner, repo)


@pytest.mark.parametrize("branch", ["main", "master", "release/1.2", "feature/x_y-z", "v1.0.0", "a" * 100])
def test_validate_branch_accepts(branch):
    assert svc.validate_branch(branch) == branch


@pytest.mark.parametrize("branch", [
    "", " ", "-rf", "--upload-pack=x", "a..b", "a//b", "a/", "a.lock", "a b", "a;b", "a$(id)", "a`id`",
    "a\nb", "a|b", "a&b", "../x", "/abs", "a@{1}", "a~1", "a^", "a:b", "a?b", "a*", "a\\b", "ü", "a" * 101,
    None, 5, ["main"],
])
def test_validate_branch_rejects(branch):
    with pytest.raises(ValueError):
        svc.validate_branch(branch)


def test_deployer_project_name():
    assert svc.deployer_project_name("p_abc123") == "ora-p-abc123"
    for bad in ["", "a/b", "x" * 80, None, "a b"]:
        with pytest.raises(ValueError):
            svc.deployer_project_name(bad)


# The deployer only accepts DNS-label project names; Ora ids are p_<10 hex>,
# so the underscore must not survive into the deployer name (live 400,
# 2026-12-14: POST /projects rejected "ora-p_xxxxxxxxxx").
_DEPLOYER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def test_deployer_project_name_is_dns_safe_for_real_ora_ids():
    name = svc.deployer_project_name("p_0123456789")
    assert name == "ora-p-0123456789"
    assert _DEPLOYER_NAME_RE.fullmatch(name) and len(name) <= 63
    # Deterministic: adoption after a crash looks the project up by this name.
    assert svc.deployer_project_name("p_0123456789") == name


def test_deployer_project_name_no_collisions_from_case_or_separator():
    ids = ["a_b", "a-b", "A_B", "a_B", "AB", "ab"]
    names = [svc.deployer_project_name(pid) for pid in ids]
    assert len(set(names)) == len(ids)
    for name in names:
        assert _DEPLOYER_NAME_RE.fullmatch(name) and len(name) <= 63


def test_deployer_project_name_stays_within_63_chars():
    for pid in ["p_" + "a" * 58, "x" * 60, "_" * 60, "-" * 60, "A" * 60, "a_" * 30]:
        name = svc.deployer_project_name(pid)
        assert _DEPLOYER_NAME_RE.fullmatch(name), (pid, name)
        assert len(name) <= 63 and not name.endswith("-")
    # Long ids that differ only past the truncation point stay distinct.
    assert svc.deployer_project_name("a" * 59 + "b") != svc.deployer_project_name("a" * 59 + "c")
    assert svc.deployer_project_name("a" * 58 + "_b") != svc.deployer_project_name("a" * 58 + "-b")


@pytest.mark.parametrize("raw,expected", [
    ("queued", "queued"), ("PENDING", "queued"), ("building", "building"), ("Running", "building"),
    ("in_progress", "building"), ("deploying", "building"), ("live", "live"), ("green", "live"),
    ("success", "live"), ("SUCCEEDED", "live"), ("failed", "failed"), ("error", "failed"),
    ("red", "failed"), ("cancelled", "failed"), ("weird-new-state", "unknown"), ("", "unknown"),
    (None, "unknown"), (5, "unknown"), ({"x": 1}, "unknown"),
])
def test_normalize_status(raw, expected):
    assert svc.normalize_status(raw) == expected


def test_terminal_and_active_sets():
    assert svc.is_active("queued") and svc.is_active("building")
    assert not svc.is_active("live") and not svc.is_active("failed") and not svc.is_active("unknown")
    assert svc.is_terminal("live") and svc.is_terminal("failed")
    assert not svc.is_terminal("queued") and not svc.is_terminal("unknown")


@pytest.mark.parametrize("url", [
    "https://app.auremcto.com/x", "https://auremcto.com", "https://a.b.auremcto.com/p?q=1",
])
def test_safe_live_url_accepts_https_on_expected_domain(url):
    assert svc.safe_live_url(url) == url


@pytest.mark.parametrize("url", [
    "http://app.auremcto.com", "https://evilauremcto.com", "https://auremcto.com.evil.io",
    "https://user@app.auremcto.com", "https://app.auremcto.com:8443", "javascript:alert(1)",
    "//app.auremcto.com", "https://evil.com\\@app.auremcto.com", "https://app.auremcto.com/ x",
    "https://app.auremcto.com/\n", "data:text/html,<script>1</script>", "https://127.0.0.1", "https://localhost",
    "", None, 7, [], {},
    "https://" + "a" * 2100 + ".auremcto.com",
])
def test_safe_live_url_rejects(url):
    assert svc.safe_live_url(url) is None


def test_safe_live_url_suffixes_are_configurable(monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_LIVE_URL_SUFFIXES", "example.org, other.io")
    assert svc.safe_live_url("https://x.example.org") == "https://x.example.org"
    assert svc.safe_live_url("https://x.auremcto.com") is None


def test_clean_text_strips_controls_caps_length_and_coerces():
    assert svc.clean_text("ok\x00\x1b[31mred\x07\n\tnext") == "ok[31mred next"
    assert len(svc.clean_text("x" * 5000, limit=50)) == 50
    assert svc.clean_text(None) == "" and svc.clean_text(12) == "12" and svc.clean_text({"a": 1}) == ""
    assert svc.clean_text("<img src=x onerror=alert(1)>") == "<img src=x onerror=alert(1)>"  # text, UI renders as text


# ── fake deployer + db ───────────────────────────────────────────────
class FakeDeployer:
    def __init__(self):
        self.created: list[dict] = []
        self.projects: list[dict] = []
        self.triggered: list[str] = []
        self.triggered_shas: list = []
        self.deploys: dict[str, dict] = {}
        self.fail_create: Exception | None = None
        self.fail_trigger: Exception | None = None
        self.fail_get: Exception | None = None
        self.project_payload: dict = {}
        self.n = 0

    async def create_project(self, name, repo_url, branch="main", seat=None):
        await asyncio.sleep(0.01)  # yield so concurrent callers interleave
        if self.fail_create:
            raise self.fail_create
        self.n += 1
        row = {"id": f"dp_{self.n}", "name": name, "repo_url": repo_url, "branch": branch, "org_id": "org_ora", "seat": seat}
        self.created.append(row)
        self.projects.append(row)
        return row

    async def list_orgs(self, *, ignore_switch=False):
        return [{"id": "org_ora", "name": "ORA by Aurem"}]

    async def register_seat(self, org_id, external_user_id, plan):
        return {"external_user_id": external_user_id, "plan": plan}

    async def list_projects(self):
        await asyncio.sleep(0)
        return list(self.projects)

    async def trigger_deploy(self, project_id, sha=None):
        await asyncio.sleep(0.01)
        if self.fail_trigger:
            raise self.fail_trigger
        self.n += 1
        did = f"dep_{self.n}"
        self.triggered.append(project_id)
        self.triggered_shas.append(sha)
        self.deploys[did] = {"status": "queued", "sha": SHA, "steps": []}
        return {"deploy_id": did}

    async def get_deploy(self, deploy_id, project_id=None):
        if self.fail_get:
            raise self.fail_get
        return dict(self.deploys[deploy_id])

    async def get_project(self, project_id):
        return {"id": project_id, **self.project_payload}


@pytest.fixture
def dep(monkeypatch):
    f = FakeDeployer()
    for name in ("create_project", "list_projects", "list_orgs", "register_seat", "trigger_deploy", "get_deploy", "get_project"):
        monkeypatch.setattr(client, name, getattr(f, name))
    monkeypatch.setattr(client, "is_configured", lambda: True)
    return f


@pytest.fixture
def db():
    d = AsyncMongoDB("deploytest")
    return d


async def _project(db, pid="p_one", uid="u1", owner="acme", repo="app", branch="main", **extra):
    doc = {"project_id": pid, "user_id": uid, "github_owner": owner, "github_repo": repo, "branch": branch, **extra}
    await db.cto_projects.insert_one(dict(doc))
    return doc


async def _row(db, pid="p_one"):
    return await db.cto_projects.find_one({"project_id": pid}, {"_id": 0})


# ── ensure_linked ────────────────────────────────────────────────────
async def test_ensure_linked_creates_once_and_stores_ids(db, dep):
    p = await _project(db)
    dp = await svc.ensure_linked(db, p)
    assert dp == "dp_1"
    row = await _row(db)
    assert row["aurem_deploy_project_id"] == "dp_1" and row["aurem_deploy_org_id"] == "org_ora"
    assert dep.created[0]["name"] == "ora-p-one"
    assert dep.created[0]["repo_url"] == "https://github.com/acme/app" and dep.created[0]["branch"] == "main"
    assert "aurem_deploy_link_claim" not in row


async def test_ensure_linked_is_idempotent(db, dep):
    p = await _project(db)
    a = await svc.ensure_linked(db, p)
    b = await svc.ensure_linked(db, await _row(db))
    c = await svc.ensure_linked(db, p)  # stale in-memory doc, id only in the DB
    assert a == b == c and len(dep.created) == 1


async def test_ensure_linked_concurrent_calls_create_exactly_one_project(db, dep):
    p = await _project(db)
    ids = await asyncio.gather(*[svc.ensure_linked(db, dict(p)) for _ in range(8)])
    assert len(set(ids)) == 1 and len(dep.created) == 1


async def test_ensure_linked_adopts_orphan_instead_of_duplicating(db, dep):
    dep.projects.append({"id": "dp_orphan", "name": "ora-p-one", "repo_url": "https://github.com/acme/app"})
    p = await _project(db)
    assert await svc.ensure_linked(db, p) == "dp_orphan"
    assert dep.created == []


async def test_ensure_linked_refuses_name_clash_with_a_different_repo(db, dep):
    dep.projects.append({"id": "dp_x", "name": "ora-p-one", "repo_url": "https://github.com/other/thing"})
    p = await _project(db)
    with pytest.raises(client.AuremDeployError):
        await svc.ensure_linked(db, p)
    assert dep.created == [] and "aurem_deploy_project_id" not in await _row(db)


async def test_ensure_linked_failure_releases_claim_so_retry_works(db, dep):
    p = await _project(db)
    dep.fail_create = client.AuremDeployError("boom", 500)
    with pytest.raises(client.AuremDeployError):
        await svc.ensure_linked(db, p)
    assert "aurem_deploy_link_claim" not in await _row(db)
    dep.fail_create = None
    assert await svc.ensure_linked(db, p) == "dp_1"


async def test_ensure_linked_recovers_from_a_stale_claim(db, dep):
    p = await _project(db, aurem_deploy_link_claim="dead", aurem_deploy_link_claim_at=time.time() - 3600)
    assert await svc.ensure_linked(db, p) == "dp_1"


async def test_ensure_linked_waits_for_a_live_claim_then_uses_its_result(db, dep, monkeypatch):
    monkeypatch.setattr(svc, "LINK_WAIT_S", 2.0)
    p = await _project(db, aurem_deploy_link_claim="other", aurem_deploy_link_claim_at=time.time())

    async def finish_other():
        await asyncio.sleep(0.05)
        await db.cto_projects.update_one(
            {"project_id": "p_one"},
            {"$set": {"aurem_deploy_project_id": "dp_other"},
             "$unset": {"aurem_deploy_link_claim": "", "aurem_deploy_link_claim_at": ""}})

    res, _ = await asyncio.gather(svc.ensure_linked(db, p), finish_other())
    assert res == "dp_other" and dep.created == []


async def test_ensure_linked_gives_up_if_a_live_claim_never_finishes(db, dep, monkeypatch):
    monkeypatch.setattr(svc, "LINK_WAIT_S", 0.1)
    p = await _project(db, aurem_deploy_link_claim="other", aurem_deploy_link_claim_at=time.time())
    with pytest.raises(svc.DeployBusy):
        await svc.ensure_linked(db, p)
    assert dep.created == []


@pytest.mark.parametrize("owner,repo", [("a/b", "app"), ("acme", "x?y"), ("", "app"), (None, None), ("acme", "..")])
async def test_ensure_linked_refuses_bad_repo_before_any_network_call(db, dep, owner, repo):
    p = await _project(db, owner=owner, repo=repo)
    with pytest.raises(client.AuremDeployError):
        await svc.ensure_linked(db, p)
    assert dep.created == [] and dep.projects == []


async def test_ensure_linked_refuses_bad_branch(db, dep):
    p = await _project(db, branch="main; rm -rf /")
    with pytest.raises(client.AuremDeployError):
        await svc.ensure_linked(db, p)
    assert dep.created == []


async def test_ensure_linked_defaults_missing_branch_to_main(db, dep):
    p = await _project(db, branch=None)
    await svc.ensure_linked(db, p)
    assert dep.created[0]["branch"] == "main"


async def test_ensure_linked_other_users_row_is_never_touched(db, dep):
    mine = await _project(db, pid="p_mine", uid="u1")
    await _project(db, pid="p_theirs", uid="u2", repo="other")
    await svc.ensure_linked(db, mine)
    assert "aurem_deploy_project_id" not in await _row(db, "p_theirs")


# ── start_deploy ─────────────────────────────────────────────────────
async def test_start_deploy_creates_queued_record_and_updates_project(db, dep):
    p = await _project(db)
    rec, created = await svc.start_deploy(db, p)
    assert created is True and rec["status"] == "queued" and rec["deploy_id"] == "dep_2"
    stored = await db.aurem_deploys.find_one({"deploy_id": "dep_2"}, {"_id": 0})
    assert stored["project_id"] == "p_one" and stored["user_id"] == "u1"
    assert stored["aurem_deploy_project_id"] == "dp_1" and stored["created_at"] <= time.time()
    assert (await _row(db))["deploy_status"] == "queued"


async def test_start_deploy_returns_the_active_deploy_instead_of_a_second(db, dep):
    p = await _project(db)
    first, c1 = await svc.start_deploy(db, p)
    second, c2 = await svc.start_deploy(db, p)
    assert c1 is True and c2 is False and first["deploy_id"] == second["deploy_id"]
    assert len(dep.triggered) == 1


async def test_start_deploy_concurrent_requests_trigger_exactly_once(db, dep):
    p = await _project(db)
    results = await asyncio.gather(*[svc.start_deploy(db, dict(p)) for _ in range(6)], return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    assert len(dep.triggered) == 1
    assert {r[0]["deploy_id"] for r in ok} == {"dep_2"}
    assert sum(1 for r in ok if r[1]) == 1
    assert await db.aurem_deploys.count_documents({"project_id": "p_one"}) == 1


async def test_start_deploy_after_terminal_deploy_starts_a_new_one(db, dep):
    p = await _project(db)
    first, _ = await svc.start_deploy(db, p)
    await db.aurem_deploys.update_one({"deploy_id": first["deploy_id"]}, {"$set": {"status": "live"}})
    second, created = await svc.start_deploy(db, p)
    assert created is True and second["deploy_id"] != first["deploy_id"] and len(dep.triggered) == 2


async def test_start_deploy_ignores_a_stuck_active_record_after_the_max_age(db, dep):
    p = await _project(db)
    first, _ = await svc.start_deploy(db, p)
    await db.aurem_deploys.update_one(
        {"deploy_id": first["deploy_id"]}, {"$set": {"created_at": time.time() - svc.ACTIVE_MAX_AGE_S - 5}})
    second, created = await svc.start_deploy(db, p)
    assert created is True and second["deploy_id"] != first["deploy_id"]


async def test_start_deploy_trigger_failure_stores_nothing_and_frees_the_lock(db, dep):
    p = await _project(db)
    await svc.ensure_linked(db, p)
    dep.fail_trigger = client.AuremDeployError("down", 502)
    with pytest.raises(client.AuremDeployError):
        await svc.start_deploy(db, p)
    assert await db.aurem_deploys.count_documents({}) == 0
    assert "aurem_deploy_lock" not in await _row(db)
    dep.fail_trigger = None
    _rec, created = await svc.start_deploy(db, p)
    assert created is True


async def test_start_deploy_recovers_from_a_stale_lock(db, dep):
    p = await _project(db, aurem_deploy_lock="dead", aurem_deploy_lock_at=time.time() - 3600)
    _rec, created = await svc.start_deploy(db, p)
    assert created is True


async def test_start_deploy_busy_when_lock_is_held_and_no_active_record(db, dep, monkeypatch):
    monkeypatch.setattr(svc, "DEPLOY_WAIT_S", 0.1)
    p = await _project(db, aurem_deploy_lock="other", aurem_deploy_lock_at=time.time())
    with pytest.raises(svc.DeployBusy):
        await svc.start_deploy(db, p)
    assert dep.triggered == []


async def test_start_deploy_does_not_see_another_projects_active_deploy(db, dep):
    a = await _project(db, pid="p_a", uid="u1", repo="a")
    b = await _project(db, pid="p_b", uid="u1", repo="b")
    ra, _ = await svc.start_deploy(db, a)
    rb, created = await svc.start_deploy(db, b)
    assert created is True and ra["deploy_id"] != rb["deploy_id"]


# ── refresh_deploy ───────────────────────────────────────────────────
async def _started(db, dep):
    p = await _project(db)
    rec, _ = await svc.start_deploy(db, p)
    stored = await db.aurem_deploys.find_one({"deploy_id": rec["deploy_id"]}, {"_id": 0})
    return p, stored


async def test_refresh_moves_through_states_and_stores_steps(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "building", "sha": SHA, "duration_ms": 1200,
                                     "steps": [{"name": "clone", "status": "ok"}, {"name": "build", "status": "running"}]}
    out = await svc.refresh_deploy(db, rec, p)
    assert out["status"] == "building" and out["duration_ms"] == 1200
    assert [s["name"] for s in out["steps"]] == ["clone", "build"]
    assert (await _row(db))["deploy_status"] == "building"


async def test_refresh_live_stores_validated_live_url(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "green", "sha": SHA}
    dep.project_payload = {"live_url": "https://shop.auremcto.com"}
    out = await svc.refresh_deploy(db, rec, p)
    assert out["status"] == "live" and out["live_url"] == "https://shop.auremcto.com"
    row = await _row(db)
    assert row["live_url"] == "https://shop.auremcto.com" and row["deploy_status"] == "live"
    assert out["finished_at"] is not None


async def test_refresh_live_url_can_come_from_the_domain_field(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "live"}
    dep.project_payload = {"domain": "shop.auremcto.com"}
    assert (await svc.refresh_deploy(db, rec, p))["live_url"] == "https://shop.auremcto.com"


@pytest.mark.parametrize("evil", ["javascript:alert(1)", "http://shop.auremcto.com", "https://evil.com", "https://auremcto.com.evil.io"])
async def test_refresh_drops_an_unsafe_live_url(db, dep, evil):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "live", "live_url": evil}
    dep.project_payload = {"live_url": evil, "domain": evil}
    out = await svc.refresh_deploy(db, rec, p)
    assert out["status"] == "live" and out["live_url"] is None
    assert (await _row(db)).get("live_url") is None


async def test_refresh_failed_is_terminal_and_has_no_live_url(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "failed", "steps": [{"name": "build", "status": "failed"}]}
    out = await svc.refresh_deploy(db, rec, p)
    assert out["status"] == "failed" and out["live_url"] is None and out["finished_at"] is not None


async def test_refresh_of_a_terminal_record_does_not_call_the_deployer(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "failed"}
    first = await svc.refresh_deploy(db, rec, p)
    dep.fail_get = RuntimeError("must not be called")
    again = await svc.refresh_deploy(db, await db.aurem_deploys.find_one({"deploy_id": rec["deploy_id"]}, {"_id": 0}), p)
    assert again["status"] == "failed" == first["status"]


async def test_refresh_deployer_error_keeps_the_last_known_state(db, dep):
    p, rec = await _started(db, dep)
    dep.fail_get = client.AuremDeployError("down", 502)
    out = await svc.refresh_deploy(db, rec, p)
    assert out["status"] == "queued" and out["refresh_error"] is True


async def test_refresh_not_configured_keeps_state_and_flags_it(db, dep):
    p, rec = await _started(db, dep)
    dep.fail_get = client.AuremDeployNotConfigured("no key")
    out = await svc.refresh_deploy(db, rec, p)
    assert out["status"] == "queued" and out["refresh_error"] is True


async def test_refresh_degraded_result_is_flagged_and_not_hidden(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "building", "degraded": True, "degraded_reason": "deployer_get_deploy_403"}
    out = await svc.refresh_deploy(db, rec, p)
    assert out["degraded"] is True and out["degraded_reason"] == "deployer_get_deploy_403"


async def test_refresh_unknown_status_is_not_terminal(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "teleporting"}
    out = await svc.refresh_deploy(db, rec, p)
    assert out["status"] == "unknown" and out["finished_at"] is None


async def test_refresh_sanitizes_and_caps_steps_from_untrusted_payload(db, dep):
    p, rec = await _started(db, dep)
    nasty = [{"name": "<script>alert(1)</script>\x00" + "n" * 500, "status": "ok\x1b", "extra": {"a": 1}}] + \
            [{"name": f"s{i}", "status": "ok"} for i in range(200)] + ["not-a-dict", 5, None]
    dep.deploys[rec["deploy_id"]] = {"status": "building", "steps": nasty, "sha": "not-a-sha; drop"}
    out = await svc.refresh_deploy(db, rec, p)
    assert len(out["steps"]) <= svc.MAX_STEPS
    first = out["steps"][0]
    assert set(first) == {"name", "status"} and "\x00" not in first["name"] and len(first["name"]) <= 120
    assert out["sha"] is None  # a malformed sha is dropped, not echoed


async def test_refresh_ignores_unexpected_fields_in_deployer_payload(db, dep):
    p, rec = await _started(db, dep)
    dep.deploys[rec["deploy_id"]] = {"status": "building", "user_id": "attacker", "project_id": "p_other",
                                     "aurem_deploy_project_id": "dp_evil", "$set": {"x": 1}}
    await svc.refresh_deploy(db, rec, p)
    stored = await db.aurem_deploys.find_one({"deploy_id": rec["deploy_id"]}, {"_id": 0})
    assert stored["user_id"] == "u1" and stored["project_id"] == "p_one" and stored["aurem_deploy_project_id"] == "dp_1"


# ── public_view ──────────────────────────────────────────────────────
def test_public_view_whitelists_fields_and_hides_internals():
    rec = {"_id": "oid", "deploy_id": "dep_1", "project_id": "p_one", "user_id": "u1",
           "aurem_deploy_project_id": "dp_1", "status": "live", "raw_status": "green", "sha": SHA,
           "steps": [{"name": "a", "status": "ok"}], "live_url": "https://x.auremcto.com",
           "created_at": 1.0, "updated_at": 2.0, "finished_at": 3.0, "duration_ms": 5, "secret": "s"}
    out = svc.public_view(rec)
    assert out["deploy_id"] == "dep_1" and out["status"] == "live" and out["live_url"] == "https://x.auremcto.com"
    for hidden in ("_id", "user_id", "aurem_deploy_project_id", "raw_status", "secret"):
        assert hidden not in out
    assert svc.public_view({"status": "live", "live_url": "javascript:alert(1)"})["live_url"] is None


# ── added after mutation checks ──────────────────────────────────────
async def test_refresh_with_a_stale_record_never_overwrites_a_finished_one(db, dep):
    p, stale = await _started(db, dep)            # in-memory copy still says "queued"
    await db.aurem_deploys.update_one(
        {"deploy_id": stale["deploy_id"]}, {"$set": {"status": "live", "live_url": "https://a.auremcto.com"}})
    dep.deploys[stale["deploy_id"]] = {"status": "failed"}
    out = await svc.refresh_deploy(db, stale, p)
    assert out["status"] == "live" and out["live_url"] == "https://a.auremcto.com"
    stored = await db.aurem_deploys.find_one({"deploy_id": stale["deploy_id"]}, {"_id": 0})
    assert stored["status"] == "live"
    assert (await _row(db)).get("deploy_status") != "failed"


async def test_ensure_linked_still_creates_when_the_deployer_will_not_list_projects(db, dep, monkeypatch):
    async def forbidden():
        raise client.AuremDeployForbidden()

    monkeypatch.setattr(client, "list_projects", forbidden)
    p = await _project(db)
    assert await svc.ensure_linked(db, p) == "dp_1"


async def test_ensure_linked_project_that_does_not_exist_is_a_404_not_a_wait(db, dep):
    with pytest.raises(client.AuremDeployError) as ei:
        await svc.ensure_linked(db, {"project_id": "p_missing", "user_id": "u1"})
    assert ei.value.status_code == 404 and dep.created == []


async def test_start_deploy_second_call_while_first_is_in_flight_never_reaches_the_deployer(db, dep):
    p = await _project(db)
    await svc.start_deploy(db, p)
    dep.fail_trigger = RuntimeError("a second trigger must not happen")
    _rec, created = await svc.start_deploy(db, p)
    assert created is False and len(dep.triggered) == 1


# ── Dec 25: Preview Deploy hosted/adoption/history ───────────────────
# SPG was already hosted on Aurem Deploy as deployer project "spg"
# (repo AuremHQ/spg-hospitality) before Ora linked it. Deploy Now must
# adopt that project, read paths must never create one on view, and
# history must include deploys that only exist on the deployer.
_SPG_ROW = {"id": "dp_spg", "name": "spg", "branch": "main", "status": "live",
            "live_slot": "blue", "live_sha": SHA,
            "repo_url": "https://github.com/AuremHQ/spg-hospitality",
            "created_at": "2026-12-20T10:00:00+00:00", "updated_at": "2026-12-24T10:00:00+00:00"}


async def _spg_project(db, **extra):
    return await _project(db, pid="p_spg", owner="AuremHQ", repo="spg-hospitality", **extra)


async def test_ensure_linked_adopts_existing_project_by_exact_repo_match(db, dep):
    dep.projects.append(dict(_SPG_ROW))
    p = await _spg_project(db)
    assert await svc.ensure_linked(db, p) == "dp_spg"
    assert dep.created == []  # no duplicate deployer project
    assert (await _row(db, "p_spg"))["aurem_deploy_project_id"] == "dp_spg"


@pytest.mark.parametrize("repo_url", [
    "https://github.com/auremHQ/SPG-Hospitality",      # case
    "https://github.com/AuremHQ/spg-hospitality.git",  # .git suffix
    "https://github.com/AuremHQ/spg-hospitality/",     # trailing slash
    "https://github.com/AuremHQ/spg-hospitality.git/",
])
async def test_ensure_linked_repo_match_normalizes_case_git_and_slash(db, dep, repo_url):
    dep.projects.append({**_SPG_ROW, "repo_url": repo_url})
    p = await _spg_project(db)
    assert await svc.ensure_linked(db, p) == "dp_spg"
    assert dep.created == []


async def test_ensure_linked_repo_match_never_matches_a_different_repo(db, dep):
    dep.projects.append({**_SPG_ROW, "repo_url": "https://github.com/AuremHQ/spg-hospitality-2"})
    dep.projects.append({**_SPG_ROW, "id": "dp_evil", "name": "evil",
                         "repo_url": "https://evil.io/AuremHQ/spg-hospitality"})
    p = await _spg_project(db)
    assert await svc.ensure_linked(db, p, create=False) is None
    assert dep.created == []


async def test_ensure_linked_prefers_deterministic_name_over_repo_match(db, dep):
    dep.projects.append(dict(_SPG_ROW))
    dep.projects.append({"id": "dp_ora", "name": "ora-p-spg",
                         "repo_url": "https://github.com/AuremHQ/spg-hospitality"})
    p = await _spg_project(db)
    assert await svc.ensure_linked(db, p) == "dp_ora"
    assert dep.created == []


async def test_ensure_linked_repo_match_tie_break_live_then_oldest_then_id(db, dep):
    base = {"name": "x", "repo_url": "https://github.com/AuremHQ/spg-hospitality"}
    dep.projects += [
        {**base, "id": "dp_newer_live", "live_sha": SHA, "created_at": "2026-12-22T00:00:00+00:00"},
        {**base, "id": "dp_older_idle", "created_at": "2026-12-01T00:00:00+00:00"},
        {**base, "id": "dp_older_live", "live_slot": "green", "created_at": "2026-12-21T00:00:00+00:00"},
    ]
    p = await _spg_project(db)
    # Live beats idle even though idle is oldest; oldest live wins among live.
    assert await svc.ensure_linked(db, p, create=False) == "dp_older_live"
    assert dep.created == []


async def test_ensure_linked_create_false_without_a_match_returns_none_and_creates_nothing(db, dep):
    p = await _project(db)
    assert await svc.ensure_linked(db, p, create=False) is None
    assert dep.created == [] and dep.projects == []
    assert "aurem_deploy_project_id" not in await _row(db)


async def test_ensure_linked_create_false_adopts_by_repo_and_stores_the_link(db, dep):
    dep.projects.append(dict(_SPG_ROW))
    p = await _spg_project(db)
    assert await svc.ensure_linked(db, p, create=False) == "dp_spg"
    assert dep.created == []
    assert (await _row(db, "p_spg"))["aurem_deploy_project_id"] == "dp_spg"


async def test_ensure_linked_repo_adoption_still_verifies_the_org(db, dep, monkeypatch):
    dep.projects.append(dict(_SPG_ROW))
    monkeypatch.setattr(client, "expected_org_id", lambda: "org_someone_else")
    p = await _spg_project(db)
    with pytest.raises(client.AuremDeployError):
        await svc.ensure_linked(db, p, create=False)
    assert dep.created == []
    assert "aurem_deploy_project_id" not in await _row(db, "p_spg")


async def test_deploy_status_reports_hosted_and_adopts_the_spg_project(db, dep):
    dep.projects.append(dict(_SPG_ROW))
    p = await _spg_project(db, live_url="https://spg.deploy.auremcto.com")
    out = await svc.deploy_status(db, p, available=True, reason="available")
    assert out == {"available": True, "reason": "available", "hosted": True,
                   "linked": True, "live_url": "https://spg.deploy.auremcto.com"}
    assert dep.created == []
    assert "aurem_deploy_project_id" not in out  # booleans only, no ids


async def test_deploy_status_hosted_from_deploy_url_even_when_unavailable(db, dep):
    p = await _spg_project(db, preview_url="https://spg.deploy.auremcto.com")
    out = await svc.deploy_status(db, p, available=False, reason="disabled")
    assert out["hosted"] is True and out["linked"] is False
    assert out["available"] is False and out["reason"] == "disabled"
    assert dep.created == [] and dep.projects == []  # deployer never called


async def test_deploy_status_not_hosted_when_nothing_matches(db, dep):
    p = await _project(db, live_url="https://app.example.com")
    out = await svc.deploy_status(db, p, available=True, reason="available")
    assert out["hosted"] is False and out["linked"] is False and out["live_url"] is None
    assert dep.created == []


async def test_list_secret_keys_and_domains_never_create_on_view(db, dep, monkeypatch):
    async def must_not_call(project_id):
        raise AssertionError("deployer read called for an unlinked project")

    monkeypatch.setattr(client, "list_project_env", must_not_call)
    monkeypatch.setattr(client, "list_project_domains", must_not_call)
    p = await _project(db)
    assert await svc.list_secret_keys(db, p) == []
    assert await svc.list_domains(db, p) == []
    assert dep.created == []


async def test_list_secret_keys_adopts_the_existing_project_instead_of_creating(db, dep, monkeypatch):
    dep.projects.append(dict(_SPG_ROW))
    seen = []

    async def fake_env(project_id):
        seen.append(project_id)
        return [{"key": "DATABASE_URL", "value": "never-returned"}]

    monkeypatch.setattr(client, "list_project_env", fake_env)
    p = await _spg_project(db)
    assert await svc.list_secret_keys(db, p) == ["DATABASE_URL"]
    assert seen == ["dp_spg"] and dep.created == []


async def _ora_deploy(db, deploy_id, created_at, status="live", **extra):
    rec = {"deploy_id": deploy_id, "project_id": "p_spg", "user_id": "u1",
           "aurem_deploy_project_id": "dp_spg", "status": status, "sha": SHA,
           "steps": [], "live_url": "https://spg.deploy.auremcto.com",
           "created_at": created_at, "updated_at": created_at, "finished_at": created_at, **extra}
    await db.aurem_deploys.insert_one(dict(rec))
    return rec


async def test_history_merges_deployer_rows_dedupes_and_keeps_log_tails(db, dep, monkeypatch):
    dep.projects.append(dict(_SPG_ROW))
    p = await _spg_project(db, aurem_deploy_project_id="dp_spg")
    await _ora_deploy(db, "dep_ora", 1_798_102_800.0, status="live")

    async def fake_list_deploys(project_id, limit=20):
        assert project_id == "dp_spg"
        return [
            # Same deploy Ora already knows: Ora's record wins.
            {"id": "dep_ora", "project_id": "dp_spg", "sha": "b" * 40, "status": "failed",
             "created_at": "2026-12-24T09:00:00+00:00", "steps": []},
            # Older deploy that only exists on the deployer (ISO time, log tail).
            {"id": "dep_old", "project_id": "dp_spg", "commit_sha": "c" * 40, "status": "success",
             "created_at": "2026-12-20T09:00:00+00:00",
             "steps": [{"name": "build", "status": "ok", "log_tail": "built ok\x00 " + "x" * 900}]},
            {"id": "dep_bad id!", "status": "live", "created_at": "2026-12-25T09:00:00+00:00"},
        ]

    monkeypatch.setattr(client, "list_deploys", fake_list_deploys)
    out = await svc.list_deploy_history(db, p, limit=20)
    assert [d["deploy_id"] for d in out] == ["dep_ora", "dep_old"]
    assert out[0]["status"] == "live" and out[0]["sha"] == SHA  # Ora record preferred
    old = out[1]
    assert old["status"] == "live" and old["sha"] == "c" * 40
    assert isinstance(old["created_at"], float) and old["created_at"] < out[0]["created_at"]
    assert old["steps"][0]["name"] == "build"
    assert old["steps"][0]["log_tail"].startswith("built ok")
    assert "\x00" not in old["steps"][0]["log_tail"] and len(old["steps"][0]["log_tail"]) <= 500
    assert dep.created == []


async def test_history_adopts_by_repo_and_sorts_newest_first(db, dep, monkeypatch):
    dep.projects.append(dict(_SPG_ROW))
    p = await _spg_project(db)  # not linked in Ora yet

    async def fake_list_deploys(project_id, limit=20):
        return [{"id": "dep_1", "status": "live", "sha": SHA,
                 "created_at": "2026-12-21T09:00:00+00:00", "steps": []},
                {"id": "dep_2", "status": "failed", "sha": SHA,
                 "created_at": 1_797_900_000, "steps": []}]

    monkeypatch.setattr(client, "list_deploys", fake_list_deploys)
    out = await svc.list_deploy_history(db, p, limit=20)
    assert [d["deploy_id"] for d in out] == ["dep_2", "dep_1"]
    assert dep.created == []
    assert (await _row(db, "p_spg"))["aurem_deploy_project_id"] == "dp_spg"


async def test_history_deployer_failure_still_returns_ora_rows(db, dep, monkeypatch):
    p = await _spg_project(db, aurem_deploy_project_id="dp_spg")
    await _ora_deploy(db, "dep_ora", 1_798_102_800.0)

    async def broken(project_id, limit=20):
        raise client.AuremDeployError("down", 502)

    monkeypatch.setattr(client, "list_deploys", broken)
    out = await svc.list_deploy_history(db, p, limit=20)
    assert [d["deploy_id"] for d in out] == ["dep_ora"]


def test_availability_reason_is_one_coarse_word():
    snap = lambda **kw: cfg._snapshot(kw.pop("doc", {}), env_url="", stored_url=None, **kw)
    assert snap(env_key="k", stored_key=None, enabled=True)["reason"] == "available"
    assert snap(env_key="k", stored_key=None, enabled=False)["reason"] == "disabled"
    assert snap(env_key="", stored_key=None, enabled=True)["reason"] == "not_configured"
    unreadable = snap(doc={"api_key_enc": "ciphertext"}, env_key="", stored_key=None, enabled=True)
    assert unreadable["reason"] == "key_unreadable" and unreadable["available"] is False
    # An env key wins over an unreadable stored key: only the switch is off.
    assert snap(doc={"api_key_enc": "ciphertext"}, env_key="k", stored_key=None,
                enabled=False)["reason"] == "disabled"
    assert snap(env_key="", stored_key="stored", enabled=True)["reason"] == "available"


async def test_reveal_secret_returns_only_the_requested_key(db, dep, monkeypatch):
    dep.projects.append(dict(_SPG_ROW))

    async def fake_env(project_id):
        assert project_id == "dp_spg"
        return [{"key": "DATABASE_URL", "value": "db-value"},
                {"key": "API_KEY", "value": "api-value"}]

    monkeypatch.setattr(client, "list_project_env", fake_env)
    p = await _spg_project(db)
    assert await svc.reveal_secret(db, p, "API_KEY") == "api-value"
    assert await svc.reveal_secret(db, p, "MISSING") is None


async def test_reveal_secret_unlinked_project_reveals_nothing(db, dep, monkeypatch):
    async def must_not_call(project_id):
        raise AssertionError("deployer read called for an unlinked project")

    monkeypatch.setattr(client, "list_project_env", must_not_call)
    p = await _project(db)
    assert await svc.reveal_secret(db, p, "API_KEY") is None
    assert dep.created == []


# ── rollback: latest live -> previous live, asal pipeline ─────────────
async def _seed_live_history(db, shas):
    now = time.time()
    for i, sha in enumerate(shas):
        await db.aurem_deploys.insert_one({
            "deploy_id": f"dep_hist_{i}", "project_id": "p_one", "user_id": "u1",
            "aurem_deploy_project_id": "dp_1", "status": "live", "sha": sha,
            "steps": [], "live_url": None, "created_at": now - i * 60,
            "updated_at": now - i * 60, "finished_at": now - i * 60})


async def test_rollback_triggers_a_real_deploy_of_the_previous_live_sha(db, dep):
    dep.projects.append({"id": "dp_1", "name": "ora-p-one", "org_id": "org_ora",
                         "repo_url": "https://github.com/acme/app", "branch": "main"})
    p = await _project(db, aurem_deploy_project_id="dp_1")
    await _seed_live_history(db, ["a" * 40, "b" * 40])
    rec, created = await svc.rollback_deploy(db, p, from_sha="a" * 40, to_sha="b" * 40)
    assert created is True and rec["status"] == "queued" and rec["sha"] == "b" * 40
    # Asal pipeline: deployer ko purana Live number gaya, sirf button nahi.
    assert dep.triggered_shas == ["b" * 40]


async def test_rollback_refuses_a_stale_or_invented_target(db, dep):
    dep.projects.append({"id": "dp_1", "name": "ora-p-one", "org_id": "org_ora",
                         "repo_url": "https://github.com/acme/app", "branch": "main"})
    p = await _project(db, aurem_deploy_project_id="dp_1")
    await _seed_live_history(db, ["a" * 40, "b" * 40])
    with pytest.raises(client.AuremDeployError):
        await svc.rollback_deploy(db, p, from_sha="a" * 40, to_sha="c" * 40)
    with pytest.raises(client.AuremDeployError):
        await svc.rollback_deploy(db, p, from_sha="b" * 40, to_sha="a" * 40)
    assert dep.triggered == [] and dep.triggered_shas == []
