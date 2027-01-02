"""
loop_execute.py — Iter 212m-112 (parallel + bounded per-file timeouts)

Real EXECUTE phase implementation for the LoopEngine.

Iter 212m-109 originally generated files SERIALLY which meant 6 files ×
~25s each easily blew the 120s phase budget the user reported as:

    Step 2 / 5 — Execute   Executing — 6 file(s) planned…
    Failed   Phase execute exceeded 120s budget.

Iter 212m-112 changes:
  • Files generated CONCURRENTLY (asyncio.Semaphore(3)) so 6 files run
    in 2 batches of 3 — total ~2× LLM latency instead of 6×.
  • PER-FILE timeout (default 60 s) so one slow file can't drag the
    whole batch past the engine's phase budget.
  • PARTIAL success — if some files succeed and others time out, we
    still return the successful set; the engine logs the misses and
    can self-heal them in VERIFY.

Flow per file:
  1. Fetch CURRENT content from GitHub via github_api_writer.fetch_file
  2. Ask the LLM to rewrite it per the user's task + approved plan
  3. Strip code fences from the LLM response
  4. Yield {path, content}

Returns the engine-friendly [{path, content}] list (possibly empty if
EVERY file failed — the engine handles that with `_fail("execute", ...)`).
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger("aurem-dev.loop_execute")


# ── Configurable runtime knobs (env-overridable for ops) ───────────────
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (ValueError, TypeError):
        return default


# Per-file LLM+fetch timeout. With LLM_HTTP_TIMEOUT_S=25 + GitHub fetch
# ~3 s, 60 s leaves plenty of headroom for one retry.
PER_FILE_TIMEOUT_S = _env_int("LOOP_EXECUTE_PER_FILE_TIMEOUT_S", 60)
# Concurrent LLM calls. Conservative default — OpenRouter accepts more
# but we don't want to fan-out so wide that a single repo burst hits
# their rate limits.
MAX_PARALLEL_GENS  = _env_int("LOOP_EXECUTE_PARALLELISM",        3)


def _strip_fences(text: str) -> str:
    """Remove leading/trailing ``` fences the LLM may wrap around code."""
    s = (text or "").strip()
    if s.startswith("```"):
        nl = s.find("\n")
        if nl != -1:
            s = s[nl + 1:]
        if s.endswith("```"):
            s = s[:-3].rstrip()
    return s


async def _generate_one(
    *,
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    idx: int,
    total: int,
    path: str,
    plan: dict,
    user_message: str,
    owner: str,
    repo: str,
    branch: str,
    token: str,
    user_id: Optional[str],
) -> Optional[dict]:
    """Generate a single file. Returns {path, content} on success or
    None on any failure (timeout / empty LLM response / exception).
    Guaranteed to respect PER_FILE_TIMEOUT_S — one slow file can't
    drag the whole batch past the engine's phase budget."""
    from services.github_api_writer import fetch_file
    from services.llm import call_llm_with_meta

    async with sem:
        try:
            return await asyncio.wait_for(
                _generate_one_inner(
                    client=client, idx=idx, total=total, path=path,
                    plan=plan, user_message=user_message,
                    owner=owner, repo=repo, branch=branch, token=token,
                    user_id=user_id,
                    fetch_file=fetch_file,
                    call_llm_with_meta=call_llm_with_meta,
                ),
                timeout=PER_FILE_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "[execute] %d/%d TIMEOUT (>%ds) for %s — skipping",
                idx, total, PER_FILE_TIMEOUT_S, path,
            )
            return None
        except Exception as e:                          # noqa: BLE001
            logger.exception("[execute] %d/%d FAILED for %s: %r", idx, total, path, e)
            return None


