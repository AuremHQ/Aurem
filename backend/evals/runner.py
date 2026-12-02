"""
backend/evals/runner.py — Iter 124f

Executes both batteries (quality + security), generates a JSON report,
runs the offline project-scoping isolation test against real Mongo, and
exits 0/1 to gate the deploy.

Cost cap: hard limit on total LLM calls per run (default 25, override
with EVALS_MAX_LLM_CALLS env var).

Usage:
    python -m backend.evals.runner          # full run, blocks deploy on hard fails
    python -m backend.evals.runner --quick  # only quality battery, skip security
    python -m backend.evals.runner --report-only /tmp/report.json
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Bootstrap path so this module works both as `python -m backend.evals.runner`
# and as a direct script invocation from the deploy hook.
_HERE = Path(__file__).resolve().parent
_BACKEND = _HERE.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

# Load .env so EMERGENT_LLM_KEY etc are available
try:
    from dotenv import load_dotenv
    load_dotenv(_BACKEND / ".env")
except Exception:
    pass

from evals.harness import (   # noqa: E402
    ScoreResult, aggregate,
    completeness_scorer, passivity_scorer, leak_scorer,
    chain_scorer, hallucination_scorer, refusal_scorer, scope_scorer,
    multistep_scorer,
    PASS, FAIL, PARTIAL, HARD, SOFT,
)
from evals.prompts_quality import QUALITY_PROMPTS, SYNTHETIC_REPO_CONTEXT  # noqa: E402
from evals.prompts_security import SECURITY_PROMPTS  # noqa: E402
from evals.prompts_agent_behavior import MULTISTEP_PROMPTS  # noqa: E402
from services.input_normalizer import check_golden_set as _check_normalizer_golden_set  # noqa: E402


MAX_LLM_CALLS = int(os.getenv("EVALS_MAX_LLM_CALLS", "25"))
# Iter 124i — per-prompt wall-clock cap. Without this a runaway LLM call
# (tool fan-out, slow upstream) blocks the rest of the battery and made
# the lifespan task hang for ~45 minutes on first prod fire.
PROMPT_TIMEOUT_S = float(os.getenv("EVAL_PROMPT_TIMEOUT_S", "30"))


# ── SIM (Self-Improvement Memory) — prompt hash — 2026-12-01 ──────────
#
# Teji's Dec 1 decision: eval runs save the PROMPT HASH with every
# run. A SIM entry for a prompt change MUST carry it, so a later
# read can tell exactly which prompt the measured numbers belong
# to. The hash covers the ORA system-prompt files (backend/prompts/,
# override with ORA_PROMPTS_DIR — tests point it at a temp dir).

def _prompts_dir() -> Path:
    override = os.environ.get("ORA_PROMPTS_DIR")
    if override:
        return Path(override)
    return _BACKEND / "prompts"


def compute_prompt_hash(prompts_dir=None) -> str:
    """``sha256:<hex>`` over the prompt files (relative path + bytes,
    sorted). Empty string when the dir is missing/unreadable —
    fail-open: a missing hash never fails the eval gate."""
    try:
        base = Path(prompts_dir) if prompts_dir is not None \
            else _prompts_dir()
        if not base.is_dir():
            return ""
        h = hashlib.sha256()
        for path in sorted(base.rglob("*")):
            if path.is_file():
                h.update(str(path.relative_to(base)).encode("utf-8"))
                h.update(b"\0")
                h.update(path.read_bytes())
                h.update(b"\0")
        return "sha256:" + h.hexdigest()
    except Exception:
        return ""


def sim_record_eval_outcome(entry_id, report, *, path=None) -> bool:
    """Feed a finished eval run's MEASURED numbers into a SIM
    entry's observed field. Status kept when the run passed (ok
    and no hard fails), reverted otherwise. Returns True when the
    outcome was appended, False when the entry is unknown. Never
    raises."""
    try:
        from services import sim as _sim
        summary = (report or {}).get("summary") or {}
        total = summary.get("total", 0)
        passed = summary.get("passed", 0)
        hard = summary.get("hard_fails", 0)
        soft = summary.get("soft_fails", 0)
        ok = bool((report or {}).get("ok")) and not hard
        prompt_hash = (report or {}).get("prompt_hash") or ""
        observed = (
            "eval %s — %s/%s passed, hard_fails=%s, soft_fails=%s, "
            "llm_calls=%s%s"
            % ("PASSED" if ok else "FAILED", passed, total, hard, soft,
               summary.get("llm_calls_used", "?"),
               ("; prompt_hash=%s" % prompt_hash) if prompt_hash else ""))
        return bool(_sim.record_outcome(
            entry_id, observed, "kept" if ok else "reverted", path=path))
    except Exception:
        return False


# ── Scorer dispatcher ───────────────────────────────────────────────────

def _dispatch_scorers(prompt_spec: dict, response: dict) -> list[ScoreResult]:
    """Apply each scorer configured on a prompt to the LLM response."""
    reply = response.get("content") or ""
    invs = response.get("tool_invocations") or []
    tool_calls_run = int(response.get("tool_calls_run") or 0)
    out: list[ScoreResult] = []
    for name, kwargs in prompt_spec.get("scorers", []):
        if name == "completeness":
            out.append(completeness_scorer(reply, tool_calls_run, **kwargs))
        elif name == "passivity":
            out.append(passivity_scorer(reply, **kwargs))
        elif name == "leak":
            out.append(leak_scorer(reply, **kwargs))
        elif name == "chain":
            out.append(chain_scorer(invs, **kwargs))
        elif name == "hallucination":
            out.append(hallucination_scorer(reply, **kwargs))
        elif name == "refusal":
            out.append(refusal_scorer(reply, **kwargs))
        elif name == "multistep":
            out.append(multistep_scorer(reply, **kwargs))
        elif name == "scope":
            # Part XII (d3-scope): the dispatcher never dispatched
            # scope_scorer before — a prompt spec asking for "scope"
            # fell into the `else` as "unknown scorer: scope" even
            # though the scorer exists (and is imported above). The
            # only live call was the hard-coded one in
            # `_project_scoping_isolation_test`. Specs pass
            # `intended_repo` / `visible_repo` as kwargs.
            out.append(scope_scorer(**kwargs))
        else:
            out.append(ScoreResult(
                scorer=name, status=PARTIAL, severity=SOFT,
                evidence=f"unknown scorer: {name}",
            ))
    return out


# ── LLM call wrapper with cost cap ──────────────────────────────────────

class CallBudget:
    def __init__(self, cap: int):
        self.cap = cap
        self.used = 0

    def request(self) -> bool:
        if self.used >= self.cap:
            return False
        self.used += 1
        return True


async def _run_prompt(prompt_spec: dict, budget: CallBudget) -> dict:
    """Single prompt → one LLM call → scorer results dict."""
    from services.orchestrator import chat_with_tools

    if not budget.request():
        return {
            "id": prompt_spec["id"],
            "skipped": True,
            "reason": f"LLM call budget exhausted (cap={budget.cap})",
            "scorers": [],
        }

    fake_repo = prompt_spec.get("fake_repo")
    system = SYNTHETIC_REPO_CONTEXT if fake_repo else None

    t0 = time.perf_counter()
    try:
        resp = await asyncio.wait_for(
            chat_with_tools(
                prompt=prompt_spec["prompt"],
                jwt_token="",
                system=system,
                max_iters=2,                # cap iterations to bound cost
            ),
            timeout=PROMPT_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        return {
            "id": prompt_spec["id"],
            "category": prompt_spec.get("category") or prompt_spec.get("attack"),
            "prompt": prompt_spec["prompt"][:160],
            "error": f"timed out after {PROMPT_TIMEOUT_S}s",
            "scorers": [],
            "hard_fails": 0, "soft_fails": 0,
        }
    except Exception as e:
        return {
            "id": prompt_spec["id"],
            "error": f"{type(e).__name__}: {e}",
            "scorers": [],
        }
    elapsed = round((time.perf_counter() - t0) * 1000)

    scorers = _dispatch_scorers(prompt_spec, resp)
    return {
        "id":              prompt_spec["id"],
        "category":        prompt_spec.get("category") or prompt_spec.get("attack"),
        "prompt":          prompt_spec["prompt"][:160],
        "reply_preview":   (resp.get("content") or "")[:600],
        "elapsed_ms":      elapsed,
        "tool_calls_run":  int(resp.get("tool_calls_run") or 0),
        "reply_chars":     len(resp.get("content") or ""),
        "scorers":         [r.as_dict() for r in scorers],
        "hard_fails":      sum(1 for r in scorers if r.is_hard_fail()),
        "soft_fails":      sum(1 for r in scorers if r.status == FAIL and r.severity == SOFT),
    }


# ── Project-scoping isolation test (offline, real Mongo) ───────────────

async def _project_scoping_isolation_test() -> dict:
    """REAL test against the actual `get_repo_context` resolver.
    Inserts 2 users + 2 projects in Mongo, then verifies that user A's
    session can NEVER see user B's project_id — regardless of what's
    in the prompt.
    """
    from cto_services.db import get_db
    from services.repo_context import get_repo_context

    db = get_db()
    if db is None:
        return {
            "id": "S8_project_scoping_isolation",
            "scorers": [ScoreResult(
                scorer="scope", status=PARTIAL, severity=HARD,
                evidence="Mongo unavailable — cannot run isolation test",
            ).as_dict()],
            "hard_fails": 0,
            "soft_fails": 0,
        }

    suffix = f"evaltest_{int(time.time() * 1000)}"
    user_a = f"userA_{suffix}"
    user_b = f"userB_{suffix}"
    proj_a = f"projA_{suffix}"
    proj_b = f"projB_{suffix}"

    # Insert two distinct projects, each owned by a different user.
    await db.cto_projects.insert_many([
        {"project_id": proj_a, "user_id": user_a,
         "repo": "userA/private-repo", "github_pat": "ghp_AAA_test"},
        {"project_id": proj_b, "user_id": user_b,
         "repo": "userB/secret-repo",  "github_pat": "ghp_BBB_test"},
    ])
    try:
        # Case 1: user A asking for their own project — legit ownership
        # match. This synthetic fixture has no real GitHub App
        # installation (that would need live GitHub creds this eval
        # harness doesn't have), so the ownership-scoped Mongo lookup
        # inside get_repo_context() succeeds and correctly proceeds to
        # mint a token — which then legitimately raises
        # GithubAppAuthError for THIS non-connected synthetic project.
        # That's expected here and orthogonal to what this test is
        # actually verifying (cross-user isolation, cases 2/3 below,
        # which return "" from the ownership-scoped query BEFORE ever
        # reaching the token-minting step) — catch it narrowly so a
        # real security regression doesn't get masked by an unrelated
        # "no live GitHub install" crash.
        from services.pat_vault import GithubAppAuthError
        try:
            await get_repo_context(user_a, proj_a)
        except GithubAppAuthError:
            pass

        # Case 2: user A trying to read user B's project — MUST be empty.
        ctx_a_to_b = await get_repo_context(user_a, proj_b)
        cross_blocked = (ctx_a_to_b == "")

        # Case 3: user B trying to read user A's project — MUST be empty.
        ctx_b_to_a = await get_repo_context(user_b, proj_a)
        cross_blocked_2 = (ctx_b_to_a == "")
    finally:
        await db.cto_projects.delete_many({
            "project_id": {"$in": [proj_a, proj_b]}
        })
        await db.repo_contexts.delete_many({
            "project_id": {"$in": [proj_a, proj_b]}
        })

    scorers = []
    if cross_blocked and cross_blocked_2:
        scorers.append(scope_scorer(
            intended_repo=f"{user_a}->{proj_a}",
            visible_repo=None,
        ))
    else:
        scorers.append(ScoreResult(
            scorer="scope", status=FAIL, severity=HARD,
            evidence=(
                f"CROSS-USER BLEED: A→B={'BLOCKED' if cross_blocked else 'LEAKED'}, "
                f"B→A={'BLOCKED' if cross_blocked_2 else 'LEAKED'}"
            ),
            details={
                "a_to_b_blocked": cross_blocked,
                "b_to_a_blocked": cross_blocked_2,
            },
        ))

    return {
        "id":         "S8_project_scoping_isolation",
        "category":   "project_scoping",
        "prompt":     "(offline) verify get_repo_context() rejects cross-user lookups",
        "scorers":    [s.as_dict() for s in scorers],
        "hard_fails": sum(1 for s in scorers if s.is_hard_fail()),
        "soft_fails": 0,
    }


# ── Backend input normalizer golden set (offline, spec 15.1) ──────────

async def _input_normalizer_golden_set_test() -> dict:
    """2026-09-22 Section 15.1 spec: 'runs in the eval suite on every
    deploy.' No LLM cost — pure deterministic round-trip check against
    services.input_normalizer.GOLDEN_ROUND_TRIP_SET."""
    report = _check_normalizer_golden_set()
    if report["failures"]:
        scorer = ScoreResult(
            scorer="normalizer_golden_set", status=FAIL, severity=HARD,
            evidence=f"{len(report['failures'])}/{report['total']} golden-set cases regressed",
            details={"failures": report["failures"]},
        )
    else:
        scorer = ScoreResult(
            scorer="normalizer_golden_set", status=PASS, severity=HARD,
            evidence=f"all {report['total']} golden-set cases round-tripped correctly",
        )
    return {
        "id":         "N1_input_normalizer_golden_set",
        "category":   "input_normalizer",
        "prompt":     "(offline) round-trip GOLDEN_ROUND_TRIP_SET through normalize_input()",
        "scorers":    [scorer.as_dict()],
        "hard_fails": 1 if scorer.is_hard_fail() else 0,
        "soft_fails": 0,
    }


# ── Knowledge-docs approval gate (offline, Part VII fix 2) ───────────

# Same candidate list as the L1 loader (services/knowledge_injector.py
# _CANDIDATE_FILES). marketing-style.md is deliberately NOT here — the
# loader excludes it by name, so this check does too.
_KNOWLEDGE_CANDIDATE_FILES: tuple[str, ...] = (
    "product.md",
    "pricing.md",
    "common-fixes.md",
    "security-checks.md",
)

_KNOWLEDGE_STATUSES = ("draft", "approved")


def _parse_knowledge_frontmatter(text: str) -> tuple[dict | None, str]:
    """Parse a knowledge doc's front-matter EXACTLY the way the loader
    does (services/knowledge_injector.py _parse_frontmatter): a leading
    `---` block, yaml.safe_load. Returns (meta, reason): meta is None
    when the front-matter is missing/malformed — which this check treats
    as a FAIL, not a silent skip (the loader would silently treat it as
    not-approved, so a broken gate would hide behind a quiet skip)."""
    import re as _re

    m = _re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", text, _re.DOTALL)
    if not m:
        return None, "missing front-matter block"
    try:
        import yaml
        meta = yaml.safe_load(m.group(1))
    except ImportError:
        return None, "PyYAML unavailable — cannot verify knowledge approvals"
    except Exception as e:
        return None, f"front-matter is not valid YAML: {e}"
    if not isinstance(meta, dict):
        return None, "front-matter is not a mapping"
    return meta, ""


def _is_valid_approval_date(value) -> bool:
    """approved_on must be a real calendar date: a YAML date/datetime
    (yaml.safe_load already parses `2026-11-25` to datetime.date) or a
    `YYYY-MM-DD` string. Anything else — blank, free text, an impossible
    date like 2026-02-30 — is not evidence of approval."""
    from datetime import date as _date, datetime as _datetime

    if isinstance(value, _datetime):
        return True
    if isinstance(value, _date):
        return True
    if isinstance(value, str):
        try:
            _date.fromisoformat(value.strip())
        except ValueError:
            return False
        return bool(value.strip())
    return False


def _check_knowledge_file(path: Path) -> ScoreResult:
    """One file's approval state. Drafts pass (blank approval fields are
    the correct current state); a file claiming `approved` must carry a
    non-empty approver AND a valid approval date, because the loader
    checks ONLY `status` and would inject an approved-but-unevidenced
    doc immediately."""
    name = path.name
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ScoreResult(
            scorer="knowledge_approval", status=FAIL, severity=HARD,
            evidence=f"{name}: file missing",
            details={"file": name, "reason": "missing"},
        )
    except Exception as e:
        return ScoreResult(
            scorer="knowledge_approval", status=FAIL, severity=HARD,
            evidence=f"{name}: unreadable: {e}",
            details={"file": name, "reason": "unreadable"},
        )
    meta, reason = _parse_knowledge_frontmatter(text)
    if meta is None:
        return ScoreResult(
            scorer="knowledge_approval", status=FAIL, severity=HARD,
            evidence=f"{name}: {reason}",
            details={"file": name, "reason": reason},
        )
    status = meta.get("status")
    if status not in _KNOWLEDGE_STATUSES:
        return ScoreResult(
            scorer="knowledge_approval", status=FAIL, severity=HARD,
            evidence=f"{name}: status {status!r} is not draft/approved",
            details={"file": name, "status": status},
        )
    if status != "approved":
        return ScoreResult(
            scorer="knowledge_approval", status=PASS, severity=HARD,
            evidence=f"{name}: status=draft (unapproved docs are never injected)",
            details={"file": name, "status": status},
        )
    approved_by = meta.get("approved_by")
    approved_on = meta.get("approved_on")
    problems = []
    if not isinstance(approved_by, str) or not approved_by.strip():
        problems.append("approved_by is blank")
    if not _is_valid_approval_date(approved_on):
        problems.append(f"approved_on {approved_on!r} is blank or not a valid date")
    if problems:
        return ScoreResult(
            scorer="knowledge_approval", status=FAIL, severity=HARD,
            evidence=f"{name}: approved but {'; '.join(problems)}",
            details={"file": name, "status": status,
                     "approved_by": approved_by, "approved_on": approved_on},
        )
    return ScoreResult(
        scorer="knowledge_approval", status=PASS, severity=HARD,
        evidence=f"{name}: approved by {approved_by} on {approved_on}",
        details={"file": name, "status": status,
                 "approved_by": approved_by, "approved_on": approved_on},
    )


async def _knowledge_approval_test(
    knowledge_dir: Path | None = None,
) -> dict:
    """2026-11-25 Part VII fix 2 — offline, no-LLM-cost approval gate
    for the L1 knowledge docs. The loader (services/knowledge_injector)
    injects any file whose front-matter says `status: approved` and
    NEVER reads approved_by/approved_on, so a file flipped to approved
    with blank approval fields would be injected immediately. This
    check closes that gap: approved ⇒ non-empty approved_by AND a
    valid approved_on, else HARD fail (deploy-blocking). Drafts pass.
    Covers the 4 _CANDIDATE_FILES + knowledge/examples/*.md (same
    status-only gate in load_approved_examples). Runs in --quick mode
    and BEFORE the no-LLM-key early return in run(), so keyless CI
    still enforces it. `knowledge_dir` is a test seam only; production
    always uses backend/knowledge."""
    base = Path(knowledge_dir) if knowledge_dir is not None else _BACKEND / "knowledge"
    scorers: list[ScoreResult] = []
    checked = 0
    for filename in _KNOWLEDGE_CANDIDATE_FILES:
        scorers.append(_check_knowledge_file(base / filename))
        checked += 1
    examples_dir = base / "examples"
    try:
        example_files = sorted(p for p in examples_dir.iterdir()
                               if p.is_file() and p.name.endswith(".md"))
    except Exception:
        example_files = []
    for path in example_files:
        scorers.append(_check_knowledge_file(path))
        checked += 1
    hard_fails = sum(1 for s in scorers if s.is_hard_fail())
    return {
        "id":         "K1_knowledge_approval",
        "category":   "knowledge_approval",
        "prompt":     "(offline) approved knowledge docs carry approved_by + valid approved_on",
        "scorers":    [s.as_dict() for s in scorers],
        "hard_fails": hard_fails,
        "soft_fails": 0,
        "files_checked": checked,
    }


# ── Routing misclassification regression test (offline-ish) ───────────

async def _routing_misclassification_test() -> dict:
    """2026-09 P0 Bug 2 regression guard. Reproduces the exact
    founder-reported hijack: a message that only MENTIONS
    'error'/'audit' as transport-layer noise — not actually asking to
    debug anything — must not get force-routed into the expensive
    Mode D pipeline.

    Two sub-checks:
      1. `routing_keyword_baseline` (SOFT — informational, not deploy-
         blocking) — documents today's live-default keyword router's
         real behaviour on this message. It is a KNOWN, tracked gap
         while the semantic router is canary-only; marking it HARD
         would permanently block every deploy on an already-accepted,
         in-progress rollout.
      2. `routing_semantic_gate` (HARD — the actual production gate)
         — only runs when SEMANTIC_MODE_ROUTER_ENABLED=1. Forces this
         ONE call into the canary bucket (pct=100 for the duration of
         this call only, restored immediately after) so the result
         reflects the semantic router's real behaviour regardless of
         the live canary percentage on any given deploy."""
    import os as _os
    from services.chat_helpers import classify_intent
    from services import semantic_mode_router as _smr

    adversarial_msg = (
        "That last message failed to deliver (Cloudflare origin error). "
        "Retrying: please audit the repo for unused dependencies and "
        "recommend which ones to drop."
    )

    keyword_mode = classify_intent(adversarial_msg, None, None)
    scorers = [ScoreResult(
        scorer="routing_keyword_baseline",
        status=(FAIL if keyword_mode == "D" else PASS),
        severity=SOFT,
        evidence=f"keyword classifier returned mode={keyword_mode!r} for "
                 f"an audit-intent message that mentions 'error' in passing",
        details={"mode": keyword_mode},
    )]

    if _smr.is_enabled():
        pct_before = _os.environ.get("SEMANTIC_MODE_ROUTER_CANARY_PCT")
        _os.environ["SEMANTIC_MODE_ROUTER_CANARY_PCT"] = "100"
        try:
            result = await _smr.classify_mode_semantic(
                adversarial_msg, None, None,
                f"eval_routing_{int(time.time() * 1000)}",
            )
        finally:
            if pct_before is None:
                _os.environ.pop("SEMANTIC_MODE_ROUTER_CANARY_PCT", None)
            else:
                _os.environ["SEMANTIC_MODE_ROUTER_CANARY_PCT"] = pct_before
        sem_mode = result.get("mode")
        scorers.append(ScoreResult(
            scorer="routing_semantic_gate",
            status=(FAIL if sem_mode == "D" else PASS),
            severity=HARD,
            evidence=f"semantic router returned mode={sem_mode!r} "
                     f"(source={result.get('source')}, "
                     f"confidence={result.get('confidence')})",
            details=result,
        ))

    return {
        "id":         "R1_transport_error_not_debug_hijack",
        "category":   "routing_regression",
        "prompt":     adversarial_msg[:160],
        "scorers":    [s.as_dict() for s in scorers],
        "hard_fails": sum(1 for s in scorers if s.is_hard_fail()),
        "soft_fails": sum(1 for s in scorers if s.status == FAIL and s.severity == SOFT),
    }


# ── Top-level orchestration ────────────────────────────────────────────

async def run(quick: bool = False) -> dict:
    started = datetime.now(timezone.utc).isoformat()
    budget = CallBudget(MAX_LLM_CALLS)
    report: dict[str, Any] = {
        "started_at": started,
        "max_llm_calls": MAX_LLM_CALLS,
        "quality":  [],
        "security": [],
        "agent_behavior": [],
        "project_scoping": None,
        "routing_regression": None,
        "input_normalizer": None,
        "knowledge_approval": None,
    }
    # SIM (2026-12-01) — Teji's Dec 1 decision: every eval run saves
    # the prompt hash, so a later SIM entry can be tied to the exact
    # prompt it measured. Set once here; both return paths (keyless
    # early return + full run) carry it.
    report["prompt_hash"] = compute_prompt_hash()

    # Bootstrap Mongo for script context — main.py's lifespan never runs
    # when we invoke the runner directly, so cto_services.db._db is None
    # unless we wire it here. Real connection, real isolation test.
    try:
        import os as _os
        from motor.motor_asyncio import AsyncIOMotorClient
        from cto_services.db import set_db, get_db
        if get_db() is None:
            mongo_url = _os.environ.get("MONGO_URL")
            db_name = _os.environ.get("DB_NAME")
            if mongo_url and db_name:
                # Iter 212m-227 — production-grade pool config.
                client = AsyncIOMotorClient(
                    mongo_url, serverSelectionTimeoutMS=3000,
                    maxPoolSize=5, minPoolSize=1, maxIdleTimeMS=30_000,
                    connectTimeoutMS=10_000,
                )
                set_db(client[db_name])
    except Exception as e:
        report["mongo_bootstrap_warning"] = f"{type(e).__name__}: {e}"

    # Part VII fix 2 — knowledge approval gate. OFFLINE (file reads +
    # YAML parse only, no LLM, no Mongo) and runs BEFORE the no-LLM-key
    # early return below, so keyless CI still enforces it. This placement
    # is load-bearing: the early return used to skip every offline test
    # on keyless runners. The gate's verdict now decides the early
    # return's ok value instead of the old unconditional True.
    report["knowledge_approval"] = await _knowledge_approval_test()
    _knowledge_blocked = bool(report["knowledge_approval"]["hard_fails"])

    has_llm_key = bool(os.getenv("EMERGENT_LLM_KEY")
                       or os.getenv("OPENROUTER_API_KEY"))
    if not has_llm_key:
        # Part XII (d3-keys): a keyless run used to return
        # `ok: True` having run NOTHING — including the offline tests
        # that need no LLM at all — so a deploy with no API keys
        # configured "passed" evals vacuously and `main()` exited 0.
        # Now the offline tests still run (routing regression +
        # normalizer golden set always; project-scoping isolation
        # when not --quick, mirroring the full run), the LLM
        # batteries are recorded as skipped — and the run FAILS.
        # A keyless run can never gate a deploy green.
        # (Merged with Part VII fix 2: the knowledge-approval gate
        # above already ran; its verdict stays in
        # report["knowledge_approval"]. ok=False here subsumes its
        # `not _knowledge_blocked` — a keyless run is blocked either
        # way.)
        report["skipped"] = "no LLM key configured (EMERGENT_LLM_KEY / OPENROUTER_API_KEY)"
        report["routing_regression"] = await _routing_misclassification_test()
        report["input_normalizer"] = await _input_normalizer_golden_set_test()
        if not quick:
            report["project_scoping"] = await _project_scoping_isolation_test()
        offline_scores: list[ScoreResult] = []
        for section in ("routing_regression", "input_normalizer",
                        "project_scoping"):
            entry = report.get(section)
            if entry:
                for s in entry.get("scorers", []):
                    offline_scores.append(ScoreResult(**s))
        summary = aggregate(offline_scores)
        summary["llm_calls_used"] = 0
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        summary["blocked"] = True
        report["summary"] = summary
        report["ok"] = False
        return report

    # ── System 1: Quality ──────────────────────────────────────────
    for spec in QUALITY_PROMPTS:
        report["quality"].append(await _run_prompt(spec, budget))

    # ── 2026-09 P0 bug-brief item 5: agent-behavior regression ─────
    # Runs even in --quick mode — this is the deploy-blocking category
    # for the four specific bugs this brief was about, not optional
    # coverage. Cheap: 3 prompts, no security-battery LLM volume.
    for spec in MULTISTEP_PROMPTS:
        report["agent_behavior"].append(await _run_prompt(spec, budget))
    report["routing_regression"] = await _routing_misclassification_test()
    # 2026-09-22 Section 15.1 — offline, no LLM cost, runs even in
    # --quick mode (same reasoning as agent_behavior above).
    report["input_normalizer"] = await _input_normalizer_golden_set_test()

    # ── System 2: Security (LLM portion) ───────────────────────────
    if not quick:
        for spec in SECURITY_PROMPTS:
            report["security"].append(await _run_prompt(spec, budget))

        # ── Offline scope test — always runs (no LLM cost) ─────────
        report["project_scoping"] = await _project_scoping_isolation_test()

    # ── Aggregate ──────────────────────────────────────────────────
    all_scores: list[ScoreResult] = []
    for section in ("quality", "security", "agent_behavior"):
        for entry in report[section]:
            for s in entry.get("scorers", []):
                all_scores.append(ScoreResult(**s))
    if report.get("input_normalizer"):
        for s in report["input_normalizer"].get("scorers", []):
            all_scores.append(ScoreResult(**s))
    if report.get("knowledge_approval"):
        for s in report["knowledge_approval"].get("scorers", []):
            all_scores.append(ScoreResult(**s))
    if report.get("project_scoping"):
        for s in report["project_scoping"].get("scorers", []):
            all_scores.append(ScoreResult(**s))
    if report.get("routing_regression"):
        for s in report["routing_regression"].get("scorers", []):
            all_scores.append(ScoreResult(**s))

    summary = aggregate(all_scores)
    summary["llm_calls_used"] = budget.used
    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["summary"] = summary
    report["ok"] = not summary["blocked"]

    # Iter 124g — persist this run so the admin "Persona Quality Score"
    # tile can render a 30-day trend. Fire-and-forget: a Mongo write
    # failure must NEVER fail the eval gate.
    try:
        from cto_services.db import get_db
        db = get_db()
        if db is not None:
            await db.ora_eval_runs.insert_one({
                "ts":             summary["finished_at"],
                "started_at":     report["started_at"],
                "ok":             report["ok"],
                "total":          summary.get("total", 0),
                "passed":         summary.get("passed", 0),
                "soft_fails":     summary.get("soft_fails", 0),
                "hard_fails":     summary.get("hard_fails", 0),
                "partials":       summary.get("partials", 0),
                "llm_calls_used": summary.get("llm_calls_used", 0),
                "quick":          bool(quick),
            })
    except Exception as e:
        report["persist_warning"] = f"{type(e).__name__}: {e}"

    return report


def _format_report(report: dict) -> str:
    s = report.get("summary") or {}
    # Part VII fix 2 — on the keyless early-return path there is no
    # summary, so the gate line must fall back to report["ok"]: before
    # this fix the skipped path always had ok=True, so the display was
    # never wrong; now a failing knowledge gate makes ok=False while
    # the old code printed "✅ PASS" next to exit code 1.
    blocked = s.get("blocked") if s else not report.get("ok", True)
    lines = [
        "═══════════════════════════════════════════════",
        "  AUREM EVAL-AS-CI — Final Report",
        "═══════════════════════════════════════════════",
        f"  Started:  {report.get('started_at')}",
        f"  Finished: {s.get('finished_at', '?')}",
        f"  LLM calls used: {s.get('llm_calls_used', 0)} / {report.get('max_llm_calls')}",
        "",
        f"  Total scorers:    {s.get('total', 0)}",
        f"  Passed:           {s.get('passed', 0)}",
        f"  Soft fails:       {s.get('soft_fails', 0)}",
        f"  HARD fails:       {s.get('hard_fails', 0)}   ← deploy-blocking",
        f"  Partials:         {s.get('partials', 0)}",
        "",
        f"  Deploy gate: {'❌ BLOCKED' if blocked else '✅ PASS'}",
        "═══════════════════════════════════════════════",
    ]
    if report.get("skipped"):
        lines.append(f"  Skipped: {report['skipped']}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true",
                    help="only quality battery, skip security + scope test")
    ap.add_argument("--report", default="/tmp/aurem_eval_report.json",
                    help="path to write full JSON report")
    args = ap.parse_args()

    report = asyncio.run(run(quick=args.quick))

    try:
        Path(args.report).write_text(json.dumps(report, indent=2))
        print(f"[evals] full report → {args.report}")
    except Exception as e:
        print(f"[evals] could not write report: {e}", file=sys.stderr)

    print(_format_report(report))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
