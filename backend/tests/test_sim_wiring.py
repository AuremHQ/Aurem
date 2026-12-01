"""SIM wiring tests — the mandatory read + record, enforced in code.

Covers the wiring points from the SIM contract:
- services/ora_fix_learning.py — SIM gate helpers (read before propose;
  a reverted proposal id must NOT be re-proposed without a new reason)
- services/ora_learning.py — same read, exposed on the chat-side
  learning module
- services/fix_triage.py — SIM-blocked findings never reach the healer
- services/finding_fix_applier.py — begin_attempt before the LLM patch,
  record_outcome after verification with measured numbers; the
  mandatory read BLOCKS a reverted proposal on retry
- services/loop_outcomes.py — mark_reverted records the SIM outcome
- services/loop_rollback.py — a completed rollback records reverted
- backend/evals/runner.py — prompt_hash on every run; measured eval
  outcomes feed the SIM entry's observed field
- services/loop_engine.py — full-scan heal writes an entry and
  records the re-scan's measured outcome

Every test uses a TEMP SIM.md (tmp_path), never the repo's real SIM.md.
GitHub + LLM are mocked at the same boundaries as the existing
regression tests (test_regression_iter2026_34_*); Mongo via the
repo's dict-fake-DB pattern.
"""
from __future__ import annotations

import sys
import types

import pytest

pytestmark = pytest.mark.asyncio

from services import sim  # noqa: E402


# ───────────────────────────── fake DB double ────────────────────────────
class _FakeColl:
    def __init__(self, docs=None):
        self.docs = docs if docs is not None else []

    def _match(self, doc, filt):
        for k, v in (filt or {}).items():
            if isinstance(v, dict) and "$ne" in v:
                if doc.get(k) == v["$ne"]:
                    return False
            elif doc.get(k) != v:
                return False
        return True

    async def find_one(self, filt, proj=None, sort=None):
        for d in self.docs:
            if self._match(d, filt):
                return dict(d)
        return None

    async def insert_one(self, row):
        self.docs.append(dict(row))

    async def update_one(self, filt, update, upsert=False):
        for d in self.docs:
            if self._match(d, filt):
                d.update(update.get("$set", {}))
                for k, v in update.get("$inc", {}).items():
                    d[k] = d.get(k, 0) + v
                for k, v in update.get("$push", {}).items():
                    d.setdefault(k, []).append(v)
                return
        if upsert:
            row = dict(filt)
            row.update(update.get("$set", {}))
            self.docs.append(row)

    async def update_many(self, filt, update):
        for d in self.docs:
            if self._match(d, filt):
                d.update(update.get("$set", {}))

    async def find_one_and_update(self, filt, update,
                                  return_document=False):
        for d in self.docs:
            if self._match(d, filt):
                prior = dict(d)
                d.update(update.get("$set", {}))
                return prior
        return None

    def find(self, filt, proj=None):
        matched = [dict(d) for d in self.docs
                   if self._match(d, filt)]

        class _Cur:
            def __init__(self, items):
                self.items = items

            async def to_list(self, length=None):
                return list(self.items)[:(
                    length if length is not None else len(self.items))]

            def __aiter__(self):
                return self._iter()

            async def _iter(self):
                for item in self.items:
                    yield item

        return _Cur(matched)

    async def delete_many(self, filt):
        self.docs = [d for d in self.docs
                     if not self._match(d, filt)]


class _FakeFixBatches(_FakeColl):
    async def find_one_and_update(self, filt, update,
                                  return_document=False):
        for d in self.docs:
            if self._match(d, filt):
                for k, v in update.get("$inc", {}).items():
                    d[k] = d.get(k, 0) + v
                for k, v in update.get("$push", {}).items():
                    d.setdefault(k, []).append(v)
                for k, v in update.get("$set", {}).items():
                    d[k] = v
                return dict(d)
        return None


