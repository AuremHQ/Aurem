"""
services/loop_engine_plan.py — P1H extraction (2026-11-25, ORA audit).

The plan-phase LLM adapter from services/loop_engine.py, moved out
verbatim (zero logic changes): `_generate_plan()` plus the two names
it is the sole owner/user of (`_CostCapPaused`, `PLAN_LLM_TIMEOUT_S`).

Why this cut (full analysis in p1h/FIX-REPORT.md):
  * a single top-level function with exactly ONE call site
    (`LoopEngine._do_plan`);
  * no `self`, no `_LIVE` registry, no Mongo writes of its own;
  * touches neither the `_parl.heal` call site (findings lane), the
    mode threading, nor the snapshot/push paths (part13 lane);
  * every heavy dependency is a lazy import inside the function, so
    importing this module stays cheap.

`services/loop_engine.py` re-exports all three names, so existing
call sites (`_do_plan`, `start()`'s `_CostCapPaused` handler,
`_do_execute`'s raise) keep resolving them unchanged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)


def _ac_prompt_block() -> str:
    # AC REGISTRY gate (2026-12-31): prompt contract registry module
    # se hi banta hai taaki prompt/validator drift na karein.
    from services.ac_registry import planner_prompt_block
    return planner_prompt_block()


# Iter 349 — Hard timeout on the plan-phase LLM call itself. The 120s
# phase budget covers graph refresh + repo map + LLM, but a hung LLM
# call was eating the whole budget and the user stared at
# "Generating plan…" for 90+ s (PROD P0). 30s is generous for a
# plan-only JSON response; on breach we fail FAST with a clear message
# instead of silently burning the full phase budget.
PLAN_LLM_TIMEOUT_S = int(os.environ.get("PLAN_LLM_TIMEOUT_S", "30"))


def _parse_plan_content(content: str) -> Optional[dict]:
    """Extract the plan JSON object from a planner reply.

    2026-12-30 live P0: strict json.loads on the whole reply meant any
    prose/fence around the JSON (or an empty provider reply) became a
    fabricated 1-bullet / 0-file plan card; Approve then executed
    nothing. Tolerate fences and surrounding prose by scanning for the
    first balanced {...} object (string/escape aware) that parses to a
    dict. Returns None when no JSON object exists — the caller must
    surface that as an error, never invent an approvable empty plan.
    """
    text = (content or "").strip()
    if not text:
        return None
    try:
        plan = json.loads(text)
        return plan if isinstance(plan, dict) else None
    except (json.JSONDecodeError, TypeError):
        pass
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        plan = json.loads(text[start:i + 1])
                    except (json.JSONDecodeError, TypeError):
                        break
                    return plan if isinstance(plan, dict) else None
        start = text.find("{", start + 1)
    return None


class _CostCapPaused(Exception):
    """2026-08 hardening (F2) — raised when the G13 LLM cost cap blocks
    a call mid-loop. Caught in start() and _do_execute() to PAUSE (not
    fail) the loop — "blocked ≠ failed" (C4) applied to budget. Additive
    only; does not change any other exception's handling."""
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class PlanModelError(RuntimeError):
    """The model's reply was not a usable plan. The detail is for logs only."""


UNCLEAR_PLAN_MESSAGE = "I couldn't make a clear plan. Nothing was changed. Try again."


def plan_failure_message(e: Exception) -> str:
    """What the user reads when planning fails. Nothing is written in PLAN."""
    if isinstance(e, PlanModelError) or not isinstance(e, RuntimeError):
        return UNCLEAR_PLAN_MESSAGE
    # Timeouts and provider errors carry a useful, already user-facing reason.
    text = str(e)
    if not text.startswith("Plan generation failed"):
        text = f"Plan generation failed: {text}"
    return f"{text} Nothing was changed."


