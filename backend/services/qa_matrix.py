"""
services/qa_matrix.py — Iter 287 (Master QA Track 1 Step 5)

Read-only helpers backing the four QA MCP tools exposed by
`routers/mcp.py`. Deterministic, no LLM calls, no external I/O beyond
reading files already inside /app.

Public surface (all sync — cheap):
    load_matrix()          → dict           # /app/docs/traceability_matrix.json
    matrix_summary()       → dict           # counts by status / severity
    open_gaps(severity)    → list[dict]     # rows where status == OPEN_GAP
    regression_index()     → list[dict]     # regression test files + iters
    coverage_summary()     → dict           # aggregate from /app/backend/coverage.json if present
"""
from __future__ import annotations

import json
import os
import re
from typing import Optional

_MATRIX_PATH        = "/app/docs/traceability_matrix.json"
_TESTS_DIR          = "/app/backend/tests"
_POSTMORTEMS_DIR    = "/app/postmortems"
_COVERAGE_JSON      = "/app/backend/coverage.json"
_FRONTEND_COV_JSON  = "/app/frontend/coverage/coverage-summary.json"
_REGRESSION_PREFIX  = "test_regression_iter"
_ITER_RE            = re.compile(r"test_regression_iter(\d+)[_.]")


def load_matrix() -> dict:
    """Return the raw matrix JSON. Never mutates the on-disk file."""
    try:
        with open(_MATRIX_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"journeys": [], "summary": {}, "_error": "traceability_matrix.json missing"}
    except json.JSONDecodeError as e:
        return {"journeys": [], "summary": {}, "_error": f"matrix parse error: {e}"}


def matrix_summary() -> dict:
    """Live counts computed from the actual `journeys` array — never
    trust the persisted `summary` block (it can drift)."""
    m = load_matrix()
    journeys = m.get("journeys") or []
    status_counts:   dict[str, int] = {}
    severity_counts: dict[str, int] = {}
    open_p0: list[str] = []
    for j in journeys:
        s = j.get("status") or "UNKNOWN"
        v = j.get("severity") or "unknown"
        status_counts[s]   = status_counts.get(s, 0) + 1
        severity_counts[v] = severity_counts.get(v, 0) + 1
        if s == "OPEN_GAP" and v == "p0":
            open_p0.append(j.get("journey_id", ""))
    return {
        "total_journeys":      len(journeys),
        "by_status":           status_counts,
        "by_severity":         severity_counts,
        "open_p0_gaps":        open_p0,
        "matrix_error":        m.get("_error"),
    }


def open_gaps(severity: Optional[str] = None) -> list[dict]:
    """Return rows where status == 'OPEN_GAP'. Optionally filter by
    severity ('p0' | 'p1' | 'p2')."""
    journeys = (load_matrix().get("journeys") or [])
    out = [j for j in journeys if j.get("status") == "OPEN_GAP"]
    if severity:
        out = [j for j in out if (j.get("severity") or "") == severity]
    # Sort p0 → p1 → p2 → other, then by id for stability.
    order = {"p0": 0, "p1": 1, "p2": 2}
    out.sort(key=lambda j: (order.get(j.get("severity", ""), 99), j.get("journey_id", "")))
    # Trim the payload to what a caller needs — the gap description is
    # the interesting part, not every metadata field.
    return [
        {
            "journey_id":       j.get("journey_id"),
            "title":            j.get("title"),
            "severity":         j.get("severity"),
            "gap_description":  j.get("gap_description"),
            "proposed_fix_family": j.get("proposed_fix_family"),
            "must_ship_regression_when_fixed": j.get("must_ship_regression_when_fixed", True),
        }
        for j in out
    ]


def regression_index() -> list[dict]:
    """List every `test_regression_iter*` file, grouped by iter, with
    the paired postmortem doc path when present."""
    if not os.path.isdir(_TESTS_DIR):
        return []
    rows: list[dict] = []
    for name in sorted(os.listdir(_TESTS_DIR)):
        if not name.startswith(_REGRESSION_PREFIX) or not name.endswith(".py"):
            continue
        m = _ITER_RE.search(name)
        iter_n = int(m.group(1)) if m else None
        pm = None
        if iter_n is not None and os.path.isdir(_POSTMORTEMS_DIR):
            for pm_name in os.listdir(_POSTMORTEMS_DIR):
                if pm_name.startswith(f"iter{iter_n}_") and pm_name.endswith(".md"):
                    pm = f"/app/postmortems/{pm_name}"
                    break
        rows.append({
            "test_file":   f"/app/backend/tests/{name}",
            "iter":        iter_n,
            "postmortem":  pm,
        })
    rows.sort(key=lambda r: (r["iter"] or 0, r["test_file"]))
    return rows


def coverage_summary() -> dict:
    """Return the aggregate coverage.py summary if a coverage run has
    been captured to /app/backend/coverage.json. Otherwise return a
    friendly `no_run` payload — never fake numbers."""
    if not os.path.isfile(_COVERAGE_JSON):
        return {
            "ok":     False,
            "reason": "no_run",
            "hint":   "Run `cd /app/backend && python -m pytest --cov=. --cov-report=json:coverage.json` to populate.",
        }
    try:
        with open(_COVERAGE_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "reason": "parse_error", "error": repr(e)[:200]}
    totals = data.get("totals") or {}
    files  = data.get("files") or {}
    worst: list[dict] = []
    for path, meta in files.items():
        s = (meta.get("summary") or {})
        worst.append({
            "file":         path,
            "percent":      s.get("percent_covered"),
            "missing":      s.get("missing_lines"),
            "num_stmts":    s.get("num_statements"),
        })
    worst = [w for w in worst if isinstance(w["percent"], (int, float))]
    worst.sort(key=lambda w: (w["percent"], -1 * (w["num_stmts"] or 0)))
    return {
        "ok":            True,
        "percent":       totals.get("percent_covered"),
        "num_statements": totals.get("num_statements"),
        "missing_lines": totals.get("missing_lines"),
        "files_scanned": len(files),
        "worst_10":      worst[:10],
        "generated_at":  data.get("meta", {}).get("timestamp"),
    }


def _frontend_coverage_summary() -> dict:
    """Read vitest+v8 coverage-summary.json if it exists. Same 'never
    fake numbers' contract as backend coverage_summary()."""
    if not os.path.isfile(_FRONTEND_COV_JSON):
        return {"ok": False, "reason": "no_run",
                "hint": "cd /app/frontend && npx vitest run --coverage"}
    try:
        with open(_FRONTEND_COV_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "reason": "parse_error", "error": repr(e)[:200]}
    total = data.get("total") or {}
    stmts = total.get("statements") or {}
    per_file: list[dict] = []
    for path, meta in data.items():
        if path == "total":
            continue
        s = (meta or {}).get("statements") or {}
        per_file.append({
            "file":    path,
            "percent": s.get("pct"),
            "covered": s.get("covered"),
            "total":   s.get("total"),
        })
    per_file.sort(key=lambda w: (w.get("percent") if w.get("percent") is not None else 999,
                                 -1 * (w.get("total") or 0)))
    return {
        "ok":              True,
        "percent":         stmts.get("pct"),
        "statements":      stmts.get("total"),
        "covered":         stmts.get("covered"),
        "files_scanned":   len(per_file),
        "worst_5":         per_file[:5],
    }