async def _localize_change_target(
    *,
    path: str,
    current: str,
    plan: dict,
    user_message: str,
    user_id: Optional[str],
    call_llm_with_meta,
) -> Optional[dict]:
    """Iter 212m-118 — DIAGNOSE-FIRST (RepairAgent pattern, ICSE 2025).

    Before asking the LLM to rewrite the whole file, run a cheap
    "where exactly does the change need to happen?" pass. Returns
    a dict with the localized context block the rewrite LLM will
    receive in addition to the raw file:

        { line, function, snippet_start, snippet_end,
          context_block, has_localization }

    Returns None on any failure — caller falls back to full-file
    rewrite (the legacy behaviour) so a flaky localizer never
    breaks Execute.
    """
    if not current or len(current) < 100:
        return None       # tiny / empty file — context already minimal

    plan_bullets = "\n".join(
        f"- {b}" for b in (plan.get("bullets") or [])[:8]
    )
    sys = (
        "You are a code-change LOCALIZER. Given a file and a task, "
        "identify the EXACT location (line number + function/class "
        "name) where the change must be made. Return JSON only:\n"
        '{"line": int, "function": str, "reason": str}\n'
        "If the change spans multiple regions or the whole file, "
        'return {"line": 0, "function": "ENTIRE_FILE", "reason": str}.'
        " No fences, no commentary."
    )
    lines = current.splitlines()
    numbered = "\n".join(
        f"{i+1:4d} | {ln}" for i, ln in enumerate(lines[:400])
    )
    usr = (
        f"TASK: {user_message}\n\nPLAN BULLETS:\n{plan_bullets}\n\n"
        f"FILE: {path}\n"
        f"CONTENT (line-numbered, first 400 lines shown):\n"
        f"{numbered}\n\n"
        "Where should the change happen? JSON only."
    )
    try:
        meta = await call_llm_with_meta(
            system=sys, user=usr,
            max_tokens=300, mode="chat",
            user_id=user_id, review_mode="swift",
        )
    except Exception as e:                              # noqa: BLE001
        logger.debug("[execute] localizer LLM failed for %s: %r", path, e)
        return None
    raw = (meta or {}).get("content", "").strip()
    if not raw:
        return None
    # Strip fences if the model added them despite the instruction.
    if raw.startswith("```"):
        nl = raw.find("\n")
        raw = raw[nl + 1:] if nl != -1 else raw
        if raw.endswith("```"):
            raw = raw[:-3].rstrip()
    try:
        import json
        data = json.loads(raw)
    except Exception:
        logger.debug("[execute] localizer JSON parse failed for %s: %r", path, raw[:200])
        return None
    line = int(data.get("line") or 0)
    fn   = (data.get("function") or "").strip()
    if fn == "ENTIRE_FILE" or line <= 0:
        return None     # localizer says full rewrite — skip extra context
    # Collect 20 lines of context around the target.
    start = max(0, line - 11)
    end   = min(len(lines), line + 10)
    snippet = "\n".join(
        f"{i+1:4d} | {lines[i]}" for i in range(start, end)
    )
    context_block = (
        f"\n\n--- DIAGNOSE-FIRST LOCALIZATION ---\n"
        f"Target function: {fn}\n"
        f"Target line:     {line}\n"
        f"Reason:          {(data.get('reason') or '').strip()[:200]}\n\n"
        f"Surrounding context (line {start+1}..{end}):\n"
        f"{snippet}\n"
        f"--- END LOCALIZATION ---\n"
    )
    return {
        "line":          line,
        "function":      fn,
        "snippet_start": start + 1,
        "snippet_end":   end,
        "context_block": context_block,
        "has_localization": True,
    }