async def _generate_plan(user_id: str, project_id: Optional[str],
                         user_message: str) -> dict:
    """Call the existing LLM to produce a structured plan.  Returns a
    dict with: title, files_to_change (list of paths), bullets (list
    of strings), estimated_time.

    Iter 212m-116 — Inject a COMPACT repo map (file paths + symbols +
    imports per file, no raw content) into the planner system prompt
    when a graph exists. Reduces planner token cost ~60% on
    repo-aware projects without losing the signal needed to pick the
    right files.

    Iter 322 — Latency profiling. Live incident loop_678eea28436c4e
    took 21.6s to plan a one-line README edit. Record per-segment
    timings (graph refresh vs repo map read vs LLM call) so the
    speed-diagnostic dashboard can identify where the wall-clock
    actually goes. Returned as `plan['_profile']` — callers stash
    it into loop_run_log under kind='plan_latency_profile'.
    """
    import time as _time
    from services.llm import call_llm_with_meta

    _known_paths = None  # repo-map file list for the plan linter

    _t0 = _time.monotonic()
    _profile: dict = {
        "graph_refresh_s":  0.0,
        "repo_map_read_s":  0.0,
        "llm_call_s":       0.0,
        "json_parse_s":     0.0,
        "total_s":          0.0,
        "graph_refreshed":  False,
        "repo_map_present": False,
    }

    # Inject the compact repo map if available (cheap — single DB read).
    # Iter 212m-117 — Auto-refresh stale graphs (>30 min old) before
    # building the map so the planner always sees the current state of
    # the user's repo. Incremental build (iter 113) means an unchanged
    # repo costs ZERO new LLM tokens to refresh — just a regex pass +
    # blob_sha diff. Best-effort: a refresh failure must NOT block plan.
    repo_map_block = ""
    try:
        from cto_services.db import get_db
        from services.repo_map import build_repo_map
        db = get_db()
        # Stale-check the graph; if >30 min old, rebuild silently.
        if db is not None and project_id:
            try:
                from services.graph_builder import build_graph
                import time as _time
                prior = await db.project_graphs.find_one(
                    {"project_id": project_id, "user_id": user_id},
                    {"_id": 0, "built_at": 1},
                )
                age = _time.time() - (
                    (prior or {}).get("built_at") or 0
                ) if prior else float("inf")
                if (not prior) or age > 30 * 60:
                    proj = await db.cto_projects.find_one(
                        {"project_id": project_id, "user_id": user_id},
                        {"_id": 0, "github_owner": 1, "github_repo": 1,
                         "github_branch": 1, "github_token": 1,
                         "auth_method": 1, "installation_id": 1, "user_id": 1},
                    )
                    if proj and proj.get("github_owner") and proj.get("github_repo"):
                        # 2026-02-11 · Phase 3b (Bug 2 fix) — App-installed projects.
                        # 2026-06 PAT-removal — App-only.
                        from services.pat_vault import get_repo_token_or_error
                        tok, _g_err, _ = await get_repo_token_or_error(proj)
                        if tok:
                            logger.info(
                                "[plan] graph stale (age=%.0fs) — rebuilding silently",
                                age if age != float("inf") else -1,
                            )
                            _t_gr0 = _time.monotonic()
                            await build_graph(
                                db=db, project_id=project_id, user_id=user_id,
                                gh_token=tok,
                                gh_owner=proj["github_owner"],
                                gh_repo=proj["github_repo"],
                                branch=proj.get("github_branch") or "main",
                            )
                            _profile["graph_refresh_s"] = round(
                                _time.monotonic() - _t_gr0, 3,
                            )
                            _profile["graph_refreshed"] = True
                        else:
                            # 2026-08-27 · Journey Watch investigation Finding 2
                            # (secondary): this branch used to be a true silent
                            # no-op — no log, no signal, indistinguishable from
                            # "graph was already fresh". This is the confirmed
                            # gate that (combined with the admin display bug,
                            # fixed separately) explained the 0%-graph figure.
                            logger.warning(
                                "[plan] graph build skipped for project=%s user=%s: "
                                "no usable GitHub token (%s)",
                                project_id, user_id, _g_err or "unknown",
                            )
                    elif proj is not None:
                        logger.warning(
                            "[plan] graph build skipped for project=%s user=%s: "
                            "project missing github_owner/github_repo",
                            project_id, user_id,
                        )
            except Exception as e:                          # noqa: BLE001
                logger.debug("[plan] silent graph refresh skipped: %r", e)
        _t_rm0 = _time.monotonic()
        rm = await build_repo_map(db, project_id, user_id)
        _known_paths = rm.get("paths") or None
        _profile["repo_map_read_s"] = round(
            _time.monotonic() - _t_rm0, 3,
        )
        if rm.get("has_map"):
            repo_map_block = (
                "\n\n--- COMPACT REPO MAP ({n} files, {c} chars) ---\n"
                "Each line: <path> [<layer>] · symbols: ... · imports: ... · // <desc>\n"
                "Use this to pick exact files to change. Do NOT invent paths.\n\n"
                "{m}\n"
                "--- END REPO MAP ---\n"
            ).format(n=rm["file_count"], c=rm["char_count"], m=rm["map_text"])
            _profile["repo_map_present"] = True
            logger.info(
                "[plan] injected repo map: %d files, %d chars",
                rm["file_count"], rm["char_count"],
            )
    except Exception as e:                              # noqa: BLE001
        logger.debug("[plan] repo map injection skipped: %r", e)

    from services.identity import OR_IDENTITY
    sys_msg = (
        # 2026-08 · Naming & Identity Canon PR — identity line now
        # sourced from services/identity.py::OR_IDENTITY (the SAME
        # constant orchestrator.py's chat persona uses) instead of a
        # hand-written "You are ORA, an AI CTO" opener.
        OR_IDENTITY + "  The user is in Loop Mode and needs a "
        "PLAN ONLY (no code).  Respond with strict JSON:\n"
        '{\n'
        '  "title": str (3-7 words),\n'
        '  "files_to_change": [list of paths you will touch],\n'
        '  "bullets":         [3-7 short numbered steps],\n'
        '  "estimated_time":  str (e.g. "~3 minutes"),\n'
        + _ac_prompt_block() + '\n'
        '}\n'
        "Return ONLY the JSON object — no markdown, no commentary."
        + repo_map_block
    )
    # Iter 349 — hard 30s cap on the LLM call itself so a hung provider
    # fails fast with a clear message instead of eating the 120s phase
    # budget while the user watches "Generating plan…" (PROD P0).
    # 2026-12-30 live: planner non-JSON / empty / zero-file plans for a
    # code-fix task failed (or were labelled read-only) with NO retry.
    # One repair retry: tell the model exactly what was wrong and ask
    # again for strict JSON with the real files. Cost-cap never retries.
    from services.interaction_contract import forbids_writes
    from services.loop_intent import detect_read_only_intent

    _no_write = forbids_writes(user_message)
    _is_read_only = _no_write or detect_read_only_intent(user_message)[0]
    plan = None
    _repair = ""
    for _attempt in range(2):
        try:
            meta = await asyncio.wait_for(
                call_llm_with_meta(sys_msg, user_message + _repair,
                                   review_mode="pro",
                                   mode="loop_plan",
                                   feature="Loop Planning"),
                timeout=PLAN_LLM_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"Plan LLM call timed out after {PLAN_LLM_TIMEOUT_S}s — the "
                "model didn't respond in time. Try again, or rephrase with a "
                "shorter request."
            )
        if isinstance(meta, dict) and meta.get("error_code") == "COST_CAP_REACHED":
            raise _CostCapPaused(meta.get("error") or "Monthly task budget reached.")
        _profile["llm_call_s"] = round(
            _time.monotonic() - _t0 - _profile["graph_refresh_s"]
            - _profile["repo_map_read_s"], 3,
        )
        _problem = None
        _provider_failed = False
        if isinstance(meta, dict) and meta.get("ok") is False:
            _provider_failed = True
            _problem = ("Plan generation failed: "
                        + str(meta.get("error") or "the model provider returned an error")
                        + " Try again shortly.")
        else:
            content = ((meta or {}).get("content") or "").strip()
            if not content:
                _problem = ("ORA did not get an answer back. Nothing was changed. "
                            "Please try again in a moment.")
            else:
                _t_jp0 = _time.monotonic()
                plan = _parse_plan_content(content)
                _profile["json_parse_s"] = round(_time.monotonic() - _t_jp0, 3)
                if plan is None:
                    _problem = ("ORA could not make a clear plan from that request. "
                                "Nothing was changed. Try again, or write it in "
                                "shorter, simple words.")
                elif (not _is_read_only and _attempt == 0
                      and not (plan.get("files_to_change") or [])):
                    # A code-fix task with zero files is not a read-only
                    # report — the planner missed the files. Repair once;
                    # a second zero-file plan is accepted as-is below.
                    _problem = "zero_files_for_action_task"
                    plan = None
                else:
                    # AC REGISTRY gate (2026-12-31): Lead sirf registry
                    # check types emit kare; type na ho / registry se
                    # bahar / manual cap se zyada = plan planning me hi
                    # reject (ek repair retry ke baad). Read-only plan
                    # bhi typed AC dega (file_exists/grep_count chalega).
                    from services.ac_registry import (
                        validate_acceptance_criteria as _validate_ac,
                        ground_criteria as _ground_ac,
                    )
                    plan["acceptance_criteria"] = _ground_ac(plan.get("acceptance_criteria"), plan.get("files_to_change"))
                    _ac = _validate_ac(plan.get("acceptance_criteria"))
                    if not _ac["ok"]:
                        _problem = (
                            "Plan rejected: acceptance criteria are not "
                            "machine-checkable — "
                            + "; ".join(_ac["errors"][:4])
                            + ". Har AC ko registry check type do "
                            "(tests_pass/file_exists/file_sha/command_exit/"
                            "http_status/grep_count/metric_threshold/"
                            "json_schema; manual max 2).")
                        plan = None
                    else:
                        # Plan linter (PLAN_LINT off|warn|enforce, default off).
                        from services import plan_linter as _pl
                        _lm = _pl.mode()
                        if _lm != "off":
                            _lr = _pl.lint_plan(plan, known_paths=_known_paths)
                            plan["_lint"] = _lr
                            if _lm == "enforce" and not _lr["ok"]:
                                _problem = ("Plan linter rejected: "
                                            + "; ".join(_lr["errors"][:4]))
                                plan = None
        if _problem is None:
            break
        if _attempt == 1:
            if _problem == "zero_files_for_action_task":
                plan = _parse_plan_content(content) or {}
                # Zero-file plan accept hota hai, par AC gate bypass
                # nahi hoga — typed AC phir bhi chahiye.
                from services.ac_registry import (
                    validate_acceptance_criteria as _validate_ac,
                    ground_criteria as _ground_ac,
                )
                plan["acceptance_criteria"] = _ground_ac(plan.get("acceptance_criteria"), plan.get("files_to_change"))
                _ac = _validate_ac(plan.get("acceptance_criteria"))
                if not _ac["ok"]:
                    raise PlanModelError(
                        "Plan rejected: acceptance criteria are not "
                        "machine-checkable — "
                        + "; ".join(_ac["errors"][:4]))
                break
            raise (RuntimeError if _provider_failed else PlanModelError)(_problem)
        _repair = ("\n\nREPAIR: your previous reply was not a usable plan "
                   "(not strict JSON, empty, no files_to_change for a "
                   "code-fix task, or acceptance_criteria missing/not "
                   "typed with registry check types). Problem: "
                   + str(_problem)[:600]
                   + " Reply with ONLY the strict JSON object described "
                   "above, including the exact files_to_change and typed "
                   "acceptance_criteria.")
    if plan is None:
        raise PlanModelError("ORA could not make a clear plan. Nothing was changed. Please try again.")
    plan.setdefault("title", "Plan")
    if not isinstance(plan.get("files_to_change"), list) or _no_write:
        plan["files_to_change"] = []
    # Server decides this, never the model's own reply.
    plan["read_only"] = _no_write
    if not isinstance(plan.get("bullets"), list):
        plan["bullets"] = [str(plan["bullets"])] if plan.get("bullets") else []
    plan.setdefault("estimated_time", "?")
    _profile["total_s"] = round(_time.monotonic() - _t0, 3)
    # Attach the profile so the caller (`_do_plan`) can persist it.
    if isinstance(plan, dict):
        plan["_profile"] = _profile
    logger.info(
        "[plan] LATENCY PROFILE — total=%.2fs · graph=%.2fs · "
        "repo_map=%.2fs · llm=%.2fs · json=%.2fs · "
        "refreshed=%s · map_present=%s",
        _profile["total_s"], _profile["graph_refresh_s"],
        _profile["repo_map_read_s"], _profile["llm_call_s"],
        _profile["json_parse_s"], _profile["graph_refreshed"],
        _profile["repo_map_present"],
    )
    return plan
