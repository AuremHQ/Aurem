"""Self-Improvement Memory (SIM) — the structured change log.

SIM (arXiv 2611.18856, Nov 13 2026) wired into Ora by Aurem: one
append-only entry per attempted change (predicted before, measured
after), failed attempts kept, mandatory group read before a new
proposal, and model identity on every entry so learning from one
model never leaks into another model's prompts.

These tests pin:
- entry format + round-trip, append-only (old lines never change),
  predicted fixed before evaluation, measured outcome appended after
- failed attempts kept + failed-first read order
- cross-model guard (fail closed: untagged never matches a tagged run)
- blocked proposal ids (a SIM-reverted proposal is not re-proposed)
- prompt_hash carried (Teji's Dec 1 decision: eval runs save the
  prompt hash with every run)
- server-safe file locking (timeout, best-effort, never raises)

Stdlib only, no model calls, no Mongo, temp dirs only.
Tests use a TEMP SIM.md (tmp_path), never the repo's real SIM.md.
"""
from __future__ import annotations

import os
import threading
import time

import pytest

from services import sim


GROUP = "fix/sql_injection"
MODEL_A = "glm-5.2"
DIGEST_A = "sha256:aaaa"
MODEL_B = "claude-sonnet-5"
DIGEST_B = "sha256:bbbb"


@pytest.fixture()
def log(tmp_path):
    return str(tmp_path / "SIM.md")


def _begin(log, **kw):
    kw.setdefault("path", log)
    return sim.begin_attempt(**kw)


# --- identity rule (fail closed) ----------------------------------------
def test_identity_no_identity_either_side_matches_legacy():
    assert sim.identity_matches("", "", None, None) is True


def test_identity_same_digest_matches_even_under_another_name():
    assert sim.identity_matches(MODEL_A, DIGEST_A, "other-name",
                                DIGEST_A) is True


def test_identity_same_name_matches_when_no_digest_either_side():
    assert sim.identity_matches(MODEL_A, "", MODEL_A, None) is True


def test_identity_different_digest_does_not_match():
    assert sim.identity_matches(MODEL_A, DIGEST_A, MODEL_A,
                                DIGEST_B) is False


def test_identity_different_name_does_not_match():
    assert sim.identity_matches(MODEL_A, "", MODEL_B, None) is False


def test_identity_untagged_entry_never_matches_tagged_run():
    assert sim.identity_matches("", "", MODEL_A, DIGEST_A) is False


def test_identity_tagged_entry_matches_untagged_legacy_run():
    assert sim.identity_matches(MODEL_A, DIGEST_A, "", "") is True


def test_identity_run_knows_digest_entry_has_none_no_match():
    assert sim.identity_matches(MODEL_A, "", MODEL_A, DIGEST_A) is False


def test_entry_applies_rejects_non_dict():
    assert sim.entry_applies(None) is False
    assert sim.entry_applies("nope") is False


# --- entry format + round-trip -------------------------------------------
def test_begin_attempt_returns_entry_with_id(log):
    entry = _begin(log, problem=GROUP,
                   change="parameterize the query",
                   rationale="string formatting lets input escape",
                   predicted="finding no longer triggers; commit lands",
                   model=MODEL_A, model_digest=DIGEST_A,
                   bench="vanguard", round_no="1",
                   proposal_id="sql_injection@app.py")
    assert entry is not None
    assert entry.get("id") == "SIM-0001"
    assert entry.get("predicted") == \
        "finding no longer triggers; commit lands"
    assert entry.get("observed") == "(pending evaluation)"
    assert entry.get("status") == "provisional"


def test_read_entries_round_trips_entry(log):
    _begin(log, problem=GROUP, change="parameterize the query",
           rationale="r", predicted="p", model=MODEL_A,
           model_digest=DIGEST_A, bench="vanguard", round_no="1",
           proposal_id="sql_injection@app.py")
    entries = sim.read_entries(log)
    assert len(entries) == 1
    assert entries[0].get("change") == "parameterize the query"
    assert entries[0].get("model") == MODEL_A
    assert entries[0].get("model_digest") == DIGEST_A
    assert entries[0].get("proposal_id") == "sql_injection@app.py"
    assert entries[0].get("bench") == "vanguard"