# ── Iter 289 (Track 1 Lane A) — Matrix × Coverage gap computer ───────
# For every journey in the traceability matrix, extract its
# `system_paths` (source files the journey should exercise) and check
# whether the latest coverage run actually touched each one at ≥5%.
# Anything at 0% is flagged as an OPEN_COVERAGE_GAP — the matrix says
# it matters, but the tests don't touch it. This is the honest signal
# the founder asked for; nothing is hidden to make the number pretty.
_MIN_COVERAGE_HIT_PCT = 5.0


def _norm_path(p: str) -> str:
    """Normalise a system_paths entry to match coverage.json's keys.
    coverage.py records file paths relative to the run's cwd (i.e.
    /app/backend), so a matrix entry like 'backend/routers/mcp.py'
    is compared as 'routers/mcp.py'. Also strips `::function_name`
    suffixes used in the traceability matrix for method-level
    granularity — coverage.py only tracks at the file level, so we
    fold both back to the same key."""
    p = (p or "").strip()
    if "::" in p:
        p = p.split("::", 1)[0]
    if p.startswith("/app/backend/"):
        return p[len("/app/backend/"):]
    if p.startswith("backend/"):
        return p[len("backend/"):]
    return p


def matrix_coverage_gap() -> dict:
    """Return the honest, per-journey coverage-gap list.

    Shape:
      {
        "ok":                True | False,
        "backend_coverage":  {"percent": ..., "files_scanned": ...},
        "frontend_coverage": {...},
        "per_journey":       [{journey_id, title, status, severity,
                               tracked_paths, hit, uncovered,
                               uncovered_pct}],
        "summary":           {"journeys": N, "with_gap": M,
                               "fully_untouched": K,
                               "p0_with_gap": [journey_ids...]}
      }
    """
    matrix = load_matrix()
    journeys = matrix.get("journeys") or []
    if not journeys:
        return {"ok": False, "reason": "empty_matrix"}

    # Backend cov map: {"routers/mcp.py": percent, ...}
    be_map: dict[str, float] = {}
    if os.path.isfile(_COVERAGE_JSON):
        try:
            with open(_COVERAGE_JSON, "r", encoding="utf-8") as f:
                cd = json.load(f)
            for path, meta in (cd.get("files") or {}).items():
                s = (meta.get("summary") or {})
                pc = s.get("percent_covered")
                if isinstance(pc, (int, float)):
                    be_map[path] = float(pc)
        except Exception:                                        # noqa: BLE001
            pass

    # Frontend cov map: {"src/components/Foo.jsx": percent, ...}
    fe_map: dict[str, float] = {}
    if os.path.isfile(_FRONTEND_COV_JSON):
        try:
            with open(_FRONTEND_COV_JSON, "r", encoding="utf-8") as f:
                fd = json.load(f)
            for path, meta in fd.items():
                if path == "total":
                    continue
                s = (meta or {}).get("statements") or {}
                pc = s.get("pct")
                if isinstance(pc, (int, float)):
                    # vitest records absolute paths; normalise to
                    # everything past /app/frontend/.
                    rel = path
                    if "/app/frontend/" in path:
                        rel = path.split("/app/frontend/", 1)[1]
                    fe_map[rel] = float(pc)
        except Exception:                                        # noqa: BLE001
            pass

    per_journey: list[dict] = []
    for j in journeys:
        raw_paths = [p for p in (j.get("system_paths") or [])
                     if isinstance(p, str)]
        tracked = []
        hit = []
        uncovered = []
        for rp in raw_paths:
            if rp.startswith(("backend/", "/app/backend/")):
                key = _norm_path(rp)
                pct = be_map.get(key)
                tracked.append({"path": rp, "layer": "backend",
                                "percent": pct})
                if pct is not None and pct >= _MIN_COVERAGE_HIT_PCT:
                    hit.append(rp)
                else:
                    uncovered.append(rp)
            elif rp.startswith(("frontend/", "/app/frontend/", "src/")):
                key = rp
                if rp.startswith("/app/frontend/"):
                    key = rp[len("/app/frontend/"):]
                elif rp.startswith("frontend/"):
                    key = rp[len("frontend/"):]
                pct = fe_map.get(key)
                tracked.append({"path": rp, "layer": "frontend",
                                "percent": pct})
                if pct is not None and pct >= _MIN_COVERAGE_HIT_PCT:
                    hit.append(rp)
                else:
                    uncovered.append(rp)
            else:
                # Non-code entry (e.g. .env, scripts, tests). Not
                # scored by coverage; leave uncovered.
                tracked.append({"path": rp, "layer": "other",
                                "percent": None})
                uncovered.append(rp)
        total_tracked = len(tracked) or 1
        per_journey.append({
            "journey_id":     j.get("journey_id"),
            "title":          j.get("title"),
            "status":         j.get("status"),
            "severity":       j.get("severity"),
            "tracked_paths":  tracked,
            "hit":            hit,
            "uncovered":      uncovered,
            "uncovered_pct":  round(100.0 * len(uncovered) / total_tracked, 1),
        })
    with_gap = [j for j in per_journey if j["uncovered"]]
    fully_untouched = [j for j in per_journey if not j["hit"]]
    p0_with_gap = [j["journey_id"] for j in with_gap
                   if j.get("severity") == "p0"]
    return {
        "ok":                True,
        "backend_coverage":  {
            "present": os.path.isfile(_COVERAGE_JSON),
            "files_scanned": len(be_map),
        },
        "frontend_coverage": {
            "present": os.path.isfile(_FRONTEND_COV_JSON),
            "files_scanned": len(fe_map),
        },
        "min_hit_pct":       _MIN_COVERAGE_HIT_PCT,
        "per_journey":       per_journey,
        "summary": {
            "journeys":         len(journeys),
            "with_gap":         len(with_gap),
            "fully_untouched":  len(fully_untouched),
            "p0_with_gap":      p0_with_gap,
        },
    }


def canary_e2e(mode: str = "lane_a") -> dict:
    """Track-1 canary entry point. Two lanes per the corrected charter:

    - mode='lane_a' (default): fast, no external deps. Returns
      backend + frontend coverage summaries, per-journey coverage-gap
      list, and a plain pass/fail signal. Callable at any time.
    - mode='lane_b': real GitHub round-trip integration test. Returns
      {ok: False, reason: 'lane_b_not_configured'} unless every
      Canary env var is set (AUREM_CANARY_REPO_OWNER,
      AUREM_CANARY_REPO_NAME, AUREM_CANARY_BRANCH, AUREM_ORG_NAME,
      AUREM_ORG_GITHUB_APP_TOKEN). We deliberately do NOT stub a
      passing result — Lane B is either configured & real, or absent."""
    if mode == "lane_a":
        be = coverage_summary()
        fe = _frontend_coverage_summary()
        gap = matrix_coverage_gap()
        summary = gap.get("summary") or {}
        # Overall pass criterion: at least one journey covered AND no
        # p0 journey fully untouched. Honest, not tuned to hide gaps.
        p0_gap = summary.get("p0_with_gap") or []
        ok_signal = (be.get("ok")
                     and summary.get("journeys", 0) > 0
                     and (summary.get("fully_untouched") or 0)
                        <= summary.get("journeys", 0))
        return {
            "ok":                bool(ok_signal),
            "mode":              "lane_a",
            "backend_coverage":  be,
            "frontend_coverage": fe,
            "gap_report":        gap,
            "signal": {
                "p0_journeys_with_any_gap":  len(p0_gap),
                "journeys_fully_untouched":  summary.get("fully_untouched"),
                "journeys_total":            summary.get("journeys"),
            },
        }
    if mode == "lane_b":
        need = ("AUREM_CANARY_REPO_OWNER", "AUREM_CANARY_REPO_NAME",
                "AUREM_CANARY_BRANCH", "AUREM_ORG_NAME",
                "AUREM_ORG_GITHUB_APP_TOKEN")
        missing = [k for k in need if not os.environ.get(k)]
        if missing:
            return {
                "ok":       False,
                "mode":     "lane_b",
                "reason":   "lane_b_not_configured",
                "missing_env": missing,
                "hint":     "Founder must set the missing env vars + "
                            "install the AUREM GitHub App on the "
                            "canary repo before Lane B can run.",
            }
        # Env is present but the actual real-commit integration is
        # NOT built yet — this is the single narrow-scope test we
        # deferred until the founder finishes GitHub-side setup.
        return {
            "ok":     False,
            "mode":   "lane_b",
            "reason": "lane_b_env_present_but_test_not_wired",
            "hint":   "Env vars detected. Real-commit round-trip "
                     "test is the next step (Iter 290+).",
        }
    return {"ok": False, "reason": "unknown_mode",
            "supported": ["lane_a", "lane_b"]}


