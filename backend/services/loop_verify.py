"""
services/loop_verify.py — Iter 212m-62 (Loop Mode Phase C)

Real static-analysis verifier for the LoopEngine.  Runs ruff against
Python files and eslint against JS/TS/JSX/TSX, in a sandboxed temp
directory so user code never leaves /tmp.

API:
    verify_files([{"path": "...", "content": "..."}, ...]) -> dict
        {
          "ok":      bool,  # False only for a real code failure.
                            # A missing linter binary (rc=127) is an
                            # infra gap, not a code error: row stays
                            # ok=True with verified=False + warning,
                            # so the Loop never self-heals (rewrites)
                            # code for a tool it cannot install.
          "verified": bool,  # top-level roll-up: True only when a
                            # real linter actually ran on EVERY row.
          "unverified": [path, ...],  # rows with verified=False.
          "results": [{
              "path": str, "ok": bool, "linter": "ruff" | "eslint" | "skip",
              "verified": bool,  # Part B · W3 2026-08 (R2) — True only
                                 # when a real linter actually ran; False
                                 # for "skip" rows (unmapped extension or
                                 # linter binary missing) — an honest,
                                 # additive signal separate from `ok`
                                 # (which stays True for unmapped-
                                 # extension skips so the loop doesn't
                                 # over-block on files it simply can't
                                 # check yet; it is False for a missing
                                 # binary, B7).
              "stdout": str, "stderr": str,
          }, ...],
          "errors":  [<flattened error strings>],
        }

The verifier is INTENDED for the engine's verify phase — Phase A's
prompt-suffix path is untouched.  Returns within ~2 s for repos of
<25 files (the loop cap).  Subprocess timeouts are 8 s each.
"""
from __future__ import annotations

import ast
import asyncio
import logging
import os
import shutil
import tempfile
from typing import Optional

logger = logging.getLogger(__name__)

# Extension → linter map — Part B · W3 · 2026-08: moved to
# services/capabilities.py (R1 — single source of truth for what
# AUREM can actually verify). Imported here unchanged so every
# existing `_LINTERS.get(ext)` call site below needs zero changes.
from services.capabilities import VERIFIED_LANGUAGES as _LINTERS
_SUBPROCESS_TIMEOUT_S = 8


def _ext(path: str) -> str:
    return os.path.splitext(path or "")[1].lower()


