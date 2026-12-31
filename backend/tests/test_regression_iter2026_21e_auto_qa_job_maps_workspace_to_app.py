"""Iter 2026-21e — the Auto-QA job must map the workspace to /app.

Seen on PR #498 (touches loop_engine.py, so Auto-QA scopes
`full_loop_lifecycle`): "FAIL full_loop_lifecycle/suite: 2 errors in 0.25s".
Reproduced locally without /app: both suite files read
Path("/app/backend/...").read_text() at import, so pytest dies at
collection with FileNotFoundError. The `invariants` job maps the workspace
to /app (Iter 349); the `auto-qa-agent` job never did.

The scenario suites listed in qa_matrix.BACKEND_SCENARIOS run in that job,
so every one that hardcodes /app must find /app there.
"""
import os
import pathlib
import re
import subprocess

import yaml

from services import qa_matrix

ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "quality-gate.yml"
TESTS = pathlib.Path(__file__).resolve().parent
MAP_RE = re.compile(r'ln\s+-sfn\s+"?\$GITHUB_WORKSPACE"?\s+/app\b')


def _job_steps(job_id: str) -> list:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"][job_id]["steps"]


def _suite_source(rel: str) -> str:
    return (TESTS.parent / rel).read_text(encoding="utf-8")


def _map_step_index(steps: list):
    for i, st in enumerate(steps):
        if MAP_RE.search(st.get("run") or ""):
            return i
    return None


def _qa_run_index(steps: list):
    for i, st in enumerate(steps):
        if "services.qa_matrix" in (st.get("run") or ""):
            return i
    return None


def _suites_needing_app() -> list:
    out = []
    for files in qa_matrix.BACKEND_SCENARIOS.values():
        for rel in files:
            if "/app/" in _suite_source(rel) and rel not in out:
                out.append(rel)
    return out


def test_some_scenario_suites_really_hardcode_app():
    """Guards the guard: if no suite needs /app any more this file is moot."""
    assert "tests/test_iter332_ship_gate_skip.py" in _suites_needing_app()


def test_auto_qa_job_maps_workspace_to_app_before_running_the_scenarios():
    steps = _job_steps("auto-qa-agent")
    mapped, ran = _map_step_index(steps), _qa_run_index(steps)
    assert ran is not None, "Auto-QA job no longer runs services.qa_matrix"
    assert mapped is not None, "Auto-QA job never maps the workspace to /app"
    assert mapped < ran, "the /app mapping must come before the scenarios run"


def test_the_mapping_step_really_links_the_workspace(tmp_path):
    """Run the workflow's own command (sudo and the /app target swapped for
    temp paths) and check /app would resolve to the workspace."""
    steps = _job_steps("auto-qa-agent")
    cmd = steps[_map_step_index(steps)]["run"]
    ws, target = tmp_path / "ws", tmp_path / "app"
    (ws / "backend").mkdir(parents=True)
    (ws / "backend" / "marker.txt").write_text("x")
    script = MAP_RE.sub(f'ln -sfn "$GITHUB_WORKSPACE" {target}', cmd)
    done = subprocess.run(["bash", "-eo", "pipefail", "-c", script.replace("sudo ", "")],
                          env={**os.environ, "GITHUB_WORKSPACE": str(ws)},
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert (target / "backend" / "marker.txt").read_text() == "x"