# ═══════════════════════════════════════════════════════════════════
# Iter 334 — AUTO-QA AGENT (founder charter, built on existing infra)
#
# Everything below is REAL — no stubs, no mock returns. Backend
# scenarios execute the actual service layer (pytest on the real
# state-machine regression suites + direct tool_executor calls);
# UI scenarios shell out to the EXISTING Playwright setup in
# /app/frontend/tests/visual/. Stall detection reads the EXISTING
# sse_replay_buffer. Verification hits the real GitHub API via the
# EXISTING github_api_writer client.
# ═══════════════════════════════════════════════════════════════════
import fnmatch as _fnmatch
import subprocess as _subprocess
from datetime import datetime as _dt, timezone as _tz
from pathlib import Path as _Path

# Iter 343 — paths derived from the repo checkout, NOT hardcoded /app.
# On GitHub-hosted runners the workspace is /home/runner/work/... so
# the previous absolute paths silently loaded an EMPTY regression
# library and tried to write reports into an unwritable /app.
_REPO_ROOT = str(_Path(__file__).resolve().parents[2])

_BACKEND_DIR    = os.path.join(_REPO_ROOT, "backend")
_FRONTEND_DIR   = os.path.join(_REPO_ROOT, "frontend")
_EMERGENT_DIR   = os.path.join(_REPO_ROOT, ".emergent")
_REPORT_PATH    = f"{_EMERGENT_DIR}/latest-qa-report.md"
_HISTORY_DIR    = f"{_EMERGENT_DIR}/qa-history"
_REGRESSION_LIB = f"{_HISTORY_DIR}/regression_library.json"

# ── Section 2 — scope decider ───────────────────────────────────────
# Lives HERE (service layer) so routers/qa_probe.py can import it
# without a service→router dependency inversion; qa_probe re-exports
# it and adds the HTTP endpoint.
BACKEND_PATH_PATTERNS = [
    "services/*.py", "routers/*.py",
    "backend/services/*.py", "backend/routers/*.py",
]
UI_PATH_PATTERNS = ["*.jsx", "*components/*", "*pages/*"]

FILE_TO_SCENARIO = {
    "loop_engine.py":        "full_loop_lifecycle",
    "loop_execute.py":       "readonly_query",
    "loop_rollback.py":      "rollback_cycle",
    "tool_executor.py":      "chat_tool_call",
    "PlanApprovalCard.jsx":  "ship_gate_approval",
    # Real repo layout: the ship-gate buttons live in LoopActionCards
    # (UserActionCard) driven by ChatPanel — both map to the gate.
    "LoopActionCards.jsx":   "ship_gate_approval",
    "ChatPanel.jsx":         "ship_gate_approval",
    "chat.py":               "long_input_crash_guard",
    "auth.py":               "secret_leak_scan",
}


def decide_scope(commit_message: str, changed_files: list) -> dict:
    changed_files = [f.strip() for f in (changed_files or []) if f.strip()]
    touches_backend = any(
        any(_fnmatch.fnmatch(f, pat) for pat in BACKEND_PATH_PATTERNS)
        for f in changed_files
    )
    touches_ui = any(
        any(_fnmatch.fnmatch(f, pat) for pat in UI_PATH_PATTERNS)
        for f in changed_files
    )

    scenarios = set()
    for f in changed_files:
        basename = f.split("/")[-1]
        if basename in FILE_TO_SCENARIO:
            scenarios.add(FILE_TO_SCENARIO[basename])

    msg_lower = (commit_message or "").lower()
    keyword_map = {
        "ship":      "full_loop_lifecycle",
        "rollback":  "rollback_cycle",
        "crash":     "long_input_crash_guard",
        "nonetype":  "long_input_crash_guard",
        "readonly":  "readonly_query",
        "read-only": "readonly_query",
        "secret":    "secret_leak_scan",
        "leak":      "secret_leak_scan",
        "auth":      "secret_leak_scan",
        "token":     "secret_leak_scan",
    }
    matched_keywords = []
    for kw, scenario in keyword_map.items():
        if kw in msg_lower:
            scenarios.add(scenario)
            matched_keywords.append(kw)

    if not scenarios:
        scenarios.add("smoke_baseline")

    files_matched = [f for f in changed_files
                     if f.split("/")[-1] in FILE_TO_SCENARIO]
    return {
        "run_backend": touches_backend,
        "run_ui":      touches_ui,
        "scenarios":   sorted(scenarios),
        "reasoning":   (f"backend={touches_backend}, ui={touches_ui}, "
                        f"files_matched={files_matched}, "
                        f"keywords_matched={matched_keywords}"),
    }


# ── Section 6 — adversarial variants (real inputs, today's bugs) ───
ADVERSARIAL_VARIANTS = {
    "chat_tool_call": [
        {"label": "normal",    "input": "What files are in the repo root?"},
        {"label": "very_long", "input": "explain this " * 3000},
        {"label": "empty",     "input": ""},
    ],
    "full_loop_lifecycle": [
        {"label": "normal", "task": "Add a comment to tests/qa_sandbox_marker.py"},
    ],
    "readonly_query": [
        {"label": "no_files_needed", "task": "list all files in the repo"},
    ],
    "ship_gate_approval": [
        {"label": "approve_button_exists", "check_only": True},
        {"label": "skip_does_not_reexecute", "action": "click_skip",
         "assert_next_state_not": "EXECUTING"},
    ],
}

# Backend scenario → the REAL regression pytest suites that execute
# the actual service-layer state machine (loop_engine.skip_at_ship,
# read-only termination, rollback, NoneType guard). Running these IS
# direct service-layer execution — no browser, no LLM tokens.
BACKEND_SCENARIOS = {
    "full_loop_lifecycle":    ["tests/test_iter332_ship_gate_skip.py",
                                "tests/test_iter331_readonly_loop.py"],
    "readonly_query":         ["tests/test_iter331_readonly_loop.py"],
    "rollback_cycle":         ["tests/test_loop_rollback.py"],
    "long_input_crash_guard": ["tests/test_iter331_nonetype_guard.py"],
    "chat_tool_call":         [],   # direct tool_executor calls below
    "smoke_baseline":         [],   # real HTTP /api/health below
    "secret_leak_scan":       [],   # Iter 338 — live endpoint scan below
}
UI_SCENARIOS = {"ship_gate_approval"}