class _FakeDB:
    def __init__(self):
        self.cto_projects = _FakeColl([{
            "project_id": "p1", "user_id": "u1",
            "github_owner": "o", "github_repo": "r",
            "github_branch": "main",
        }])
        self.finding_fixes = _FakeColl()
        self.fix_batches = _FakeFixBatches()
        self.cto_open_findings = _FakeColl()
        self.fixed_findings = _FakeColl()
        self.loop_outcomes = _FakeColl()
        self.loop_sessions = _FakeColl()
        self.loop_backups = _FakeColl()
        self._extra = {}

    def __getitem__(self, name):
        return getattr(self, name)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        extra = self.__dict__.setdefault("_extra", {})
        if name not in extra:
            extra[name] = _FakeColl()
        return extra[name]


@pytest.fixture()
def log(tmp_path):
    return str(tmp_path / "SIM.md")


def _seed_reverted(log, rule_id="sql_injection", file="app.py",
                   model="", model_digest=""):
    entry = sim.begin_attempt(
        sim.problem_group("fix", rule_id),
        "fix %s in %s" % (rule_id, file),
        "seeded reverted attempt", "finding no longer triggers",
        model=model, model_digest=model_digest,
        proposal_id="%s@%s" % (rule_id, file), path=log)
    assert entry is not None
    assert sim.record_outcome(entry["id"], "patch did not resolve",
                              "reverted", path=log) is True
    return entry


# ─── A. ora_fix_learning SIM gate helpers ────────────────────────────────
def test_sim_proposal_id_and_problem_group():
    from services import ora_fix_learning as ofl
    assert ofl.sim_proposal_id("sql_injection", "app.py") == \
        "sql_injection@app.py"
    assert ofl.sim_problem_group("sql_injection") == \
        "fix/sql_injection"


def test_sim_blocked_false_on_empty_log(log):
    from services import ora_fix_learning as ofl
    assert ofl.sim_blocked("sql_injection", "app.py",
                           path=log) is False


def test_sim_blocked_true_after_revert(log):
    from services import ora_fix_learning as ofl
    _seed_reverted(log)
    assert ofl.sim_blocked("sql_injection", "app.py",
                           path=log) is True


def test_sim_blocked_false_after_kept(log):
    from services import ora_fix_learning as ofl
    entry = sim.begin_attempt(
        sim.problem_group("fix", "sql_injection"), "c", "r", "p",
        proposal_id="sql_injection@app.py", path=log)
    sim.record_outcome(entry["id"], "fix committed", "kept", path=log)
    assert ofl.sim_blocked("sql_injection", "app.py",
                           path=log) is False


def test_sim_blocked_cross_model_does_not_block(log):
    from services import ora_fix_learning as ofl
    _seed_reverted(log, model="glm-5.2", model_digest="sha256:aaaa")
    assert ofl.sim_blocked("sql_injection", "app.py",
                           model="claude-sonnet-5",
                           model_digest="sha256:bbbb",
                           path=log) is False
    assert ofl.sim_blocked("sql_injection", "app.py",
                           model="glm-5.2",
                           model_digest="sha256:aaaa",
                           path=log) is True


def test_sim_blocked_never_raises_on_unreadable_log():
    from services import ora_fix_learning as ofl
    assert ofl.sim_blocked("sql_injection", "app.py",
                           path="/proc/1/nope/SIM.md") is False


def test_sim_mark_reverted_records_outcome(log):
    from services import ora_fix_learning as ofl
    entry = sim.begin_attempt(
        sim.problem_group("fix", "sql_injection"), "c", "r", "p",
        proposal_id="sql_injection@app.py", path=log)
    assert ofl.sim_mark_reverted(
        "sql_injection", "app.py", "reverted by operator", path=log) \
        is True
    found = sim.find_by_proposal_id(sim.read_entries(log),
                                    "sql_injection@app.py")
    assert found["status"] == "reverted"
    assert "reverted by operator" in found["observed"]
    assert found["id"] == entry["id"]


def test_sim_mark_reverted_false_without_entry(log):
    from services import ora_fix_learning as ofl
    assert ofl.sim_mark_reverted("sql_injection", "app.py",
                                 "reverted", path=log) is False


