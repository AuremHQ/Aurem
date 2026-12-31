"""Regression: the CI "Run tests" step must defer the verdict to the baseline lock.

Root cause of "Wait for MUST CI jobs" failing on every main run: GitHub runs a
`run:` block under `bash -e -o pipefail`. `python -m pytest ... | tee` therefore
aborted the step right at the pipeline whenever pytest had ANY failure, so the
`PYTEST_EXIT=${PIPESTATUS[0]}` / `exit 0` lines (documented as "job verdict
deferred to the baseline lock step") were never reached. "Backend — pytest"
went red even when the baseline lock PASSED, and the deploy gate (which treats
Backend — pytest as MUST) blocked.

The test runs the step's real shell script, exactly as Actions does, with a
stand-in `python` that fails like pytest does.
"""
import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _run_tests_script() -> str:
    doc = yaml.safe_load(CI.read_text())
    for job in doc["jobs"].values():
        if job.get("name") == "Backend — pytest":
            for step in job["steps"]:
                if step.get("name") == "Run tests":
                    return step["run"]
    pytest.fail("Backend — pytest / Run tests step not found in ci.yml")


def _exec(tmp_path, pytest_exit: int):
    script = _run_tests_script().replace("/tmp/", f"{tmp_path}/")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    py = fake_bin / "python"
    py.write_text(f"#!/bin/sh\necho '3 failed, 10 passed in 1.0s'\nexit {pytest_exit}\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    work = tmp_path / "backend"
    work.mkdir()
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    # Exactly what the Actions runner uses for a default `run:` block.
    return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                          cwd=work, env=env, capture_output=True, text=True, timeout=60, check=False)


def _artifact(tmp_path, name: str) -> str:
    """What the step left behind (the files the later guard steps consume)."""
    return (tmp_path / name).read_text().strip()


def test_step_succeeds_when_pytest_has_failures_and_records_the_real_exit_code(tmp_path):
    r = _exec(tmp_path, pytest_exit=1)
    assert r.returncode == 0, r.stdout[-400:] + r.stderr[-400:]
    assert _artifact(tmp_path, "pytest_exit_code.txt") == "1"
    assert "3 failed, 10 passed" in _artifact(tmp_path, "pytest_output.txt")


def test_step_records_zero_when_pytest_is_clean(tmp_path):
    r = _exec(tmp_path, pytest_exit=0)
    assert r.returncode == 0
    assert _artifact(tmp_path, "pytest_exit_code.txt") == "0"


def test_a_pytest_crash_exit_code_is_still_recorded_not_swallowed(tmp_path):
    r = _exec(tmp_path, pytest_exit=2)
    assert r.returncode == 0
    assert _artifact(tmp_path, "pytest_exit_code.txt") == "2"


def _backend_steps() -> list:
    doc = yaml.safe_load(CI.read_text())
    return next(j for j in doc["jobs"].values() if j.get("name") == "Backend — pytest")["steps"]


def test_the_baseline_lock_step_is_still_the_job_exit_gate():
    steps = _backend_steps()
    lock = [s for s in steps if "Regression baseline lock" in (s.get("name") or "")]
    assert lock and str(lock[0].get("if", "")).strip() == "always()"
    assert "ci_check_regression_baseline.py /tmp/pytest_output.txt" in lock[0]["run"]