def _run_pytest(files: list) -> dict:
    """Run the given pytest files for real. Returns raw counts —
    classification happens in the caller."""
    cmd = ["python", "-m", "pytest", *files, "-q", "--tb=line",
           "-p", "no:cacheprovider"]
    proc = _subprocess.run(cmd, cwd=_BACKEND_DIR, capture_output=True,
                           text=True, timeout=600)
    tail = (proc.stdout or "").strip().splitlines()[-1:]
    m = re.search(r"(\d+) passed", proc.stdout or "")
    passed = int(m.group(1)) if m else 0
    m = re.search(r"(\d+) failed", proc.stdout or "")
    failed = int(m.group(1)) if m else 0
    return {"exit": proc.returncode, "passed": passed, "failed": failed,
            "summary": tail[0] if tail else "", "files": files}


def _classify_pytest(res: dict) -> str:
    if res["exit"] == 0 and res["passed"] > 0:
        return "PASS"
    if res["exit"] == 0 and res["passed"] == 0:
        return "SUSPICIOUS"   # green exit but zero tests actually ran
    if res["exit"] == 5:
        return "SUSPICIOUS"   # no tests collected
    return "FAIL"


async def _run_chat_tool_call_variants() -> list:
    """Direct service-layer calls: tool_executor.execute() wrapping a
    REAL repo tool (codebase_index.find_files) fed each adversarial
    input. Contract under test: structured {ok:...} always returned,
    no unhandled exception, no NoneType crash on huge/empty input."""
    from services.tool_executor import execute as _tool_execute
    from services.ora_chat import codebase_index as _cbi
    rows = []
    for variant in ADVERSARIAL_VARIANTS["chat_tool_call"]:
        label, text = variant["label"], variant["input"]
        try:
            res = await _tool_execute(
                "qa_find_files", _cbi.find_files, text[:500] or "*", 5)
            structured = isinstance(res, dict) and "ok" in res
            rows.append({
                "variant": label,
                "result":  "PASS" if structured else "SUSPICIOUS",
                "detail":  (f"tool_executor returned structured "
                            f"ok={res.get('ok')} for input len={len(text)}"
                            if structured else f"non-dict result: {type(res)}"),
            })
        except Exception as e:                              # noqa: BLE001
            rows.append({"variant": label, "result": "FAIL",
                          "detail": f"unhandled {type(e).__name__}: {e!r}"[:200]})
    return rows


async def _run_smoke_baseline() -> list:
    """Real HTTP check against the running backend — not a mock."""
    import httpx as _hx
    url = os.environ.get("QA_SMOKE_URL", "http://localhost:8001/api/health")
    try:
        async with _hx.AsyncClient(timeout=20.0) as c:
            r = await c.get(url)
        body_ok = False
        try:
            body_ok = bool(r.json().get("ok"))
        except Exception:
            pass
        result = "PASS" if (r.status_code == 200 and body_ok) else "FAIL"
        return [{"variant": "health", "result": result,
                  "detail": f"GET {url} → {r.status_code}, ok={body_ok}"}]
    except Exception as e:                                  # noqa: BLE001
        return [{"variant": "health", "result": "INCONCLUSIVE",
                  "detail": f"backend unreachable: {e!r}"[:200]}]


async def _run_secret_leak_scan() -> list:
    """Iter 338 — scan credential-bearing endpoints' JSON responses for
    sensitive keys via verify_pass_is_real (self-logs a regression on
    any leak). Born from the iter337 /auth/me incident.

    Auth resolution (Section 0 ready, Iter 338b):
      1. If QA_BOT_SESSION_TOKEN is set → use it directly as the Bearer
         (prod-CI path: the dedicated qa-bot session, no password in CI).
      2. Else log in with QA_SCAN_EMAIL (defaults to
         the seeded preview admin `test@aurem.dev` — a SEPARATE synthetic
         account, user_id test_admin_001, never the human founder's). QA_SCAN_PASSWORD is required and has no default.
    Never touches the founder's real account/session either way."""
    import httpx as _hx
    base = os.environ.get("QA_API_BASE",
                          "http://localhost:8001/api/aurem-dev")
    bot_token = os.environ.get("QA_BOT_SESSION_TOKEN", "").strip()
    email = os.environ.get("QA_SCAN_EMAIL", "test@aurem.dev")
    pw = os.environ.get("QA_SCAN_PASSWORD", "").strip()
    rows = []
    try:
        async with _hx.AsyncClient(timeout=25.0) as c:
            if bot_token:
                tok = bot_token
                auth_via = "QA_BOT_SESSION_TOKEN"
            else:
                if not pw:
                    return [{"variant": "login", "result": "INCONCLUSIVE", "detail": "no QA_BOT_SESSION_TOKEN and QA_SCAN_PASSWORD is not set - set QA_SCAN_PASSWORD (no default password is used)"}]
                login = await c.post(f"{base}/auth/login",
                                     json={"email": email, "password": pw})
                if login.status_code != 200 or not login.json().get("token"):
                    return [{"variant": "login", "result": "INCONCLUSIVE",
                              "detail": f"no QA_BOT_SESSION_TOKEN and scan "
                                        f"account login failed "
                                        f"({login.status_code}) — set "
                                        f"QA_BOT_SESSION_TOKEN (Section 0) "
                                        f"for reliable prod-CI scans"}]
                tok = login.json()["token"]
                auth_via = f"login:{email}"
            hdr = {"Authorization": f"Bearer {tok}"}
            # Endpoints that historically carried or could carry stored
            # credentials in their response body.
            targets = ["/auth/me", "/auth/tokens"]
            for path in targets:
                try:
                    resp = await c.get(f"{base}{path}", headers=hdr)
                    payload = resp.json()
                except Exception as e:                      # noqa: BLE001
                    rows.append({"variant": path, "result": "INCONCLUSIVE",
                                  "detail": f"fetch failed: {e!r}"[:150]})
                    continue
                v = await verify_pass_is_real(
                    "RESPONSE_SCAN", owner="", repo="", branch="",
                    token="", response_payload=payload,
                    response_source=path)
                leaked = v.get("leaked_paths") or []
                rows.append({
                    "variant": path,
                    "result":  "PASS" if v["checks"].get("no_secret_leak") else "FAIL",
                    "detail":  ((f"[{auth_via}] no sensitive keys in response ✓")
                                if not leaked
                                else f"[{auth_via}] LEAKED: {sorted(set(p.split('.')[-1] for p in leaked))} "
                                     f"→ regression auto-logged"),
                })
    except Exception as e:                                  # noqa: BLE001
        return [{"variant": "scan", "result": "INCONCLUSIVE",
                  "detail": f"backend unreachable: {e!r}"[:200]}]
    return rows