def test_sim_read_group_returns_blocked_list(log):
    from services import ora_fix_learning as ofl
    _seed_reverted(log)
    read = ofl.sim_read_group("sql_injection", path=log)
    assert read["blocked_proposal_ids"] == ["sql_injection@app.py"]
    assert len(read["failed"]) == 1


# ─── B. ora_learning wrappers (same read, chat-side module) ─────────────
def test_ora_learning_sim_read_group(log):
    from services import ora_learning as ol
    _seed_reverted(log)
    read = ol.sim_read_group("fix/sql_injection", path=log)
    assert read["blocked_proposal_ids"] == ["sql_injection@app.py"]


def test_ora_learning_sim_proposal_blocked(log):
    from services import ora_learning as ol
    assert ol.sim_proposal_blocked("sql_injection@app.py",
                                   "fix/sql_injection",
                                   path=log) is False
    _seed_reverted(log)
    assert ol.sim_proposal_blocked("sql_injection@app.py",
                                   "fix/sql_injection",
                                   path=log) is True
    assert ol.sim_proposal_blocked("other@app.py",
                                   "fix/sql_injection",
                                   path=log) is False


# ─── C. fix_triage — blocked findings never reach the healer ────────────
def test_triage_drops_sim_blocked_finding(log):
    from services.fix_triage import apply_triage_before_heal
    _seed_reverted(log, rule_id="eval_usage", file="a.py")
    findings = [
        {"rule_id": "eval_usage", "file": "a.py", "line": 1,
         "severity": "high", "message": "m"},
        {"rule_id": "sql_injection", "file": "b.py", "line": 2,
         "severity": "high", "message": "m"},
    ]
    real, report = apply_triage_before_heal(findings, {}, sim_path=log)
    rule_ids = [(f.get("rule_id"), f.get("file")) for f in real]
    assert ("eval_usage", "a.py") not in rule_ids
    assert ("sql_injection", "b.py") in rule_ids


def test_triage_passes_everything_with_empty_log(log):
    from services.fix_triage import apply_triage_before_heal
    findings = [
        {"rule_id": "eval_usage", "file": "a.py", "line": 1,
         "severity": "high", "message": "m"},
    ]
    real, report = apply_triage_before_heal(findings, {}, sim_path=log)
    assert len(real) == 1


def test_triage_sim_check_off_preserves_old_behavior(log):
    from services.fix_triage import apply_triage_before_heal
    _seed_reverted(log, rule_id="eval_usage", file="a.py")
    findings = [
        {"rule_id": "eval_usage", "file": "a.py", "line": 1,
         "severity": "high", "message": "m"},
    ]
    real, report = apply_triage_before_heal(
        findings, {}, sim_path=log, sim_check=False)
    assert len(real) == 1


# ─── D. finding_fix_applier — mandatory read + record ───────────────────
# Mock harness copied from test_regression_iter2026_34_* (same
# boundaries: pat_vault, loop_safety branch/PR helpers, fetch, LLM,
# commit_files). GitHub + LLM are mocked; the SIM code under test
# (read_group / begin_attempt / record_outcome) runs for real.
import services.finding_fix_applier as ffa  # noqa: E402
import services.fix_batches as fb  # noqa: E402
import services.loop_safety as ls  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_locks():
    fb._batch_locks.clear()
    yield
    fb._batch_locks.clear()


def _mock_pat(monkeypatch):
    async def _get_token(proj):
        return "ghp_tok", None, None
    monkeypatch.setattr("services.pat_vault.get_repo_token_or_error",
                        _get_token)


def _mock_batch_github(monkeypatch, *, pr_number=55):
    async def _create_branch(**kw):
        return True, None

    async def _open_pr(**kw):
        return {"ok": True,
                "pr_url": f"https://github.com/o/r/pull/{pr_number}",
                "pr_number": pr_number, "reused": False, "error": None}

    async def _add_label(**kw):
        return True, None

    async def _update_body(**kw):
        return True, None

    async def _get_status(**kw):
        return {"ok": True, "merged": False, "state": "open",
                "merge_commit_sha": None}

    monkeypatch.setattr(ls, "create_or_reuse_branch", _create_branch)
    monkeypatch.setattr(ls, "open_or_reuse_pr", _open_pr)
    monkeypatch.setattr(ls, "add_pr_label", _add_label)
    monkeypatch.setattr(ls, "update_pr_body", _update_body)
    monkeypatch.setattr(ls, "get_pr_status", _get_status)