async def _run(cmd: list[str], cwd: str, timeout: float = _SUBPROCESS_TIMEOUT_S):
    """Run a linter subprocess.

    Iter 212m-166 — CRITICAL fix: wrap `create_subprocess_exec` in a
    try/except for `FileNotFoundError` (errno 2).  When the linter
    binary is not installed on the runtime pod (`ruff`, `eslint`) the
    child process spawn raises `FileNotFoundError(2, 'No such file or
    directory')` which previously bubbled straight up through
    `_lint_one` → `verify_files` → `LoopEngine._execute()` and killed
    the entire Loop mid-Execute with the very same errno-2 message the
    founder was reporting on prod.

    Return-value contract: `(returncode, stdout_bytes, stderr_bytes)`.
    A missing binary returns rc=127; `_lint_one` reports the file
    NOT verified (verified=False + warning) but not failed — infra
    gaps must never trigger a code rewrite.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        binary = cmd[0] if cmd else "?"
        logger.warning(
            "loop_verify: linter binary %r not installed on pod — "
            "skipping lint for this file (Loop continues).",
            binary,
        )
        return 127, b"", f"linter binary '{binary}' not installed".encode()
    except OSError as e:
        # PermissionError, ENOEXEC (bad interpreter), etc.  Same
        # rationale — degrade to a skip rather than crash the Loop.
        logger.warning(
            "loop_verify: OSError spawning linter %r: %r — skipping.",
            cmd[:1], e,
        )
        return 127, b"", f"spawn failed: {e}".encode()
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(),
                                                 timeout=timeout)
    except asyncio.TimeoutError:
        with contextlib_suppress():
            proc.kill()
        return 124, b"", b"linter timed out"
    return proc.returncode, stdout, stderr


def contextlib_suppress():
    """asyncio.create_subprocess_exec returns a Process whose kill()
    raises if the child has already exited.  Tiny inline suppressor
    avoids the import dance."""
    class _S:
        def __enter__(self): return self
        def __exit__(self, *a): return True
    return _S()


async def verify_files(files: list[dict]) -> dict:
    """Lint each file in a sandboxed temp dir.  Each file gets its own
    subdir so eslint/ruff can't cross-contaminate.  Returns a structured
    report — never raises.

    Iter 212m-131 — Bug #5 fix: linters now run CONCURRENTLY behind a
    semaphore (default cap = 4) instead of one file at a time.  Old
    serial loop took up to ~40 s on a 5-file batch (subprocess timeout
    8 s each); new parallel path is bounded by the slowest single file.
    The `_run()` subprocess call already has its own timeout so a hung
    linter can't take down the whole batch.
    """
    files = [f for f in (files or [])
             if isinstance(f, dict) and f.get("path") and f.get("content") is not None]
    if not files:
        return {"ok": True, "verified": True, "unverified": [],
                "warnings": [], "results": [], "errors": []}

    sandbox = tempfile.mkdtemp(prefix="loop_verify_")
    # Cap concurrent linter subprocesses.  4 is generous for our pod
    # sizes while still cutting wall-clock dramatically on bigger
    # batches; one stuck linter only blocks itself, not its siblings.
    sem = asyncio.Semaphore(4)

    async def _lint_one(f: dict) -> tuple[dict, Optional[str]]:
        """Returns (result_row, error_line_or_None)."""
        rel = f["path"]
        ext = _ext(rel)
        if ext in (".py", ".pyi"):
            try:
                ast.parse(f["content"] or "")
            except SyntaxError as e:
                return ({"path": rel, "ok": False, "linter": "python-syntax",
                         "verified": True, "stdout": "", "stderr": f"SyntaxError: {e}"},
                        f"{rel}: SyntaxError: {e}")
        linter = _LINTERS.get(ext)
        if not linter:
            return ({
                "path":   rel,
                "ok":     True,
                "linter": "skip",
                "verified": False,   # R2 · W3 2026-08 — honest: no real check ran
                "error_code": "FILE_LANGUAGE_UNVERIFIED",
                "stdout": "",
                "stderr": f"no linter mapping for {ext or '(no ext)'}",
            }, None)
        tool, flags = linter
        safe_rel = rel.replace("..", "_").lstrip("/")
        file_dir = os.path.join(sandbox, os.path.dirname(safe_rel) or ".")
        os.makedirs(file_dir, exist_ok=True)
        disk_path = os.path.join(sandbox, safe_rel)
        try:
            with open(disk_path, "w", encoding="utf-8") as fh:
                fh.write(f["content"])
        except OSError as e:
            return ({"path": rel, "ok": False, "linter": tool,
                     "stdout": "",
                     "stderr": f"write failed: {e}"},
                    f"{rel}: write failed: {e}")
        async with sem:
            rc, so, se = await _run([tool, *flags, disk_path], cwd=sandbox)
        # rc=127 = linter binary missing on this pod (e.g. no npm,
        # so eslint can never install — Dec 24 prod: 3 Loops died
        # here). Infra gap, NOT a code error: rewriting the file
        # cannot fix a missing tool, so ok stays True and no
        # self-heal fires. Honesty is kept via verified=False,
        # error_code and the top-level `warnings`/`unverified`
        # lists — never reported as a verified pass.
        if rc == 127:
            return ({
                "path":   rel,
                "ok":     True,
                "linter": "skip",
                "verified": False,
                "error_code": "LINTER_UNAVAILABLE",
                "warning": f"linter '{tool}' not available on runtime pod (rc=127) — file not lint-verified",
                "stdout": "",
                "stderr": se.decode(errors="ignore") or f"{tool} not available on runtime pod",
            }, None)
        ok = (rc == 0)
        stdout = so.decode(errors="ignore")
        stderr = se.decode(errors="ignore")
        stdout = stdout.replace(disk_path, rel).replace(sandbox + "/", "")
        stderr = stderr.replace(disk_path, rel).replace(sandbox + "/", "")
        row = {"path": rel, "ok": ok, "linter": tool, "verified": True,
               "stdout": stdout, "stderr": stderr}
        if ok:
            return (row, None)
        # First non-empty diagnostic line — keeps the aggregated
        # error list tight even on noisy linters.
        first_err = ""
        for line in (stdout or stderr).strip().splitlines():
            line = line.strip()
            if line:
                first_err = line
                break
        return (row, f"{rel}: {first_err}" if first_err else None)

    try:
        rows = await asyncio.gather(*(_lint_one(f) for f in files))
        results = [r for r, _ in rows]
        errors  = [e for _, e in rows if e]
    finally:
        try:
            shutil.rmtree(sandbox, ignore_errors=True)
        except Exception as e:  # noqa: BLE001
            logger.debug("sandbox cleanup failed: %r", e)

    return {
        "ok":      all(r["ok"] for r in results),
        # B7 — top-level honest roll-up: True only when a real linter
        # actually ran on every row. A gate that reads only `ok` can
        # no longer mistake an all-skipped batch for a pass.
        "verified": all(r.get("verified", False) for r in results),
        "unverified": [r["path"] for r in results
                       if not r.get("verified", False)],
        "warnings": [f"{r['path']}: {r['warning']}" for r in results
                     if r.get("warning")],
        "results": results,
        "errors":  errors,
    }


# Part VI P1 — surgical diff-hunk heal (see _try_surgical_heal).
# A lint fix is usually one or two lines; asking the LLM for the
# whole file body for that re-emits (and can drift) every untouched
# line.  The surgical call is capped at 600 tokens: a whole-file
# diff cannot fit in that budget, so a truncated reply fails the
# hunk parse and falls back instead of shipping a partial file.
_SURGICAL_MAX_ERRORS = 5
_SURGICAL_MAX_TOKENS = 600

_SURGICAL_SYS = (
    "You are ORA, an AI engineer in self-heal mode.  A file you "
    "wrote failed static analysis.  Fix ONLY the reported errors.  "
    "Reply with a UNIFIED DIFF and nothing else — no commentary, "
    "no code fences, no full file body.\n\n"
    "Format (exact):\n"
    "--- a/<path>\n"
    "+++ b/<path>\n"
    "@@ -<start>,<count> +<start>,<count> @@\n"
    " <unchanged context line>\n"
    "-<removed line>\n"
    "+<added line>\n\n"
    "Rules:\n"
    "  • Include 3 lines of unchanged context before and after "
    "each change.\n"
    "  • Every '-' / ' ' line must match the CURRENT FILE exactly.\n"
    "  • The @@ counts must match the hunk body exactly.\n"
    "  • Never reproduce unchanged lines outside a hunk — that is "
    "the point of the diff.\n"
    "  • If the fix cannot be expressed as a small diff, reply "
    "with the single word: FULL-REWRITE"
)


async def _try_surgical_heal(file_obj: dict, lint_errors: list[str],
                             user_request: str,
                             user_id: Optional[str],
                             call_llm_with_meta) -> Optional[str]:
    """One LLM call for a unified-diff fix.  Returns the healed file
    body, or None when the caller should fall back to the full-file
    rewrite (too many errors, model declined, malformed diff, diff
    does not apply, or the diff changes nothing).  Never raises."""
    if len(lint_errors) > _SURGICAL_MAX_ERRORS:
        return None
    current = file_obj.get("content") or ""
    if not current:
        return None
    user_msg = (
        f"Original user request:\n{user_request}\n\n"
        f"File path: {file_obj['path']}\n\n"
        f"--- CURRENT CONTENT ---\n{current}\n"
        f"--- END CONTENT ---\n\n"
        f"--- LINT ERRORS ---\n" + "\n".join(lint_errors[:25]) +
        "\n--- END ERRORS ---\n\nReturn a unified diff only."
    )
    try:
        meta = await call_llm_with_meta(
            system=_SURGICAL_SYS, user=user_msg,
            max_tokens=_SURGICAL_MAX_TOKENS, mode="code",
            user_id=user_id, review_mode="pro",
            feature="Self-Heal Retry",
        )
    except Exception as e:                              # noqa: BLE001
        logger.debug("surgical self_heal LLM failed for %s: %r",
                     file_obj.get("path"), e)
        return None
    raw = ((meta or {}).get("content") or "").replace("\r\n", "\n").strip("\n")
    if not raw or raw == "FULL-REWRITE":
        return None
    # Strip stray fences if the model added them despite the instruction.
    # NOTE: strip newlines only — .strip() would eat a trailing
    # whitespace-only context line (" ") and break the hunk counts.
    if raw.startswith("```"):
        first_nl = raw.find("\n")
        raw = raw[first_nl + 1:] if first_nl != -1 else raw
        if raw.endswith("```"):
            raw = raw[:-3].rstrip("\n")
    from services.diff_hunk import apply_unified_diff
    healed = apply_unified_diff(current, raw)
    if healed is None or healed == current or not healed.strip():
        return None
    logger.info(
        "[self-heal] surgical diff applied for %s (∆bytes=%+d)",
        file_obj.get("path"), len(healed) - len(current),
    )
    return healed


_AUTOFIX_CODES = ("F401", "I001", "W291", "W293", "F541")
def apply_ruff_autofix(content: str, errors) -> str | None:
    """Deterministic ruff --fix for safe codes; no LLM heal needed."""
    err = "\n".join(str(e) for e in (errors or []))
    if not any(c in err for c in _AUTOFIX_CODES):
        return None
    import subprocess
    try:
        r = subprocess.run(["ruff", "check", "--fix", "--select",
                            ",".join(_AUTOFIX_CODES), "--stdin-filename", "x.py", "-"],
                           input=content, text=True, capture_output=True, timeout=8)
        out = r.stdout
    except Exception:
        out = ""
    if out and out != content:
        try:
            ast.parse(out); return out
        except SyntaxError:
            return None
    # Fallback: strip trailing whitespace (W291/W293) without ruff binary.
    fixed = "\n".join(line.rstrip() for line in content.splitlines()) + ("\n" if content.endswith("\n") else "")
    return fixed if fixed != content else None

async def self_heal(file_obj: dict, lint_errors: list[str],
                    user_request: str,
                    user_id: Optional[str] = None,
                    call_llm_with_meta=None) -> Optional[str]:
    """Ask the LLM to fix the lint errors in `file_obj['content']`.
    Returns the new content string, or None if the model refuses /
    can't parse.  The engine calls this up to 2 times before
    surfacing to the user (G1).

    Part VI P1 — tries a surgical unified-diff heal FIRST: a
    one-line lint fix must not rewrite the whole file.  The diff is
    applied programmatically, so every line outside the hunk stays
    byte-identical.  Any surgical failure falls through to the
    existing full-file rewrite below, unchanged.

    `call_llm_with_meta` is injectable for tests; production passes
    None and the lazy import below runs, as before.
    """
    _fixed = apply_ruff_autofix(file_obj.get("content") or "", lint_errors)
    if _fixed is not None:
        return _fixed
    if call_llm_with_meta is None:
        from services.llm import call_llm_with_meta
    # Surgical first — a failed attempt costs one small (600-token)
    # call and falls back; a hit saves the full rewrite entirely.
    healed = await _try_surgical_heal(
        file_obj, lint_errors, user_request, user_id, call_llm_with_meta,
    )
    if healed is not None:
        return healed
    sys_msg = (
        "You are ORA, an AI engineer in self-heal mode.  A file you "
        "wrote failed static analysis.  Rewrite ONLY the file content "
        "to fix the reported errors.  Do not add commentary.  Do not "
        "wrap in code fences.  Preserve all existing functionality "
        "that wasn't responsible for the failure."
    )
    user_msg = (
        f"Original user request:\n{user_request}\n\n"
        f"File path: {file_obj['path']}\n\n"
        f"--- CURRENT CONTENT ---\n{file_obj['content']}\n"
        f"--- END CONTENT ---\n\n"
        f"--- LINT ERRORS ---\n" + "\n".join(lint_errors[:25]) +
        "\n--- END ERRORS ---\n\nReturn the corrected file content only."
    )
    try:
        # P0 audit fix (2026-11-25, B2) — was a literal
        # `max_tokens=2500`, which truncated rewrites of large files
        # mid-syntax (the model must reproduce the WHOLE file). Raised
        # to 32,000, the same ceiling Parliament councils already
        # request (core/parliament/councils.py caps at 32_000); the
        # per-mode clamp that used to sit underneath this is gone too
        # (services/llm/_meta.py, B1), so the request now reaches the
        # provider, which enforces its own model maximum.
        meta = await call_llm_with_meta(
            system=sys_msg, user=user_msg,
            max_tokens=32000, mode="code",
            user_id=user_id, review_mode="pro",
            feature="Self-Heal Retry",
        )
        out = (meta or {}).get("content", "").strip()
        # Strip stray fences.
        if out.startswith("```"):
            first_nl = out.find("\n")
            if first_nl != -1:
                out = out[first_nl + 1:]
            if out.endswith("```"):
                out = out[:-3].rstrip()
        return out if out else None
    except Exception as e:                              # noqa: BLE001
        logger.warning("self_heal failed for %s: %r", file_obj.get("path"), e)
        return None