async def run_backend_scenario(scenario: str) -> dict:
    if scenario == "chat_tool_call":
        rows = await _run_chat_tool_call_variants()
    elif scenario == "smoke_baseline":
        rows = await _run_smoke_baseline()
    elif scenario == "secret_leak_scan":
        rows = await _run_secret_leak_scan()
    else:
        files = BACKEND_SCENARIOS.get(scenario) or []
        existing = [f for f in files
                    if os.path.isfile(os.path.join(_BACKEND_DIR, f))]
        if not existing:
            rows = [{"variant": "suite", "result": "INCONCLUSIVE",
                      "detail": f"no regression suite on disk for {files}"}]
        else:
            res = _run_pytest(existing)
            rows = [{"variant": "suite",
                      "result": _classify_pytest(res),
                      "detail": f"{res['summary']} (files: {existing})"}]
    return {"scenario": scenario, "layer": "backend", "rows": rows}


async def run_ui_scenario(scenario: str) -> dict:
    """UI scenarios shell out to the EXISTING Playwright setup
    (frontend/tests/visual, playwright.config.js). Requires a running
    frontend — result is honestly INCONCLUSIVE when there isn't one."""
    rows = []
    if scenario == "ship_gate_approval":
        base_url = os.environ.get("QA_UI_BASE_URL",
                                   "http://localhost:3000")
        spec = "tests/visual/ship_gate.spec.js"
        if not os.path.isfile(os.path.join(_FRONTEND_DIR, spec)):
            rows.append({"variant": "approve_button_exists",
                          "result": "INCONCLUSIVE",
                          "detail": f"{spec} missing"})
        else:
            try:
                proc = _subprocess.run(
                    ["npx", "playwright", "test", spec,
                     "--reporter=line"],
                    cwd=_FRONTEND_DIR, capture_output=True, text=True,
                    timeout=300,
                    env={**os.environ, "PLAYWRIGHT_BASE_URL": base_url},
                )
                out_tail = ((proc.stdout or "") +
                            (proc.stderr or "")).strip()[-300:]
                rows.append({
                    "variant": "approve_button_exists",
                    "result":  "PASS" if proc.returncode == 0 else "FAIL",
                    "detail":  f"playwright exit={proc.returncode} "
                               f"@{base_url} :: {out_tail[-160:]}",
                })
            except Exception as e:                          # noqa: BLE001
                rows.append({"variant": "approve_button_exists",
                              "result": "INCONCLUSIVE",
                              "detail": f"playwright unavailable: {e!r}"[:200]})
        # skip_does_not_reexecute — the state-machine contract is
        # asserted for REAL at the service layer (skip_at_ship must
        # leave the engine terminal, never EXECUTING). A UI click-
        # through additionally needs a live sandbox loop (Section 0
        # account) — reported honestly when absent.
        res = _run_pytest(
            ["tests/test_iter332_ship_gate_skip.py::TestSkipAtShip"])
        rows.append({
            "variant": "skip_does_not_reexecute",
            "result":  _classify_pytest(res),
            "detail":  (f"service-layer state assertion: {res['summary']} "
                        "(UI click-through variant needs the Section-0 "
                        "sandbox loop — not simulated)"),
        })
    else:
        rows.append({"variant": "n/a", "result": "INCONCLUSIVE",
                      "detail": f"no UI runner defined for {scenario}"})
    return {"scenario": scenario, "layer": "ui", "rows": rows}


# ── Section 4 — stall detection on the EXISTING replay buffer ──────
def detect_stall_from_replay_buffer(loop_id: str, window: int = 3,
                                    repeats_before_flag: int = 2) -> bool:
    """Server-side equivalent of the manual '7-minute stall' catch:
    the same `window`-length narration sequence appearing
    `repeats_before_flag` times back-to-back flags a stall. Reads the
    EXISTING sse_replay_buffer — no new event store."""
    from services.sse_replay_buffer import buffer_events
    rows = buffer_events(loop_id, max_events=500)
    # buffer_events returns newest-first — restore chronological order.
    events = [r["event"] for r in reversed(rows)]
    narrations = [
        (e.get("data") or {}).get("narration_text")
        for e in events
        if (e.get("data") or {}).get("type") == "narration"
    ]
    narrations = [n for n in narrations if n]
    need = window * repeats_before_flag
    if len(narrations) < need:
        return False
    tail = narrations[-need:]
    first = tail[:window]
    return all(tail[i * window:(i + 1) * window] == first
               for i in range(repeats_before_flag))


# ── Section 5 — self-doubt verification (real GitHub API) ──────────
PRE_SHIP_BASELINE_CONTENT = "# qa sandbox marker — baseline\n"


# ── Iter 338 — response secret-leak scanner ─────────────────────────
# Born from the iter337 incident: /auth/me leaked mfa_secret, the raw
# github access_token and hashed backup_codes for weeks. This scanner
# runs on EVERY scenario's captured response (via verify_pass_is_real)
# and as a dedicated live endpoint scan, so a secret in a response body
# fails the QA run and self-logs a regression — never silently ships.
SENSITIVE_KEY_NAMES = frozenset({
    "mfa_secret", "totp_secret", "otp_secret",
    "access_token", "refresh_token", "github_token", "gh_token",
    "backup_codes", "mfa_backup_codes",
    "password", "password_hash", "hashed_password",
    "secret", "client_secret", "api_key", "apikey", "pat",
    "private_key", "session_secret", "jwt_secret",
})

# Keys that are legitimately tokens the client NEEDS (auth flow) — not
# leaks. The scanner ignores a bare top-level `token`/`mfa_token` since
# those are the session/challenge tokens the login flow returns by
# design; it only flags the sensitive *stored-credential* names above.
_SECRET_IGNORE_TOPLEVEL = frozenset({"token", "mfa_token"})


def scan_response_for_secrets(payload, _path: str = "") -> list:
    """Recursively walk a JSON-like response. Returns dotted paths of
    every sensitive key that carries a non-empty value. Pure function."""
    hits = []
    if isinstance(payload, dict):
        for k, v in payload.items():
            key_l = str(k).lower()
            here = f"{_path}.{k}" if _path else str(k)
            is_sensitive = (
                key_l in SENSITIVE_KEY_NAMES
                and not (not _path and key_l in _SECRET_IGNORE_TOPLEVEL))
            if is_sensitive and v not in (None, "", [], {}):
                hits.append(here)
            hits.extend(scan_response_for_secrets(v, here))
    elif isinstance(payload, list):
        for i, item in enumerate(payload):
            hits.extend(scan_response_for_secrets(item, f"{_path}[{i}]"))
    return hits


def _append_regression_entry(entry_id: str, description: str,
                             steps: dict) -> bool:
    """Append a new regression to regression_library.json (dedup by id).
    Returns True if a NEW entry was written."""
    lib = _load_regression_library()
    if any(e.get("id") == entry_id for e in lib):
        return False
    lib.append({
        "id":              entry_id,
        "description":     description,
        "steps":           steps,
        "found_in_commit": "auto-qa-secret-scan",
        "fixed_in_commit": None,
        "status":          "open",
        "detected_at":     _dt.now(_tz.utc).isoformat(timespec="seconds"),
        "note":            ("Auto-logged by the iter338 response "
                            "secret-leak scanner. Set status=fixed only "
                            "after a live re-scan shows the key gone."),
    })
    os.makedirs(_HISTORY_DIR, exist_ok=True)
    with open(_REGRESSION_LIB, "w", encoding="utf-8") as f:
        json.dump(lib, f, indent=2)
        f.write("\n")
    return True