def _finding(rule_id="sql_injection", file="app.py", line=1):
    return {"rule_id": rule_id, "file": file, "line": line,
            "severity": "high", "title": "t", "message": "m"}


def _setup_apply(monkeypatch, db, *, llm_returns="fixed",
                 still_present_after=True, fetch_content="BAD\n"):
    """Wire the fetch/LLM/commit mocks. Returns (commits, llm_calls).
    `still_present_after` controls the re-validation outcome:
    True = the patched content still triggers the finding."""
    _mock_pat(monkeypatch)
    _mock_batch_github(monkeypatch)
    branch_content = {"main": fetch_content}

    async def _fetch(owner, repo, branch, path, token):
        if branch in branch_content:
            return branch_content[branch], None
        return "", "file_not_found"

    llm_calls = []

    async def _llm(*, path, current_content, finding, user_id, db,
                   review_mode=None):
        llm_calls.append(finding.get("rule_id"))
        return llm_returns, None

    def _still_present(content, path, finding):
        # Present in the ORIGINAL content, and (per flag) in the
        # patched content too.
        if content == fetch_content:
            return True
        return still_present_after

    commits = []

    async def _commit(**kw):
        commits.append(kw)
        new_content = kw["files"]["app.py"]
        branch_content[kw["branch"]] = new_content
        return {"sha": "abc1234", "full_sha": "abc1234" * 6,
                "html_url": "https://github.com/o/r/commit/abc1234"}

    monkeypatch.setattr(ffa, "_fetch_file_content", _fetch)
    monkeypatch.setattr(ffa, "_generate_patched_content", _llm)
    monkeypatch.setattr(ffa, "_finding_still_present", _still_present)
    monkeypatch.setattr("services.github_api_writer.commit_files",
                        _commit)
    return commits, llm_calls


async def test_apply_writes_entry_and_records_kept_outcome(
        monkeypatch, log):
    db = _FakeDB()
    commits, llm_calls = _setup_apply(
        monkeypatch, db, llm_returns="GOOD\n",
        still_present_after=False)
    res = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log)
    assert res["ok"] is True
    assert len(commits) == 1
    assert llm_calls == ["sql_injection"]
    entries = sim.read_entries(log)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["proposal_id"] == "sql_injection@app.py"
    assert entry["problem"] == "fix/sql_injection"
    assert entry["predicted"] != ""
    assert entry["status"] == "kept"
    assert "abc1234" in entry["observed"]
    assert "re-validated" in entry["observed"]


async def test_apply_blocks_reverted_proposal_on_retry(
        monkeypatch, log):
    _seed_reverted(log)
    db = _FakeDB()
    commits, llm_calls = _setup_apply(
        monkeypatch, db, llm_returns="GOOD\n",
        still_present_after=False)
    res = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log)
    assert res["ok"] is False
    assert res["error"] == "sim_blocked_reverted_proposal"
    assert llm_calls == []  # LLM never called — blocked first
    assert commits == []  # nothing committed
    # The block wrote NO new entry.
    assert len(sim.read_entries(log)) == 1


async def test_apply_with_new_reason_bypasses_block(
        monkeypatch, log):
    _seed_reverted(log)
    db = _FakeDB()
    commits, llm_calls = _setup_apply(
        monkeypatch, db, llm_returns="GOOD\n",
        still_present_after=False)
    res = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log,
        sim_new_reason="new patch shape: parameterize instead of escape")
    assert res["ok"] is True
    assert llm_calls == ["sql_injection"]
    entries = sim.read_entries(log)
    assert len(entries) == 2
    assert "parameterize instead of escape" in entries[1]["rationale"]
    assert entries[1]["status"] == "kept"


