"""T1 red-first tests for tools/ci/ratchet.py (ratchet gate)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ratchet

SCRIPT = Path(__file__).resolve().parents[1] / "ratchet.py"


def _base(tmp_path, name="x", count=5):
    ratchet.write_baseline(name, count, tmp_path, owner="teji",
                           burn_down_by="2999-01-01")


def test_equal_to_baseline_passes(tmp_path):
    _base(tmp_path)
    ok, _ = ratchet.check_count("x", 5, tmp_path)
    assert ok


def test_below_baseline_fails_until_script_lowers_it(tmp_path):
    _base(tmp_path)
    ok, msg = ratchet.check_count("x", 3, tmp_path)
    assert not ok and "--write" in msg
    ratchet.write_baseline("x", 3, tmp_path)
    ok, _ = ratchet.check_count("x", 3, tmp_path)
    assert ok


def test_above_baseline_fails(tmp_path):
    _base(tmp_path)
    ok, msg = ratchet.check_count("x", 6, tmp_path)
    assert not ok and "6" in msg and "5" in msg


@pytest.mark.parametrize("bad", ["", "abc", "-1", "1.5"])
def test_bad_baseline_content_fails_closed(tmp_path, bad):
    (tmp_path / "x.txt").write_text(bad)
    ok, _ = ratchet.check_count("x", 0, tmp_path)
    assert not ok


def test_missing_baseline_fails_closed(tmp_path):
    ok, msg = ratchet.check_count("nope", 0, tmp_path)
    assert not ok and "missing" in msg.lower()


@pytest.mark.parametrize("name", ["../x", "a/b", "", ".hidden", "a b"])
def test_baseline_name_traversal_rejected(tmp_path, name):
    with pytest.raises(ValueError):
        ratchet.check_count(name, 0, tmp_path)


def test_count_lines_matching():
    out = "a.py:1:1: F401 x\nb.py:2:2: E741 y\nFound 2 errors.\n"
    assert ratchet.count_ruff(out) == 2
    assert ratchet.count_ruff("") == 0
    assert ratchet.count_ruff("All checks passed!\n") == 0


def test_count_mypy_only_error_lines():
    out = "a.py:1: error: bad  [x]\na.py:1: note: see\nFound 1 error in 1 file\n"
    assert ratchet.count_mypy(out) == 1


def test_count_bandit_json():
    data = json.dumps({"results": [{"test_id": "B1"}, {"test_id": "B2"}]})
    assert ratchet.count_bandit(data) == 2
    assert ratchet.count_bandit(json.dumps({"results": []})) == 0
    with pytest.raises(ValueError):
        ratchet.count_bandit("not json")


def test_audit_new_ids_fail_known_ids_pass(tmp_path):
    (tmp_path / "pip-audit-known.txt").write_text("# known\nPYSEC-1\nPYSEC-2\n")
    audit = json.dumps({"dependencies": [
        {"name": "p", "version": "1", "vulns": [{"id": "PYSEC-1"}]}]})
    ok, _ = ratchet.check_audit(audit, tmp_path)
    assert ok
    audit2 = json.dumps({"dependencies": [
        {"name": "p", "version": "1", "vulns": [{"id": "PYSEC-9"}]}]})
    ok2, msg = ratchet.check_audit(audit2, tmp_path)
    assert not ok2 and "PYSEC-9" in msg


def test_audit_malformed_input_fails_closed(tmp_path):
    (tmp_path / "pip-audit-known.txt").write_text("")
    ok, _ = ratchet.check_audit("garbage", tmp_path)
    assert not ok


def test_cli_exit_codes(tmp_path):
    _base(tmp_path, count=1)
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "count", "x", "2",
                        "--dir", str(tmp_path)], capture_output=True, text=True, check=False)
    assert r.returncode == 1
    r = subprocess.run([sys.executable, "-I", str(SCRIPT), "count", "x", "1",
                        "--dir", str(tmp_path)], capture_output=True, text=True, check=False)
    assert r.returncode == 0


@pytest.mark.parametrize("line,expected", [
    ("54 failed, 1753 passed, 75 skipped, 8 warnings, 1879 errors in 86.43s (0:01:26)", 1933),
    ("3 passed in 0.1s", 0),
    ("1 failed, 2 passed in 1s", 1),
    ("2 errors in 1s", 2),
    ("1 error in 1s", 1),
])
def test_count_pytest_failed_plus_errors(line, expected):
    assert ratchet.count_pytest("noise\n" + line + "\n") == expected


def test_count_pytest_no_summary_line_fails_closed():
    with pytest.raises(ValueError):
        ratchet.count_pytest("collected nothing, crashed")


def test_write_refuses_increase(tmp_path):
    _base(tmp_path)
    with pytest.raises(ValueError):
        ratchet.write_baseline("x", 6, tmp_path)
    assert ratchet.check_count("x", 5, tmp_path)[0]


def test_write_initial_needs_owner_and_burn_down(tmp_path):
    with pytest.raises(ValueError):
        ratchet.write_baseline("x", 5, tmp_path)
    with pytest.raises(ValueError):
        ratchet.write_baseline("x", 5, tmp_path, owner="teji",
                               burn_down_by="not-a-date")


def test_legacy_plain_int_baseline_fails_closed(tmp_path):
    (tmp_path / "x.txt").write_text("5\n")
    ok, msg = ratchet.check_count("x", 5, tmp_path)
    assert not ok and "burn_down_by" in msg


def test_expired_burn_down_fails(tmp_path):
    ratchet.write_baseline("x", 5, tmp_path, owner="teji",
                           burn_down_by="2020-01-01")
    ok, msg = ratchet.check_count("x", 5, tmp_path)
    assert not ok and "burn" in msg.lower()
    # zero findings never expires
    ratchet.write_baseline("x", 0, tmp_path)
    assert ratchet.check_count("x", 0, tmp_path)[0]


def test_cli_write_lowers_and_refuses_raise(tmp_path):
    base = [sys.executable, "-I", str(SCRIPT), "count", "x"]
    r = subprocess.run(base + ["5", "--dir", str(tmp_path), "--write",
                               "--owner", "teji", "--burn-down-by", "2999-01-01"],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run(base + ["6", "--dir", str(tmp_path), "--write"],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 1
    r = subprocess.run(base + ["4", "--dir", str(tmp_path)],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 1  # decrease not yet written = FAIL
    r = subprocess.run(base + ["4", "--dir", str(tmp_path), "--write"],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    r = subprocess.run(base + ["4", "--dir", str(tmp_path)],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0
