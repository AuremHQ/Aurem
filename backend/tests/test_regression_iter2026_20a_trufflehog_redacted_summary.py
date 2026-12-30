"""Regression: CI trufflehog gate must NAME a verified finding without leaking it.

Bug (main f8d398c): the "Secret scan" job fails with `verified=1` but the
log carries no detector, file or line. The raw JSONL is only an artifact,
so nobody can tell WHICH credential to rotate. The summary below prints the
location of every VERIFIED finding and never the credential material.
"""
import json
import subprocess
import sys
from pathlib import Path

from scripts.ci_trufflehog_summary import summarize, summarize_unverified

SECRET = "AKIAZZZZZZZZZZZZZZZZ"  # synthetic marker, not a real credential


def _row(verified=True, detector="AWS", file="backend/app.py", line=12, **extra):
    row = {
        "DetectorName": detector,
        "Verified": verified,
        "Raw": SECRET,
        "RawV2": SECRET + "/shh",
        "Redacted": SECRET[:6] + "***",
        "ExtraData": {"account": "123456789012"},
        "SourceMetadata": {"Data": {"Filesystem": {"file": file, "line": line}}},
    }
    row.update(extra)
    return row


def test_verified_finding_prints_detector_file_line():
    out = summarize([_row()])
    assert any("AWS" in l and "backend/app.py" in l and "12" in l for l in out)


def test_never_prints_credential_material():
    blob = "\n".join(summarize([_row()]))
    for leaked in (SECRET, "shh", "AKIAZZ", "123456789012"):
        assert leaked not in blob


def test_unverified_findings_are_counted_not_listed():
    out = summarize([_row(verified=False, file="docs/x.py"), _row()])
    blob = "\n".join(out)
    assert "docs/x.py" not in blob
    assert "unverified=1" in blob and "verified=1" in blob


def test_empty_input_reports_zero():
    assert "verified=0" in "\n".join(summarize([]))


def test_missing_source_metadata_does_not_crash():
    out = summarize([{"DetectorName": "Foo", "Verified": True}])
    assert any("Foo" in l and "unknown" in l for l in out)


def test_non_dict_rows_are_ignored():
    out = summarize([None, 5, "x", _row()])
    assert "verified=1" in "\n".join(out)


def test_path_cannot_inject_workflow_commands_or_newlines():
    evil = "a.py\n::error::pwned\n::add-mask::x"
    for l in summarize([_row(file=evil)]):
        assert "\n" not in l and "\r" not in l
        assert not l.lstrip().startswith("::")


def test_unicode_path_and_huge_line_number():
    out = summarize([_row(file="backend/\u00fcber.py", line=10**12)])
    assert any("\u00fcber" in l for l in out)


def test_listing_is_capped_but_counts_stay_exact():
    rows = [_row(file=f"f{i}.py", line=i) for i in range(500)]
    out = summarize(rows)
    assert len(out) < 80
    assert "verified=500" in "\n".join(out)


def test_cli_reads_jsonl_and_exits_clean_on_bad_lines(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(_row()) + "\nnot json\n\n")
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run(
        [sys.executable, "-I", str(root / "scripts" / "ci_trufflehog_summary.py"), str(p)],
        capture_output=True, text=True, cwd=root, check=False,
    )
    assert r.returncode == 0
    assert "verified=1" in r.stdout and SECRET not in r.stdout + r.stderr


def test_cli_missing_file_is_not_a_crash(tmp_path):
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run(
        [sys.executable, "-I", str(root / "scripts" / "ci_trufflehog_summary.py"), str(tmp_path / "none")],
        capture_output=True, text=True, cwd=root, check=False,
    )
    assert r.returncode == 0 and "verified=0" in r.stdout


# --- Root cause found via the redacted summary (PR #464 CI log) -----------
# The only VERIFIED finding was detector=Github file=.git/config line=12: the
# CI checkout's own ephemeral GITHUB_TOKEN, persisted into .git/config by
# actions/checkout and then "verified" live by trufflehog `filesystem .`.
# It is not a repo secret. The scan job must not persist that credential.

def _secret_scan_job():
    import yaml

    wf = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
    jobs = yaml.safe_load(wf.read_text(encoding="utf-8"))["jobs"]
    return next(j for j in jobs.values() if "trufflehog" in str(j.get("name", "")).lower())


def test_secret_scan_checkout_does_not_persist_github_token():
    steps = _secret_scan_job()["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"].get("persist-credentials") is False
    assert checkout["with"].get("fetch-depth") == 0  # full-history scan kept


def test_secret_scan_job_needs_no_git_credentials_after_checkout():
    steps = _secret_scan_job()["steps"]
    for s in steps:
        cmd = str(s.get("run", ""))
        assert "git push" not in cmd and "git fetch" not in cmd and "gh api" not in cmd


def test_no_dangling_gitlinks_without_gitmodules():
    """actions/checkout with persist-credentials:false runs `git submodule foreach`,
    which dies (exit 128) on a tracked gitlink that has no .gitmodules url."""
    root = Path(__file__).resolve().parents[2]
    out = subprocess.run(
        ["git", "ls-files", "-s"], capture_output=True, text=True, cwd=root, check=True
    ).stdout
    gitlinks = [ln.split("\t", 1)[1] for ln in out.splitlines() if ln.startswith("160000")]
    assert gitlinks == [] or (root / ".gitmodules").exists(), gitlinks


# --- Follow-up: also locate UNVERIFIED findings (location only) ------------
def test_unverified_listing_shows_location_not_material():
    rows = [_row(verified=False, detector="Generic", file="backend/x.py", line=7), _row()]
    out = "\n".join(summarize_unverified(rows))
    assert "Generic" in out and "backend/x.py" in out and "7" in out
    assert "AWS" not in out  # verified rows are not repeated here
    for leaked in (SECRET, "shh", "AKIAZZ", "123456789012"):
        assert leaked not in out


def test_unverified_listing_empty_and_garbage_safe():
    assert "unverified=0" in "\n".join(summarize_unverified([]))
    assert "unverified=0" in "\n".join(summarize_unverified([None, 3, "x"]))


def test_unverified_listing_is_injection_safe_and_capped():
    evil = "a.py\n::error::pwned"
    for line in summarize_unverified([_row(verified=False, file=evil)]):
        assert "\n" not in line and not line.lstrip().startswith("::")
    rows = [_row(verified=False, file=f"f{i}.py", line=i) for i in range(300)]
    out = summarize_unverified(rows)
    assert len(out) < 80 and "unverified=300" in "\n".join(out)


def test_cli_flag_prints_unverified_locations(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps(_row(verified=False, file="backend/y.py", line=3)) + "\n")
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run(
        [sys.executable, "-I", str(root / "scripts" / "ci_trufflehog_summary.py"), str(p), "--unverified"],
        capture_output=True, text=True, cwd=root, check=False,
    )
    assert r.returncode == 0 and "backend/y.py" in r.stdout and SECRET not in r.stdout + r.stderr