async def test_apply_whitespace_only_reason_does_not_bypass_block(
        monkeypatch, log):
    _seed_reverted(log)
    db = _FakeDB()
    commits, llm_calls = _setup_apply(
        monkeypatch, db, llm_returns="GOOD\n",
        still_present_after=False)
    res = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log,
        sim_new_reason=" \t\n ")
    assert res["ok"] is False
    assert res["error"] == "sim_blocked_reverted_proposal"
    assert llm_calls == []  # LLM never called — still blocked
    assert commits == []
    # The block wrote NO new entry.
    assert len(sim.read_entries(log)) == 1


async def test_deterministic_failure_records_reverted(
        monkeypatch, log):
    db = _FakeDB()
    commits, llm_calls = _setup_apply(
        monkeypatch, db, llm_returns="STILL_BAD\n",
        still_present_after=True)
    res = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log)
    assert res["ok"] is False
    assert res["error"] == "patch_did_not_resolve_finding"
    assert commits == []
    entries = sim.read_entries(log)
    assert len(entries) == 1
    assert entries[0]["status"] == "reverted"
    assert "patch_did_not_resolve_finding" in entries[0]["observed"]
    # And the NEXT retry of the same proposal is now blocked.
    res2 = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log)
    assert res2["ok"] is False
    assert res2["error"] == "sim_blocked_reverted_proposal"


async def test_transient_llm_failure_records_nothing(
        monkeypatch, log):
    db = _FakeDB()
    _mock_pat(monkeypatch)
    _mock_batch_github(monkeypatch)

    async def _fetch(owner, repo, branch, path, token):
        return "BAD\n", None

    async def _llm_error(*, path, current_content, finding, user_id,
                         db, review_mode=None):
        return "", "llm_error: upstream timeout"

    def _still_present(content, path, finding):
        return content == "BAD\n"

    monkeypatch.setattr(ffa, "_fetch_file_content", _fetch)
    monkeypatch.setattr(ffa, "_generate_patched_content", _llm_error)
    monkeypatch.setattr(ffa, "_finding_still_present", _still_present)
    res = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log)
    assert res["ok"] is False
    assert res["error"] == "llm_error: upstream timeout"
    # Inconclusive: the entry stays provisional with no outcome —
    # a transient failure must NOT block future retries.
    entries = sim.read_entries(log)
    assert len(entries) == 1
    assert entries[0]["status"] == "provisional"
    assert entries[0]["observed"] == "(pending evaluation)"
    from services import ora_fix_learning as ofl
    assert ofl.sim_blocked("sql_injection", "app.py",
                           path=log) is False


async def test_revert_finding_fix_records_sim_reverted(
        monkeypatch, log):
    db = _FakeDB()
    commits, llm_calls = _setup_apply(
        monkeypatch, db, llm_returns="GOOD\n",
        still_present_after=False)
    res = await ffa.apply_finding_fix(
        db=db, user={"user_id": "u1"}, project_id="p1",
        finding=_finding(), sim_path=log)
    assert res["ok"] is True
    fix_id = res["fix_id"]
    assert sim.find_by_proposal_id(
        sim.read_entries(log), "sql_injection@app.py")["status"] \
        == "kept"

    # Revert via the batch door (the fix row carries batch_id).
    # parent_commit_sha comes from _get_branch_head at commit time —
    # mock it so the fix row supports revert (like test_34's H3 test
    # hand-crafts the row, we get it from the real apply path).
    async def _head(owner, repo, branch, token):
        return {"sha": "parent1"}

    monkeypatch.setattr(
        "services.github_api_writer._get_branch_head", _head)
    # NOTE: _setup_apply's commit mock was already replaced above by
    # the apply call; re-run apply is NOT needed — but the row was
    # written with parent_commit_sha="" because _get_branch_head was
    # unmocked during apply. Patch the row directly (same shape the
    # real commit path writes when the head lookup succeeds).
    assert db.finding_fixes.docs
    db.finding_fixes.docs[0]["parent_commit_sha"] = "parent1"

    async def _fetch(owner, repo, ref, path, token):
        if ref == "parent1":
            return "BAD\n", None
        # after_sha (full sha) and the batch branch both hold the
        # post-fix content.
        return "GOOD\n", None
    monkeypatch.setattr(ffa, "_fetch_file_content", _fetch)

    async def _close_pr(**kw):
        return True, None
    monkeypatch.setattr(ls, "close_pr", _close_pr)

    async def _commit_revert(**kw):
        return {"sha": "rev1", "full_sha": "rev1" * 10,
                "html_url": ""}

    monkeypatch.setattr("services.github_api_writer.commit_files",
                        _commit_revert)
    out = await ffa.revert_finding_fix(
        db, fix_id=fix_id, token="tok", sim_path=log)
    assert out["ok"] is True
    found = sim.find_by_proposal_id(
        sim.read_entries(log), "sql_injection@app.py")
    assert found["status"] == "reverted"
    assert "revert" in found["observed"].lower()