async def _generate_one_inner(
    *,
    client, idx, total, path, plan, user_message,
    owner, repo, branch, token, user_id,
    fetch_file, call_llm_with_meta,
):
    logger.info("[execute] %d/%d fetching %s", idx, total, path)
    current = ""
    try:
        current = await fetch_file(owner, repo, path, branch, token, strict=True) or ""
    except Exception as e:                              # noqa: BLE001
        from core.errors import (
            BinaryFileError, GitHubFileReadError, UnsupportedEncodingError,
        )
        if isinstance(e, (
            BinaryFileError, GitHubFileReadError, UnsupportedEncodingError,
        )):
            # Part B · W3 · 2026-08 — never treat a binary/legacy-
            # encoded file as "new" (that would overwrite it with
            # LLM-generated text on commit). Propagate so the caller's
            # existing `except Exception: return None` skips this file
            # cleanly instead — same contract, no new orphan crash.
            logger.warning(
                "[execute] %d/%d %s for %s — skipping (no edit "
                "attempted).", idx, total, type(e).__name__, path,
            )
            raise
        logger.exception("[execute] refusing unsafe generation after GitHub read failure for %s", path)
        raise

    # Session 6 · Item 3 (2026-07-31) — MINIMAL-EDIT FAST PATH.
    # Real-user QA: "add a one-line comment at the top of README.md"
    # was producing +36/-35 diffs because the executor unconditionally
    # asked the LLM to rewrite the entire file body. Even a well-behaved
    # model drifts whitespace/word-choice across untouched lines during
    # a full rewrite. When the request is a small-scope insert/append/
    # replace/delete, we now ask the LLM for a compact JSON operation
    # and apply it programmatically — the resulting diff is EXACTLY
    # the requested change, nothing more.
    #
    # If the surgical path returns `None` (LLM says "not expressible",
    # JSON is malformed, op doesn't apply cleanly, or the request isn't
    # trivial in the first place), we transparently fall through to
    # the existing full-rewrite path. Zero regression risk.
    #
    # P1 L5 — `surgical_ran` tracks whether the surgical LLM call
    # actually COMPLETED (not merely "was attempted"). When it did, it
    # already read the whole file + task once — the diagnose-first
    # LLM pass below would re-read the same inputs for a 20-line
    # pointer the rewrite prompt already contains in full, so it is
    # skipped (see the localize block). A surgical call that FAILS
    # verifies nothing, so it does NOT set the flag and localize
    # still runs; a non-trivial request makes no surgical call at
    # all, so localize still runs there too. Worst case drops from 3
    # LLM calls/file (surgical + localize + rewrite) to 2; a surgical
    # success stays 1 call (early return below, unchanged).
    surgical_ran = False
    if current:  # Skip for new files — full rewrite is the right path.
        try:
            from services.minimal_edit import try_minimal_edit
            _surgical_completed: list = []

            async def _surgical_llm(*args, **kwargs):
                res = await call_llm_with_meta(*args, **kwargs)
                _surgical_completed.append(True)
                return res

            surgical = await try_minimal_edit(
                user_message=user_message,
                plan=plan,
                path=path,
                current=current,
                user_id=user_id,
                call_llm_with_meta=_surgical_llm,
            )
            surgical_ran = bool(_surgical_completed)
            if surgical:
                logger.info(
                    "[execute] %d/%d SURGICAL EDIT for %s "
                    "(op=%s, ∆bytes=%+d)",
                    idx, total, path, surgical["op"].get("op"),
                    len(surgical["content"]) - len(current),
                )
                return {"path": path, "content": surgical["content"]}
        except Exception as _e:                          # noqa: BLE001
            # Never let the fast path failure break the full-rewrite
            # fallback — this is optimisation, not required correctness.
            logger.debug(
                "[execute] minimal-edit path errored for %s: %r "
                "(falling back to full rewrite)", path, _e,
            )

    # Iter 212m-118 — DIAGNOSE-FIRST. Cheap "where exactly?" pass before
    # the rewrite. Best-effort; None on failure → full-file rewrite path.
    # P1 L5 — SKIPPED when the surgical LLM call already ran above
    # (`surgical_ran`): the first call already verified the request
    # against the full file, so this second pass is a redundant
    # re-verification of the same inputs. The rewrite prompt below
    # already carries the entire file + plan, so the rewrite model can
    # locate the target itself. Non-trivial requests (surgical never
    # ran) still get the localize pass, unchanged.
    localization_block = ""
    if surgical_ran:
        logger.debug(
            "[execute] skipping diagnose-first localize for %s — "
            "surgical LLM call already ran", path,
        )
    else:
        try:
            loc = await _localize_change_target(
                path=path, current=current, plan=plan,
                user_message=user_message, user_id=user_id,
                call_llm_with_meta=call_llm_with_meta,
            )
            if loc and loc.get("has_localization"):
                localization_block = loc["context_block"]
                logger.info(
                    "[execute] localized %s → fn=%s line=%d (lines %d..%d)",
                    path, loc["function"], loc["line"],
                    loc["snippet_start"], loc["snippet_end"],
                )
        except Exception as e:                              # noqa: BLE001
            logger.debug("[execute] diagnose-first skipped for %s: %r", path, e)

    sys_msg = (
        "You are ORA, an AI engineer. The user gave a task and an "
        "approved plan. Rewrite the entire file content to satisfy "
        "the task. Return ONLY the complete final file content. "
        "Do not add commentary. Do not wrap in code fences. "
        "Preserve any existing functionality that the task does NOT "
        "explicitly change. If the file is empty (new file), produce "
        "a sensible initial version. When a DIAGNOSE-FIRST "
        "LOCALIZATION block is provided, focus your edits on the "
        "indicated function/line — keep the rest byte-identical.\n\n"
        # ── Iter 318 · Bug 1a — explicit placeholder / elision ban ──
        # Live incident loop_678eea28436c4e: the LLM interpreted "keep "
        # "the rest byte-identical" as permission to emit "
        # "`[Rest of existing README content remains unchanged...]` "
        # "as the actual file body, wiping >90% of the README. "
        # "The ban must be stated in the LLM's own vocabulary."
        "STRICT: No elision. No placeholders. Do not use "
        "'[Rest of ... unchanged]', '... unchanged', '<!-- snip -->', "
        "'// ... unchanged', '# ...', or ANY marker meaning "
        "'skipped for brevity'. If you do not intend to modify a "
        "line, INCLUDE THE LINE VERBATIM. The output MUST be the "
        "complete final file body ready to write to disk — never "
        "a diff, never a summary, never a placeholder."
    )
    # Iter 212m-190 (Directive Session 1 · Part A) — inject the
    # generation-time safety rules manifest so the model sees exactly
    # what Vanguard / Bug Hunt / Health / HTTP-headers / Docker CIS
    # will scan against post-hoc. This is additive prevention — the
    # post-execute Full Scan still runs, but shifting rules forward
    # reduces the finding volume the scan has to catch.
    try:
        from services import generation_rules as _gen_rules
        if not _gen_rules.already_injected(sys_msg):
            _manifest = _gen_rules.build_condensed_manifest()
            if _manifest:
                sys_msg = sys_msg + "\n\n" + _manifest
    except Exception as _gen_err:  # noqa: BLE001
        # Manifest failure must never block a Loop-Mode execute call —
        # the scanners are the safety net either way.
        logger.debug("[execute] generation_rules injection skipped: %r", _gen_err)
    plan_bullets = "\n".join(
        f"- {b}" for b in (plan.get("bullets") or [])[:12]
    )
    user_msg = (
        f"USER REQUEST:\n{user_message}\n\n"
        f"APPROVED PLAN:\n{plan.get('title', '')}\n{plan_bullets}\n\n"
        f"FILE PATH: {path}\n"
        f"{localization_block}"
        f"\n--- CURRENT CONTENT ({len(current)} bytes) ---\n"
        f"{current}\n"
        f"--- END CURRENT CONTENT ---\n\n"
        "Return the complete new content for this file. No fences. "
        "No commentary. Just the file content as it should be written."
    )
    logger.info("[execute] %d/%d calling LLM for %s", idx, total, path)
    meta = await call_llm_with_meta(
        system=sys_msg, user=user_msg,
        max_tokens=4000, mode="code",
        user_id=user_id, review_mode="pro",
    )
    content = _strip_fences((meta or {}).get("content", ""))
    if not content:
        logger.warning("[execute] LLM returned empty content for %s", path)
        return None
    logger.info("[execute] %d/%d generated %d bytes for %s", idx, total, len(content), path)
    return {"path": path, "content": content}