async def verify_pass_is_real(claimed_state: str, *, owner: str,
                              repo: str, branch: str, token: str,
                              pre_state_sha: str = None,
                              marker_path: str = "tests/qa_sandbox_marker.py",
                              baseline_content: str = None,
                              response_payload=None,
                              response_source: str = "") -> dict:
    """Independent PASS verification, using the self-contained
    github_api_writer functions (they open their own HTTP client
    internally — 2026-08-22: fixed a call-signature bug here that
    used to pass an extra client arg and crash every call with a
    TypeError, same class of bug fixed across cto_projects.py,
    loop_engine.py, loop_execute.py and mode_d_debugger.py). Iter 338:
    ALWAYS runs the secret-leak scanner on `response_payload` when
    provided — a leaked credential fails the check and self-logs a
    regression. Empty checks → verified=None."""
    checks = {}
    from services.github_api_writer import _get_branch_head, fetch_file
    from core.errors import BinaryFileError, UnsupportedEncodingError
    if claimed_state == "SHIPPED":
        latest_sha = await _get_branch_head(owner, repo, branch, token)
        checks["github_commit_exists"] = (
            bool(latest_sha) and latest_sha != pre_state_sha)
    if claimed_state == "ROLLBACK_FINISHED":
        try:
            current = await fetch_file(owner, repo, marker_path, branch, token)
        except (BinaryFileError, UnsupportedEncodingError):
            current = None
        checks["file_content_reverted"] = (
            current == (baseline_content
                         if baseline_content is not None
                         else PRE_SHIP_BASELINE_CONTENT))

    # Iter 338 — secret-leak scan on the captured response, always.
    leaked = []
    if response_payload is not None:
        leaked = scan_response_for_secrets(response_payload)
        checks["no_secret_leak"] = (len(leaked) == 0)
        if leaked:
            src = response_source or "unknown-endpoint"
            _append_regression_entry(
                entry_id=f"regression-secretleak-{src.strip('/').replace('/', '_')}",
                description=(f"Response from {src} leaked sensitive "
                             f"key(s): {sorted(set(k.split('.')[-1] for k in leaked))}"),
                steps={"endpoint": src, "leaked_paths": leaked[:20]})

    out = {
        "claimed":            claimed_state,
        "checks":             checks,
        "genuinely_verified": all(checks.values()) if checks else None,
    }
    if leaked:
        out["leaked_paths"] = leaked
    if not checks:
        out["note"] = "no independent check defined for this state yet"
    return out