# ─── E. loop_outcomes.mark_reverted ───────────────────────────────────────
async def test_mark_reverted_records_sim_outcome(log):
    from services import loop_outcomes
    db = _FakeDB()
    full_sha = "abc1234" * 6
    db.loop_outcomes.docs.append({
        "commit_sha": full_sha, "loop_id": "loop_1",
        "reverted": False,
    })
    db.finding_fixes.docs.append({
        "fix_id": "fx_1", "rule_id": "sql_injection", "file": "app.py",
        "commit_sha": full_sha,
    })
    entry = sim.begin_attempt(
        sim.problem_group("fix", "sql_injection"), "c", "r", "p",
        proposal_id="sql_injection@app.py", path=log)
    sim.record_outcome(entry["id"], "fix committed", "kept", path=log)
    out = await loop_outcomes.mark_reverted(
        db, commit_sha=full_sha, sim_path=log)
    assert out["marked"] is True
    found = sim.find_by_proposal_id(
        sim.read_entries(log), "sql_injection@app.py")
    assert found["status"] == "reverted"
    assert full_sha[:7] in found["observed"]


async def test_mark_reverted_unknown_sha_changes_nothing(log):
    from services import loop_outcomes
    db = _FakeDB()
    out = await loop_outcomes.mark_reverted(
        db, commit_sha="deadbeef" * 5, sim_path=log)
    assert out["marked"] is False
    assert sim.read_entries(log) == []


# ─── F. evals/runner — prompt_hash + measured outcomes ───────────────────
def test_compute_prompt_hash_deterministic_and_sensitive(tmp_path):
    from evals import runner
    d = tmp_path / "prompts"
    d.mkdir()
    (d / "prompt.py").write_text("system prompt v1")
    h1 = runner.compute_prompt_hash(str(d))
    h2 = runner.compute_prompt_hash(str(d))
    assert h1 == h2
    assert h1.startswith("sha256:")
    assert len(h1) == len("sha256:") + 64
    (d / "prompt.py").write_text("system prompt v2")
    assert runner.compute_prompt_hash(str(d)) != h1


def test_compute_prompt_hash_missing_dir_is_empty():
    from evals import runner
    assert runner.compute_prompt_hash("/proc/1/no-such-dir") == ""


def test_sim_record_eval_outcome_feeds_measured_numbers(log):
    from evals import runner
    entry = sim.begin_attempt(
        "prompt/grounding", "add ask-when-missing rule", "r",
        "eval pass rate rises", prompt_hash="sha256:abc", path=log)
    report = {"ok": True, "prompt_hash": "sha256:abc",
              "summary": {"total": 10, "passed": 9, "hard_fails": 0,
                          "soft_fails": 1}}
    assert runner.sim_record_eval_outcome(
        entry["id"], report, path=log) is True
    found = sim.read_entries(log)[0]
    assert found["status"] == "kept"
    assert "9/10" in found["observed"]
    assert "hard_fails=0" in found["observed"]