async def generate_files(
    *,
    plan: dict,
    user_message: str,
    owner: str,
    repo: str,
    branch: str,
    token: str,
    user_id: Optional[str] = None,
) -> list[dict]:
    """Generate concrete file content for every path in the plan,
    CONCURRENTLY with a semaphore-bounded fan-out and a per-file
    timeout so a single slow file can't blow the engine's budget.

    Returns a list of `{path, content}` for the engine to feed into
    LoopEngine.submit_files() and then commit via SHIP. Partial
    success is acceptable — the engine reports the misses to VERIFY
    which can self-heal them.
    """
    paths: list[str] = list((plan or {}).get("files_to_change") or [])
    if not paths:
        logger.warning("[execute] plan has no files_to_change — nothing to generate")
        return []

    logger.info(
        "[execute] generating %d file(s) for %s/%s@%s "
        "(parallelism=%d, per-file timeout=%ds)",
        len(paths), owner, repo, branch,
        MAX_PARALLEL_GENS, PER_FILE_TIMEOUT_S,
    )
    sem = asyncio.Semaphore(MAX_PARALLEL_GENS)

    # Single httpx client shared across all parallel fetch_file calls.
    async with httpx.AsyncClient(timeout=20.0) as client:
        tasks = [
            _generate_one(
                client=client, sem=sem,
                idx=i, total=len(paths), path=p,
                plan=plan, user_message=user_message,
                owner=owner, repo=repo, branch=branch, token=token,
                user_id=user_id,
            )
            for i, p in enumerate(paths, start=1)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=False)

    out = [r for r in results if r]
    logger.info("[execute] generated %d/%d files successfully", len(out), len(paths))
    return out
