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

from scripts.ci_trufflehog_summary import summarize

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