def test_sim_record_eval_outcome_failed_eval_reverts(log):
    from evals import runner
    entry = sim.begin_attempt(
        "prompt/grounding", "add ask-when-missing rule", "r",
        "eval pass rate rises", prompt_hash="sha256:abc", path=log)
    report = {"ok": False, "prompt_hash": "sha256:abc",
              "summary": {"total": 10, "passed": 6, "hard_fails": 2,
                          "soft_fails": 0}}
    assert runner.sim_record_eval_outcome(
        entry["id"], report, path=log) is True
    assert sim.read_entries(log)[0]["status"] == "reverted"


def test_sim_record_eval_outcome_unknown_entry_false(log):
    from evals import runner
    report = {"ok": True, "summary": {"total": 1, "passed": 1}}
    assert runner.sim_record_eval_outcome(
        "SIM-9999", report, path=log) is False


async def test_eval_run_report_carries_prompt_hash(monkeypatch, tmp_path):
    """Keyless quick run: the report must carry prompt_hash (Teji's
    Dec 1 decision) even though the LLM batteries are skipped."""
    monkeypatch.delenv("EMERGENT_LLM_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    # Stub the two heavy routers the offline tests import: the real
    # services.llm package is not in this tree.
    chat_helpers = types.ModuleType("services.chat_helpers")
    chat_helpers.classify_intent = lambda msg, a, b: "A"
    sys.modules["services.chat_helpers"] = chat_helpers
    smr = types.ModuleType("services.semantic_mode_router")
    smr.is_enabled = lambda: False
    sys.modules["services.semantic_mode_router"] = smr
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "prompt.py").write_text("test prompt")
    monkeypatch.setenv("ORA_PROMPTS_DIR", str(prompts))
    from evals import runner
    report = await runner.run(quick=True)
    assert report["prompt_hash"].startswith("sha256:")
    assert report["prompt_hash"] == \
        runner.compute_prompt_hash(str(prompts))


# ─── G. loop_engine — heal writes an entry, verification records it ────
def _stub_parliament(monkeypatch, fixed_content):
    """Stub core.parliament in sys.modules (lazy import in the engine)."""
    import services.loop_engine as le  # noqa: F401  (import for side effect)

    class _Healer:
        async def heal(self, **kw):
            return {"status": "retry", "output": fixed_content}

    class _Parliament:
        def __init__(self, db=None):
            self.healer = _Healer()

    mod = types.ModuleType("core.parliament")
    mod.Parliament = _Parliament
    monkeypatch.setitem(sys.modules, "core.parliament", mod)


async def test_scan_heal_writes_entry_and_records_rescan_outcome(
        monkeypatch, log):
    monkeypatch.setenv("ORA_SIM_PATH", log)
    _stub_parliament(monkeypatch, "x = y\n")
    from services import loop_engine as le

    # Stub the scanner boundaries (both lazily imported inside
    # _run_full_scan_pass): services.full_scan_orchestrator runs the
    # scan; services.loop_full_scan carries health/retry helpers.
    # First scan flags eval_usage, the post-heal re-scan is clean.
    calls = {"n": 0}

    def _run_full_scan(files):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "findings": [{"rule_id": "eval_usage", "file": "a.py",
                              "line": 1, "severity": "high",
                              "message": "eval() call"}],
                "summary": {"total": 1}, "scanner_status": "ok",
                "degraded": False, "critical_count": 1, "high_count": 0,
                "elapsed_seconds": 0.1,
            }
        return {"findings": [], "summary": {"total": 0},
                "scanner_status": "ok", "degraded": False,
                "critical_count": 0, "high_count": 0,
                "elapsed_seconds": 0.1}

    def _group(findings, scoped_paths=None):
        out = {}
        for f in findings or []:
            out.setdefault(f.get("file") or "", []).append(f)
        return out

    orch = types.ModuleType("services.full_scan_orchestrator")
    orch.run_full_scan = _run_full_scan
    orch.should_run_full_scan = lambda files: (True, "test")
    orch.files_to_text_cache = lambda files: {
        f.get("path"): f.get("content", "") for f in files}
    orch.group_findings_for_self_heal = _group
    monkeypatch.setitem(
        sys.modules, "services.full_scan_orchestrator", orch)

    lfs = types.ModuleType("services.loop_full_scan")
    lfs.MAX_SCAN_HEALS = 2
    lfs.record_scan_health = lambda result: None
    lfs.format_retry_message = lambda a, r: "retry"
    lfs.format_ship_block_reason = lambda r: "blocked"

    async def _persist_findings(db, *, user_id, project_id, findings):
        return None
    lfs.persist_findings_to_backlog = _persist_findings
    monkeypatch.setitem(sys.modules, "services.loop_full_scan", lfs)

    db = _FakeDB()
    engine = le.LoopEngine(db, "loop_1", "u1", "p1", "build x")
    submitted = [{"path": "a.py", "content": "x = eval(y)\n"}]
    await engine._run_full_scan_pass(submitted)
    assert submitted[0]["content"] == "x = y\n"
    entries = sim.read_entries(log)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["problem"].startswith("loop-scan-heal/")
    assert entry["proposal_id"].startswith("scan-heal@a.py#")
    assert entry["status"] == "kept"
    assert "0 findings remain" in entry["observed"]
    assert "re-scan" in entry["observed"]