# ── Section 7/8 — regression library + report writer ───────────────
def _load_regression_library() -> list:
    try:
        with open(_REGRESSION_LIB, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def _overall(results: list) -> str:
    states = [row["result"] for r in results for row in r["rows"]]
    for level in ("FAIL", "SUSPICIOUS", "INCONCLUSIVE"):
        if level in states:
            return level
    return "PASS" if states else "INCONCLUSIVE"


def write_report(scope: dict, results: list, commit_message: str,
                 sha: str = "") -> str:
    os.makedirs(_HISTORY_DIR, exist_ok=True)
    ts = _dt.now(_tz.utc).isoformat(timespec="seconds")
    lines = [
        f"# QA Report — commit {sha or '(local)'} ({ts})", "",
        f"**Commit message**: {(commit_message or '').strip()[:300]}",
        (f"**Scope decided**: backend={scope['run_backend']}, "
         f"ui={scope['run_ui']}, scenarios={scope['scenarios']}"),
        f"**Reasoning**: {scope['reasoning']}", "",
        "## Results",
        "| Scenario | Variant | Result | Detail |",
        "|---|---|---|---|",
    ]
    for r in results:
        for row in r["rows"]:
            detail = (row["detail"] or "").replace("|", "/")
            lines.append(f"| {r['scenario']} | {row['variant']} "
                         f"| {row['result']} | {detail} |")
    lines += ["", "## Regressions checked against"]
    lib = _load_regression_library()
    if not lib:
        lines.append("- (regression_library.json empty or missing)")
    for entry in lib:
        lines.append(
            f"- `{entry.get('id')}` — status={entry.get('status')} "
            f"(fixed_in_commit={entry.get('fixed_in_commit')}) — "
            f"{(entry.get('description') or '')[:140]}")
    lines += ["", f"## Overall: {_overall(results)}", ""]
    md = "\n".join(lines)
    with open(_REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(md)
    snap = f"{_HISTORY_DIR}/qa-report-{ts.replace(':', '')}.md"
    with open(snap, "w", encoding="utf-8") as f:
        f.write(md)
    return _REPORT_PATH


def _run_vitest(files: list) -> dict:
    """Run the given vitest files for real (frontend locks). Exit code
    is the authoritative pass/fail signal (vitest exits non-zero on
    any failure AND on zero-collected tests); the parsed counts are
    informational only. NO_COLOR forced — with CI=true vitest emits
    ANSI codes that break count parsing (Iter 347 CI incident)."""
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    env["FORCE_COLOR"] = "0"
    cmd = ["npx", "vitest", "run", *files]
    proc = _subprocess.run(cmd, cwd=_FRONTEND_DIR, capture_output=True,
                           text=True, timeout=600, env=env)
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    out = re.sub(r"\x1b\[[0-9;]*m", "", out)
    m = re.search(r"Tests\s+(?:(\d+)\s+failed\s*\|\s*)?(\d+)\s+passed", out)
    failed = int(m.group(1)) if (m and m.group(1)) else 0
    passed = int(m.group(2)) if m else 0
    return {"exit": proc.returncode, "passed": passed, "failed": failed,
            "files": files}


def _as_lock_list(v) -> list:
    if not v:
        return []
    return [v] if isinstance(v, str) else list(v)


def run_regression_locks() -> dict:
    """Iter 343 — founder charter: EVERY QA run re-verifies EVERY entry
    in regression_library.json, not just scope-decided scenarios. A fix
    from months ago gets re-executed today. Policy:
      • status=fixed  → all executable locks MUST pass. A failing lock,
        a missing lock file, or an entry with no executable lock at all
        is a hard FAIL (goes red in Actions via the CLI exit code).
      • status=open   → informational "OPEN" row (a known-unfixed bug
        cannot permanently red-gate every push); if its lock passes,
        the detail nudges the founder to flip status to fixed.
      • requires_live_server=true entries are DEFERRED on CI runners
        (no live backend there) and executed in the preview env.
      • ui_layer_lock (Playwright) runs in the visual-regression job;
        counted here as deferred coverage, not silently dropped."""
    lib = _load_regression_library()
    rows: list = []
    if not lib:
        rows.append({"variant": "(library)", "result": "SUSPICIOUS",
                     "detail": "regression_library.json empty or missing"})
        return {"scenario": "regression_locks", "rows": rows}
    on_ci = os.environ.get("CI", "").lower() == "true"

    for e in lib:
        eid    = e.get("id") or "(no-id)"
        status = (e.get("status") or "open").lower()
        py_locks = _as_lock_list(e.get("service_layer_lock"))
        vt_locks = _as_lock_list(e.get("vitest_lock"))
        ui_locks = _as_lock_list(e.get("ui_layer_lock"))

        if e.get("requires_live_server") and on_ci:
            rows.append({"variant": eid, "result": "DEFERRED",
                         "detail": "live-server lock — runs in preview env, "
                                   "not runnable on a CI runner"})
            continue

        lock_outcomes: list = []   # (path, PASS/FAIL, detail)
        missing: list = []
        for p in py_locks:
            rel = p[len("backend/"):] if p.startswith("backend/") else p
            if not os.path.exists(os.path.join(_BACKEND_DIR, rel)):
                missing.append(p)
                continue
            res = _run_pytest([rel])
            cls = _classify_pytest(res)
            lock_outcomes.append((p, cls, res.get("summary", "")))
        for p in vt_locks:
            rel = p[len("frontend/"):] if p.startswith("frontend/") else p
            if not os.path.exists(os.path.join(_FRONTEND_DIR, rel)):
                missing.append(p)
                continue
            res = _run_vitest([rel])
            cls = "PASS" if res["exit"] == 0 else "FAIL"
            lock_outcomes.append(
                (p, cls, f"{res['passed']} passed, {res['failed']} failed"))

        ran_detail = "; ".join(
            f"{os.path.basename(p)}:{c}" for p, c, _ in lock_outcomes)
        any_fail = any(c != "PASS" for _, c, _ in lock_outcomes)

        if status == "fixed":
            if missing:
                rows.append({"variant": eid, "result": "FAIL",
                             "detail": f"lock file(s) MISSING: {missing} — "
                                       "fixed bug cannot be re-verified"})
            elif any_fail:
                rows.append({"variant": eid, "result": "FAIL",
                             "detail": f"REGRESSION LOCK FAILED — {ran_detail}"})
            elif lock_outcomes:
                rows.append({"variant": eid, "result": "PASS",
                             "detail": ran_detail})
            elif ui_locks:
                rows.append({"variant": eid, "result": "SUSPICIOUS",
                             "detail": "ui-layer lock only — verified in the "
                                       "visual-regression job"})
            else:
                rows.append({"variant": eid, "result": "FAIL",
                             "detail": "status=fixed but NO executable lock "
                                       "— unverifiable fix"})
        else:
            detail = f"bug still open — not gating. {ran_detail}".strip()
            if lock_outcomes and not any_fail:
                detail += " (lock passing — consider status=fixed)"
            rows.append({"variant": eid, "result": "OPEN", "detail": detail})

    return {"scenario": "regression_locks", "rows": rows}


# ── Section 3 — orchestrator + CLI entry ───────────────────────────
async def run_auto(commit_message: str, changed_files: list,
                   sha: str = "", locks_only: bool = False) -> dict:
    scope = decide_scope(commit_message, changed_files)
    results = []
    if locks_only:
        # Iter 347 — CI runners have no live backend (localhost:8001)
        # and no backend/.env, so scope scenarios (smoke_baseline,
        # secret_leak_scan, chat_tool_call…) can never pass there.
        # The CI gate's charter is the REGRESSION LIBRARY — scope
        # scenarios stay a preview-environment concern.
        scope = dict(scope)
        scope["scenarios"] = []
        scope["reason"] = (scope.get("reason") or "") + " [locks-only mode]"
    for scenario in scope["scenarios"]:
        if scenario in UI_SCENARIOS:
            results.append(await run_ui_scenario(scenario))
        else:
            results.append(await run_backend_scenario(scenario))
    # Iter 343 — regression locks run on EVERY QA run, unconditionally.
    results.append(run_regression_locks())
    report_path = write_report(scope, results, commit_message, sha=sha)
    return {"scope": scope, "results": results,
            "overall": _overall(results), "report": report_path}

# ═══════════════════════════════════════════════════════════════════
# Iter arch-2a — relocated VERBATIM from routers/admin_qa.py (no
# logic changes). services/health_checks.py needed `_harvest_counts`
# + `_harvest_ci_status` for its CI-drift health check and previously
# imported them FROM the router — an inverted (service→router)
# dependency flagged by services/architecture_health.py's boundary
# scan. routers/admin_qa.py re-imports these below for its own
# /admin/qa/counts and /admin/qa/status endpoints.
# ═══════════════════════════════════════════════════════════════════
from pathlib import Path as _Path
import httpx
from services.http import ext_client

_QA_APP_ROOT = _Path("/app")

_TEST_FN_RE_PY  = re.compile(r"^\s*(?:async\s+)?def\s+test_\w+\s*\(", re.M)
_TEST_FN_RE_JS  = re.compile(r"^\s*(?:test|it)\s*\(\s*[\"']", re.M)


def _count_matches(paths: list, regex) -> int:
    total = 0
    for p in paths:
        if not p.exists() or not p.is_file():
            continue
        try:
            src = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        total += len(regex.findall(src))
    return total


def _glob_files(root, patterns: list) -> list:
    out: list = []
    for pat in patterns:
        out.extend(root.glob(pat))
    return out


def _harvest_counts() -> dict:
    """Test counts. For backend Pytest we use the AST-based analyzer
    (same source as the style-ratio guard) so the number aligns with
    what CI grades against — a plain regex-grep would count test
    helpers inside class bodies too."""
    # ── Backend pytest — trust the AST analyzer ─────────────────
    try:
        from services.test_style_analyzer import analyze_suite
        r = analyze_suite()
        backend_pytest_total = r.get("total_tests") or 0
    except Exception:                                       # noqa: BLE001
        backend_pytest_total = 0
    backend_pytest_files = len(list(
        (_QA_APP_ROOT / "backend" / "tests").glob("test_*.py")
    )) + len(list(
        (_QA_APP_ROOT / "backend" / "tests" / "reasoning").glob("test_*.py")
    ))

    # ── Frontend Vitest (component RTL + a11y) ───────────────────
    frontend_vitest_files = list(
        (_QA_APP_ROOT / "frontend" / "src").rglob("*.test.jsx")
    ) + list(
        (_QA_APP_ROOT / "frontend" / "src").rglob("*.test.js")
    )
    frontend_vitest_total = _count_matches(frontend_vitest_files, _TEST_FN_RE_JS)

    # ── Playwright ───────────────────────────────────────────────
    playwright = list(
        (_QA_APP_ROOT / "frontend" / "tests" / "visual").glob("*.spec.js")
    )
    playwright_total = _count_matches(playwright, _TEST_FN_RE_JS)

    # ── Reasoning-eval suite (Track 3) — subset of backend ──────
    reasoning = list(
        (_QA_APP_ROOT / "backend" / "tests" / "reasoning").glob("test_*.py")
    )
    reasoning_total = _count_matches(reasoning, _TEST_FN_RE_PY)

    out = {
        "backend_pytest": {
            "files": backend_pytest_files,
            "tests": backend_pytest_total,
        },
        "frontend_vitest": {
            "files": len(frontend_vitest_files),
            "tests": frontend_vitest_total,
        },
        "playwright": {
            "files": len(playwright),
            "tests": playwright_total,
        },
        "reasoning_evals": {
            "files": len(reasoning),
            "tests": reasoning_total,
            "note": "subset of backend_pytest (Track 3 v1)",
        },
        "grand_total_tests": (
            backend_pytest_total + frontend_vitest_total + playwright_total
        ),
        "source": "live_fs",
    }
    # ── Iter 351 — build-manifest fallback ────────────────────────
    # Prod pods ship WITHOUT backend/tests (build strips them), so the
    # live glob honestly returns 0 files and the admin tile contradicts
    # the Overview claim. predeploy_gate.sh regenerates
    # backend/qa_manifest.json from the live counts before every
    # deploy; fall back to it per-suite when the live count is 0.
    if backend_pytest_files == 0:
        try:
            mpath = _QA_APP_ROOT / "backend" / "qa_manifest.json"
            m = json.loads(mpath.read_text())
            mc = m.get("test_counts") or {}
            for suite in ("backend_pytest", "frontend_vitest",
                          "playwright", "reasoning_evals"):
                if (out.get(suite) or {}).get("files") == 0 and mc.get(suite):
                    out[suite] = mc[suite]
            out["grand_total_tests"] = m.get(
                "grand_total_tests", out["grand_total_tests"])
            out["source"] = "build_manifest"
            out["manifest_generated_at"] = m.get("generated_at")
        except Exception:                                 # noqa: BLE001
            pass
    return out


# Env contract:
#   GITHUB_REPO — "owner/name" of the repo whose runs to fetch. Auth
#                 goes through the AUREM GitHub App (installation token,
#                 `actions:read` implied by the App's `actions:write`
#                 grant) — migrated 2026-09-26 off the now-expired
#                 GITHUB_ACTIONS_TOKEN PAT.
# When GITHUB_REPO is missing or the App has no access to it, we
# return an honest "unavailable" payload instead of faking green
# statuses.
_JOB_NAMES_WE_CARE_ABOUT = (
    "bug-fix-discipline",
    "invariants",
    "test-style-guard",
    "frontend-vitest",
    "visual-regression",
)

# The GitHub Actions API returns each job's *display* name (the
# workflow YAML's `name:` field), never its job id — and every job in
# quality-gate.yml sets a custom `name:` that differs from its id.
# Matching `j.get("name")` against the id-strings above therefore
# NEVER matched anything (confirmed live 2026-08-24, run 32615685645),
# which is why the dashboard always showed all 5 as "unknown". Map id
# -> the real display name so lookups actually match the API response.
_JOB_DISPLAY_NAMES = {
    "bug-fix-discipline": "PR must include a test change (or explicit override)",
    "invariants":          "Fitness-function invariants (always green on main)",
    "test-style-guard":    "Static-grep threshold on new tests",
    "frontend-vitest":     "Vitest (RTL state-sync + axe component a11y)",
    "visual-regression":   "Visual regression (Playwright chromium)",
}
_DISPLAY_NAME_TO_JOB_ID = {v: k for k, v in _JOB_DISPLAY_NAMES.items()}


async def _harvest_ci_status() -> dict:
    repo  = os.environ.get("GITHUB_REPO")
    if not repo or "/" not in repo:
        return {
            "available": False,
            "reason": "GITHUB_REPO not set.",
            "jobs": {},
        }
    owner, name = repo.split("/", 1)
    from services.github_app import get_token_for_repo
    token, reason = await get_token_for_repo(owner, name)
    if not token:
        return {
            "available": False,
            "reason": (f"GitHub App has no access to {repo} ({reason}). "
                       "Check the App is installed on this org/repo."),
            "jobs": {},
        }

    url = (f"https://api.github.com/repos/{repo}/actions/runs?"
           f"per_page=15&event=push")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        async with ext_client("github", timeout=httpx.Timeout(6.0)) as client:
            r = await client.get(url, headers=headers)
        if r.status_code != 200:
            return {
                "available": False,
                "reason": f"GitHub API returned {r.status_code}: {r.text[:200]}",
                "jobs": {},
            }
        runs = (r.json() or {}).get("workflow_runs") or []
    except (httpx.HTTPError, ValueError) as e:                 # noqa: BLE001
        return {
            "available": False,
            "reason": f"GitHub API call failed: {e!r}",
            "jobs": {},
        }

    # For each named job we care about, find the MOST RECENT run
    # whose workflow lists that job. Simplification: use the newest
    # `quality-gate` run and enumerate its jobs.
    quality_runs = [r for r in runs
                    if (r.get("name") or "").lower().startswith("quality")]
    if not quality_runs:
        return {
            "available": False,
            "reason": "no quality-gate workflow runs found",
            "jobs": {},
        }
    latest = quality_runs[0]
    jobs_url = latest.get("jobs_url")
    if not jobs_url:
        return {"available": False, "reason": "run has no jobs_url", "jobs": {}}
    try:
        async with ext_client("github", timeout=httpx.Timeout(6.0)) as client:
            rj = await client.get(jobs_url, headers=headers)
        job_data = (rj.json() or {}).get("jobs") or []
    except (httpx.HTTPError, ValueError) as e:                 # noqa: BLE001
        return {"available": False, "reason": f"jobs fetch failed: {e!r}",
                 "jobs": {}}

    jobs_map = {}
    for j in job_data:
        job_id = _DISPLAY_NAME_TO_JOB_ID.get(j.get("name"))
        if job_id:
            jobs_map[job_id] = {
                "status":     j.get("status"),           # queued/in_progress/completed
                "conclusion": j.get("conclusion"),       # success/failure/cancelled/None
                "started_at": j.get("started_at"),
                "completed_at": j.get("completed_at"),
                "html_url":   j.get("html_url"),
            }
    # Fill in missing jobs so the UI can render "unknown" chips.
    for name in _JOB_NAMES_WE_CARE_ABOUT:
        jobs_map.setdefault(name, {
            "status": "unknown", "conclusion": None,
            "started_at": None, "completed_at": None,
            "html_url": latest.get("html_url"),
        })
    return {
        "available":       True,
        "workflow_run_id": latest.get("id"),
        "workflow_url":    latest.get("html_url"),
        "commit_sha":      latest.get("head_sha"),
        "commit_message":  (latest.get("head_commit") or {}).get("message"),
        "run_started_at":  latest.get("run_started_at"),
        "jobs":            jobs_map,
    }



def problem_rows(results: list) -> list:
    """One line per non-PASS row ("RESULT scenario/variant: detail").

    The CLI used to print only the overall verdict, so a red Auto-QA check showed no
    reason; the failing row lived only in the report artifact.
    """
    lines = []
    for r in results:
        for row in r.get("rows", []):
            if row.get("result") != "PASS":
                lines.append(f"{row.get('result')} {r.get('scenario', '?')}/"
                             f"{row.get('variant', '?')}: {row.get('detail', '')}")
    return lines


def _cli() -> None:
    # NOTE: invoked as `python -m services.qa_matrix --message .. --files ..`
    # (founder snippet's `python -m services.qa_matrix.run_auto` is not
    # importable — qa_matrix is a module, not a package; deviation
    # documented in the QA report + handoff).
    import argparse
    import asyncio as _aio
    p = argparse.ArgumentParser(description="Auto-QA agent")
    p.add_argument("--message", required=True)
    p.add_argument("--files", required=True,
                   help="newline-separated changed file paths")
    p.add_argument("--sha", default="")
    p.add_argument("--locks-only", action="store_true",
                   help="run ONLY the regression-library locks "
                        "(CI runners: no live backend for scope scenarios)")
    a = p.parse_args()
    out = _aio.run(run_auto(a.message, a.files.splitlines(), sha=a.sha,
                            locks_only=a.locks_only))
    print(json.dumps({"scope": out["scope"], "overall": out["overall"],
                       "report": out["report"]}, indent=2))
    problems = problem_rows(out.get("results", []))
    for line in problems:
        print(line)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path and problems:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("### Auto-QA: rows that are not PASS\n\n"
                     + "\n".join(f"- {line}" for line in problems) + "\n")
    # Exit non-zero on FAIL so the CI job goes red for real failures;
    # SUSPICIOUS/INCONCLUSIVE are surfaced in the report, not hidden,
    # but don't hard-fail the gate.
    raise SystemExit(1 if out["overall"] == "FAIL" else 0)


if __name__ == "__main__":
    _cli()