def test_second_entry_gets_next_id(log):
    _begin(log, problem=GROUP, change="first", rationale="r",
           predicted="p")
    second = _begin(log, problem=GROUP, change="second",
                    rationale="r", predicted="p")
    assert second.get("id") == "SIM-0002"


def test_problem_group_format():
    assert sim.problem_group("fix", "sql_injection") == \
        "fix/sql_injection"
    assert sim.problem_group("", "") == "?/?"


def test_new_entry_id_skips_gaps():
    assert sim.new_entry_id([]) == "SIM-0001"
    assert sim.new_entry_id([{"id": "SIM-0007"}]) == "SIM-0008"
    assert sim.new_entry_id([{"id": "garbage"}, {"id": "SIM-0003"}]) \
        == "SIM-0004"


# --- append-only + predicted fixed ---------------------------------------
def test_record_outcome_appends_and_keeps_prediction(log):
    _begin(log, problem=GROUP, change="parameterize the query",
           rationale="r", predicted="finding no longer triggers")
    before = open(log, encoding="utf-8").read()
    assert sim.record_outcome("SIM-0001",
                              "fix committed abc1234; finding re-validated absent",
                              "kept", path=log) is True
    after = open(log, encoding="utf-8").read()
    assert after.startswith(before)
    assert "finding no longer triggers" in after
    assert "fix committed abc1234" in after
    entries = sim.read_entries(log)
    assert entries[0].get("observed") == \
        "fix committed abc1234; finding re-validated absent"
    assert entries[0].get("status") == "kept"


def test_record_outcome_unknown_id_and_bad_status(log):
    _begin(log, problem=GROUP, change="c", rationale="r",
           predicted="p")
    assert sim.record_outcome("SIM-9999", "x", "kept",
                              path=log) is False
    assert sim.record_outcome("SIM-0001", "x", "bogus",
                              path=log) is False
    assert sim.record_outcome("", "x", "kept", path=log) is False


def test_read_entries_missing_file_is_empty(tmp_path):
    assert sim.read_entries(str(tmp_path / "nope.md")) == []


# --- failed retention + failed-first order --------------------------------
def test_failed_attempts_kept_and_read_failed_first(log):
    _begin(log, problem=GROUP, change="escape the input",
           rationale="r1", predicted="p1",
           proposal_id="sql_injection@app.py")
    _begin(log, problem=GROUP, change="parameterize the query",
           rationale="r2", predicted="p2",
           proposal_id="sql_injection@app.py")
    assert sim.record_outcome("SIM-0001", "patch did not resolve",
                              "reverted", path=log) is True
    assert sim.record_outcome("SIM-0002", "fix committed",
                              "kept", path=log) is True
    entries = sim.read_entries(log)
    assert len(entries) == 2
    assert entries[0].get("status") == "reverted"
    group = sim.entries_for_group(entries, GROUP)
    assert group[0].get("id") == "SIM-0001"  # failed first
    assert group[1].get("id") == "SIM-0002"


def test_read_group_blocks_reverted_proposal(log):
    _begin(log, problem=GROUP, change="escape the input",
           rationale="r", predicted="p", model=MODEL_A,
           model_digest=DIGEST_A,
           proposal_id="sql_injection@app.py")
    sim.record_outcome("SIM-0001", "patch did not resolve",
                       "reverted", path=log)
    read = sim.read_group(GROUP, model=MODEL_A,
                          model_digest=DIGEST_A, path=log)
    assert read["blocked_proposal_ids"] == ["sql_injection@app.py"]
    assert len(read["failed"]) == 1


def test_read_group_kept_proposal_not_blocked(log):
    _begin(log, problem=GROUP, change="parameterize",
           rationale="r", predicted="p", model=MODEL_A,
           proposal_id="sql_injection@app.py")
    sim.record_outcome("SIM-0001", "fix committed", "kept",
                       path=log)
    read = sim.read_group(GROUP, model=MODEL_A, path=log)
    assert read["blocked_proposal_ids"] == []