async def test_verify_self_heal_records_measured_outcome(
        monkeypatch, log):
    monkeypatch.setenv("ORA_SIM_PATH", log)
    _stub_parliament(monkeypatch, "import os\n\nx = 1\n")
    from services import loop_engine as le
    import services.loop_verify as lv

    calls = {"n": 0}

    async def _verify(files):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False,
                    "results": [{"path": "a.py", "ok": False,
                                 "stdout": "a.py:3:1: E402 module level "
                                           "import not at top of file",
                                 "stderr": ""}],
                    "errors": ["a.py: E402 module level import"]}
        return {"ok": True,
                "results": [{"path": "a.py", "ok": True,
                             "stdout": "", "stderr": ""}],
                "errors": []}

    monkeypatch.setattr(lv, "verify_files", _verify)
    db = _FakeDB()
    engine = le.LoopEngine(db, "loop_1", "u1", "p1", "build x")
    engine.context["submitted_files"] = [
        {"path": "a.py", "content": "x = 1\nimport os\n"},
    ]
    await engine._do_verify()
    entries = sim.read_entries(log)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["problem"] == "loop-verify-heal/E402"
    assert entry["proposal_id"] == "lint-heal@a.py#E402"
    assert entry["status"] == "kept"
    assert "verify passed" in entry["observed"]
    assert "1/1" in entry["observed"]


# ─── H. loop_rollback — completed rollback records reverted ─────────────
async def test_run_rollback_records_sim_reverted(monkeypatch, log):
    monkeypatch.setenv("ORA_SIM_PATH", log)
    from services import loop_rollback
    orig_sha = "abc1234" * 6
    db = _FakeDB()
    db.finding_fixes.docs.append({
        "fix_id": "fx_1", "rule_id": "sql_injection", "file": "app.py",
        "commit_sha": orig_sha,
    })
    entry = sim.begin_attempt(
        sim.problem_group("fix", "sql_injection"), "c", "r", "p",
        proposal_id="sql_injection@app.py", path=log)
    sim.record_outcome(entry["id"], "fix committed", "kept", path=log)

    async def _revert(**kw):
        return {"sha": "rb1", "full_sha": "rb1" * 10,
                "html_url": "https://github.com/o/r/commit/rb1"}

    async def _verify_head(owner, repo, branch, sha, token):
        return {"verified": True}

    monkeypatch.setattr(
        "services.github_api_writer.revert_commit", _revert)
    monkeypatch.setattr(
        "services.github_api_writer.verify_branch_head", _verify_head)
    project = {"github_owner": "o", "github_repo": "r",
               "branch": "main", "user_id": "u1", "project_id": "p1"}
    await loop_rollback.run_rollback(
        db, "loop_1", project, orig_sha, "tok")
    found = sim.find_by_proposal_id(
        sim.read_entries(log), "sql_injection@app.py")
    assert found is not None
    assert found["status"] == "reverted"
    assert "rollback" in found["observed"].lower()