def test_read_group_cross_model_revert_does_not_block(log):
    # Reverted under model A must not block a run under model B.
    _begin(log, problem=GROUP, change="escape the input",
           rationale="r", predicted="p", model=MODEL_A,
           model_digest=DIGEST_A,
           proposal_id="sql_injection@app.py")
    sim.record_outcome("SIM-0001", "patch did not resolve",
                       "reverted", path=log)
    read = sim.read_group(GROUP, model=MODEL_B,
                          model_digest=DIGEST_B, path=log)
    assert read["blocked_proposal_ids"] == []
    assert read["entries"] == []


def test_find_by_proposal_id_returns_latest(log):
    _begin(log, problem=GROUP, change="first", rationale="r",
           predicted="p", proposal_id="sql_injection@app.py")
    _begin(log, problem=GROUP, change="second", rationale="r",
           predicted="p", proposal_id="sql_injection@app.py")
    found = sim.find_by_proposal_id(sim.read_entries(log),
                                    "sql_injection@app.py")
    assert found is not None
    assert found["id"] == "SIM-0002"
    assert sim.find_by_proposal_id(sim.read_entries(log),
                                   "nope") is None
    assert sim.find_by_proposal_id(sim.read_entries(log), "") is None


# --- prompt_hash (Teji's Dec 1 decision) ----------------------------------
def test_prompt_hash_carried_on_prompt_change_attempt(log):
    entry = _begin(log, problem="prompt/grounding",
                   change="add 'ask when info is missing' rule",
                   rationale="evals showed invented numbers",
                   predicted="eval pass rate rises",
                   prompt_hash="sha256:deadbeef")
    assert entry.get("prompt_hash") == "sha256:deadbeef"
    entries = sim.read_entries(log)
    assert entries[0].get("prompt_hash") == "sha256:deadbeef"


def test_prompt_hash_empty_unless_prompt_change(log):
    entry = _begin(log, problem=GROUP, change="parameterize",
                   rationale="r", predicted="p")
    assert entry.get("prompt_hash") == ""
    assert sim.read_entries(log)[0].get("prompt_hash") == ""


def test_make_entry_prompt_hash_defaults_empty():
    entry = sim.make_entry("fix/x", "c", "r", "p")
    assert entry["prompt_hash"] == ""


# --- lock behavior ---------------------------------------------------------
def test_lock_second_acquire_times_out_then_succeeds_after_release(
        tmp_path):
    lock_path = str(tmp_path / "SIM.md.lock")
    lock = sim._FileLock(lock_path)
    assert lock.acquire(timeout=2) is True
    second = sim._FileLock(lock_path)
    started = time.monotonic()
    assert second.acquire(timeout=0.5) is False
    assert time.monotonic() - started < 5
    lock.release()
    assert second.acquire(timeout=2) is True
    second.release()


def test_concurrent_begins_get_distinct_ids(log):
    ids = []

    def _run():
        entry = _begin(log, problem=GROUP, change="c",
                       rationale="r", predicted="p")
        if entry is not None:
            ids.append(entry["id"])

    threads = [threading.Thread(target=_run) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ids) == 5
    assert len(set(ids)) == 5
    assert len(sim.read_entries(log)) == 5


# --- never raises ------------------------------------------------------------
def test_begin_attempt_unwritable_path_returns_none():
    assert sim.begin_attempt("fix/x", "c", "r", "p",
                             path="/proc/1/definitely-not-here/SIM.md") \
        is None


def test_record_outcome_unwritable_path_returns_false():
    assert sim.record_outcome("SIM-0001", "x", "kept",
                              path="/proc/1/definitely-not-here/SIM.md") \
        is False


def test_read_group_unreadable_path_is_empty():
    read = sim.read_group(GROUP, path="/proc/1/nope/SIM.md")
    assert read["entries"] == []
    assert read["blocked_proposal_ids"] == []


def test_begin_attempt_newlines_in_fields_cannot_break_parse(log):
    entry = _begin(log, problem=GROUP,
                   change="line one\nline two\n## SIM-9999 — fake",
                   rationale="r", predicted="p")
    assert entry is not None
    entries = sim.read_entries(log)
    # The embedded "## SIM-9999" heading text must NOT parse as a
    # second entry — newlines collapse to spaces in _clean().
    assert len(entries) == 1
    assert entries[0]["id"] == "SIM-0001"
