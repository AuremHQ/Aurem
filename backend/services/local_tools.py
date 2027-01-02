"""
services/local_tools.py — First-party tools for AUREM orchestrator.

Iter 35 — Major upgrade to close the Emergent capability gap:

NEW TOOLS ADDED:
  read_repo_file      → read single file (existed)
  read_repo_files     → read UP TO 6 files IN PARALLEL (new — asyncio.gather)
  list_repo_files     → list repo tree, filterable by path/extension (new)
  search_repo         → grep pattern across all files in repo (new)
  read_multiple_lines → read specific line ranges from multiple files (new)

These 4 new tools bring AUREM from 1 local tool to 5, closing the
biggest practical gap vs Emergent (which can read 20 files at once via
mcp_view_bulk + mcp_glob_files pattern).

With parallel reads: a 6-file security fix that previously needed 6 tool
call iterations (6 × ~30s = 3 min wait) now takes 1 iteration (~30s).
"""
from __future__ import annotations

import asyncio
import fnmatch
import logging
import posixpath
import re
import time
from typing import Optional

from cto_services.db import get_db
from .repo_context import _fetch_file as _gh_fetch_file
from .repo_context import GithubAuthError

# 2026-08-20 — shared error for the 3 tools that talk to GitHub
# directly. Gives the model an unambiguous, correct diagnosis instead
# of letting it guess ("file not found", "invalid query") when the
# real cause is a revoked App install / deleted PAT / expired OAuth.
def _github_access_revoked_error(owner: str, repo: str, status_code: int) -> dict:
    return {
        "ok": False,
        "error": (
            f"❌ GITHUB ACCESS REVOKED (HTTP {status_code}) for "
            f"{owner}/{repo}. This is NOT a missing file and NOT an "
            f"AUREM/auremcto.com API problem — GitHub itself rejected "
            f"the request. The user (or someone on their GitHub org) "
            f"has revoked the GitHub App installation, removed this "
            f"repo from it, deleted the Personal Access Token, or the "
            f"OAuth/PAT token expired. STOP calling repo tools — they "
            f"will all fail the same way until access is restored. "
            f"Tell the user clearly: 'GitHub access to {owner}/{repo} "
            f"was revoked — reconnect this repo from the project "
            f"settings (reinstall/grant the GitHub App, or add a new "
            f"token) to keep working.' Do not guess at file paths or "
            f"blame an unrelated API."
        ),
    }

# SEC-005 fix (2026-08-19) — a permissive path check (only blocking a
# leading `/` and `..`) let a filename containing shell metacharacters
# reach `orchestrator.py`'s post-edit build hook, which ran it inside
# `asyncio.create_subprocess_shell(...)` — a confirmed CRITICAL OS
# command-injection path. Reject any path outside this safe charset
# BEFORE the write (and the hook re-checks it independently too, since
# the hook's fix — argv-based subprocess, no shell — is the real lock;
# this is the deny-early defense-in-depth layer).
_UNSAFE_PATH_CHARS = re.compile(r"[^A-Za-z0-9_.\-/ ]")


def _is_safe_repo_path(path: str) -> bool:
    """True iff `path` contains only a conservative filename charset
    (letters, digits, space, dot, dash, underscore, `/`) — no shell
    metacharacters (`$`, backtick, `;`, `|`, `&`, parens, quotes,
    newlines, etc.) can ever reach a subprocess call downstream — AND
    it is repo-relative: no leading `/`, no `..` segment.

    Part XIV (c1/c2) — the helper used to pass "../x" and "/etc/x":
    `.` and `/` are in the allowed charset, so charset alone cannot
    reject traversal or absolutes. The write path already blocked
    those one line above this helper's only call site (and again in
    commit_files), so this was latent, not exploitable — but the
    helper must be safe to call standalone. Defence-in-depth: the
    segment check now lives here too.
    """
    if not path or not isinstance(path, str):
        return False
    if path.startswith("/") or ".." in path.split("/"):
        return False
    return not _UNSAFE_PATH_CHARS.search(path)

# ─── Iter 212m-152 — Mandatory syntax gate for write_repo_file ─────
# Runs `python -m py_compile` for .py, `node --check` for .js/.jsx,
# and `npx tsc --noEmit` for .ts/.tsx.  Each in a fresh tempfile so
# the project itself isn't touched.
#
# Part XIV (b1/b2) — BEHAVIOUR CHANGE, needs conscious review: this
# gate USED to fail open on EVERY tooling error ("better to ship than
# to deadlock"). It now FAILS CLOSED when the check could not run
# because the toolchain is broken — a missing checker binary
# (FileNotFoundError) or a tempfile-write failure — because those are
# persistent environment defects, not flakes: shipping unverified
# code on every write until someone notices the binary is gone is
# worse than blocking. A TIMEOUT still fails open (a slow/flaky
# check must not deadlock a commit) and TS type-only errors still
# pass (parse errors are what this gate blocks; type errors are
# Vanguard/verify's job) — BUT every skipped verification is now
# recorded on the commit result ("syntax_gate": {...}) and in
# ctx["syntax_gate_skipped"], so the ship-gate can see unverified
# code instead of it shipping silently. Pass
# allow_unverified_syntax=True in args ONLY as an explicit human
# override for a single write (same shape as the test-file lock's
# allow_test_file_change — a human maintainer sets it, the model
# must not set it on its own behalf).

# 2026-09-04 — DIAGNOSIS + FIX for the "promise-then-silence" hang.
#
# Root cause, confirmed by direct reproduction (not assumed): `npx tsc`
# spawns a 2-level-deep process tree — `npx` → `sh -c "tsc ..."` → the
# actual `node .../tsc` process. `subprocess.run(cmd, timeout=N)`'s
# internal TimeoutExpired handler calls `process.kill()` on the
# **direct child only** (`npx`) — the grandchild `node tsc` process,
# which holds the CPU and the stdout/stderr pipes, is NEVER killed and
# keeps running, orphaned, until it finishes on its own. Verified live
# in this pod: killing the `npx` Popen object left the grandchild
# `node /usr/bin/tsc ...` process alive and running 0.3s+ later
# (`pgrep -a node` still showed it). `python -m py_compile` and
# `node --check` do NOT have this problem (no shell/grandchild layer)
# — only the `npx tsc` path is vulnerable.
#
# Why this produces "promise-then-silence" across ALL requests, not
# just edits: this backend runs as a SINGLE uvicorn worker (one
# process, one event loop). Every leaked orphan `tsc` process is a
# real, separate, CPU-hungry OS process competing for the same cores
# as the event loop itself. Under real production edit traffic
# (repeated `.ts`/`.tsx` writes), these orphans accumulate — nothing
# ever reaps them — and each can run for a long time on a large/slow
# TypeScript check. Enough accumulated orphans starve the container's
# CPU, which slows down or stalls EVERY concurrent request on that one
# worker (any mode, even a simple question with no tools at all),
# matching the reported "worsened after the to_thread offload, hits
# almost every request, both modes, intermittent" pattern exactly —
# the to_thread change (2026-09-02) let MULTIPLE syntax checks run
# concurrently off the event loop, which is correct for the event loop
# but also means multiple orphans can now leak IN PARALLEL where
# before they were serialized on a single blocking call.
# Additionally: `chat_stream`'s 180s watchdog calls `worker_t.cancel()`
# on timeout, which does NOT stop an in-flight `asyncio.to_thread`
# call — asyncio task cancellation cannot reach into a
# ThreadPoolExecutor worker already running a blocking syscall. So
# even after the user sees a timeout message, the underlying orphaned
# subprocess keeps running and leaking in the background regardless.
#
# THE FIX: run every syntax-check subprocess in its OWN process group
# (`start_new_session=True`) and, on timeout, kill the WHOLE group
# with `os.killpg()` — not just the direct child. This reaches the
# grandchild `tsc` node process too, so nothing survives the timeout.
def _run_subprocess_pgkill(cmd: list[str], timeout: float):
    """Same contract as `subprocess.run(cmd, capture_output=True,
    text=True, timeout=timeout)` (returns a CompletedProcess, raises
    `subprocess.TimeoutExpired` on timeout) — except on timeout it
    kills the ENTIRE process group, not just the direct child, so a
    shell-wrapped grandchild (e.g. `npx` → `sh -c` → `node tsc`) can
    never survive and leak. See the module-level 2026-09-04 comment
    above for the full diagnosis this fixes."""
    import os
    import signal
    import subprocess

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:                              # noqa: BLE001
                pass
            proc.communicate()
        raise


def _run_syntax_check(*, content: str, file_path: str, ext: str) -> dict:
    """Returns {has_errors: bool, errors: str, skipped: bool, reason: str?}."""
    import os
    import subprocess
    import tempfile

    if not content:
        return {"has_errors": False, "errors": "",
                "skipped": True, "reason": "empty_content"}
    try:
        tmp = tempfile.NamedTemporaryFile(
            suffix=ext, mode="w", delete=False, encoding="utf-8",
        )
        tmp.write(content)
        tmp.close()
        tmp_path = tmp.name
    except Exception as e:                                # noqa: BLE001
        return {"has_errors": False, "errors": "",
                "skipped": True, "reason": f"tmp_write:{type(e).__name__}"}

    try:
        if ext == ".py":
            try:
                result = _run_subprocess_pgkill(
                    ["python", "-m", "py_compile", tmp_path], timeout=10,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError) as e:
                return {"has_errors": False, "errors": "",
                        "skipped": True,
                        "reason": f"py_check:{type(e).__name__}"}
            if result.returncode != 0:
                return {"has_errors": True,
                        "errors": (result.stderr or result.stdout or "")[:500],
                        "skipped": False}
        elif ext in (".js", ".jsx"):
            try:
                result = _run_subprocess_pgkill(
                    ["node", "--check", tmp_path], timeout=10,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError) as e:
                return {"has_errors": False, "errors": "",
                        "skipped": True,
                        "reason": f"js_check:{type(e).__name__}"}
            if result.returncode != 0:
                return {"has_errors": True,
                        "errors": (result.stderr or "")[:500],
                        "skipped": False}
        elif ext in (".ts", ".tsx"):
            # tsc may be slow; cap at 15 s and run with the frontend
            # tsconfig so JSX / module resolution match the project.
            try:
                result = _run_subprocess_pgkill(
                    ["npx", "tsc", "--noEmit", "--allowJs",
                     "--jsx", "preserve", "--target", "ES2020",
                     "--module", "esnext", "--moduleResolution", "node",
                     tmp_path], timeout=15,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError) as e:
                return {"has_errors": False, "errors": "",
                        "skipped": True,
                        "reason": f"ts_check:{type(e).__name__}"}
            if result.returncode != 0:
                # tsc surfaces errors on stdout, not stderr.
                err = (result.stdout or result.stderr or "")[:500]
                # Filter out "type errors" we don't actually care about
                # at this gate — we only block on PARSE errors (TS1xxx).
                # If the only errors are type-resolution (TS2xxx) we
                # let them through; downstream Vanguard / verify can
                # catch deeper issues.
                if "error TS1" in err:
                    return {"has_errors": True, "errors": err,
                            "skipped": False}
                # Type errors only → don't block the commit.
                return {"has_errors": False, "errors": "",
                        "skipped": True,
                        "reason": "ts_only_type_errors"}
        return {"has_errors": False, "errors": "", "skipped": False}
    finally:
        try:
            os.unlink(tmp_path)
        except Exception as _e:
            logger.debug("[silent-catch] services/local_tools.py:122 in _run_syntax_check — %r", _e)
            pass


from .web_skills import (
    WEB_TOOLS as _WEB_TOOLS,
    WEB_TOOL_SPECS as _WEB_TOOL_SPECS,
)
from .browser_tools import browser as _browser_tool
from .dev_skills import (
    DEV_TOOLS as _DEV_TOOLS,
    DEV_TOOL_SPECS as _DEV_TOOL_SPECS,
)
from .vercel_skills import (
    VERCEL_TOOLS as _VERCEL_TOOLS,
    VERCEL_TOOL_SPECS as _VERCEL_TOOL_SPECS,
)
from .context7_skills import (
    CONTEXT7_TOOLS as _CONTEXT7_TOOLS,
    CONTEXT7_TOOL_SPECS as _CONTEXT7_TOOL_SPECS,
)
from .sequential_thinking_skills import (
    SEQUENTIAL_THINKING_TOOLS as _SEQUENTIAL_THINKING_TOOLS,
    SEQUENTIAL_THINKING_TOOL_SPECS as _SEQUENTIAL_THINKING_TOOL_SPECS,
)

logger = logging.getLogger(__name__)

MAX_FILE_CHARS = 15_000   # per file — iter 212i (was 12_000)
MAX_FILES_BULK = 6        # max files in one read_repo_files call


# ── Helper: resolve project from DB ──────────────────────────────────────────

async def _resolve_project(user_id: str, project_id: str) -> dict | None:
    """Return project doc or None if not found.

    Iter 212m-169 — This helper is NOW INTERNAL to
    `services/bin_context.py::build_bin_context`.  Every tool below
    reads user+project+PAT from `ctx["bin_ctx"]` (a BINContext) via
    `_repo_ctx_from(ctx)` instead of hitting the DB directly.

    Kept for legacy code paths that still resolve a project outside
    the request-scoped BINContext (e.g. `write_repo_file` fallback,
    admin tooling).  New code MUST use BINContext.

    Iter 205 — Critical fix: `cto_projects.github_token` is stored as
    ENCRYPTED ciphertext (Fernet `v1:…`). Tool functions calling GitHub's
    API with the raw ciphertext got `401 Bad credentials`. We now decrypt
    in-place and, when the project has no PAT (e.g. OAuth-only flow),
    fall back to the user's GitHub OAuth `access_token`.

    Iter 212m-169 — REMOVED the silent auto-infer that used to pick a
    project when caller passed null/empty project_id.  Silent inference
    could route a chat about Project 1 into Project 2's PAT.  If the
    caller doesn't pass a project_id we now return None and let the
    tool raise a clean error.
    """
    if not user_id:
        return None
    db = get_db()
    if db is None:
        return None

    pid_clean = (project_id or "").strip()
    if not pid_clean or pid_clean == "home":
        return None

    proj = await db.cto_projects.find_one(
        {"project_id": pid_clean, "user_id": user_id}
    )
    if proj is None:
        return None

    # 2026-02-11 · Phase 3b (Bug 2 fix) — dual-auth credential resolution.
    # `get_repo_token(proj)` handles both PAT (decrypt) and App-install
    # (fresh installation token). Falls back to org OAuth token when
    # neither is configured (legacy pre-Iter-211 rows).
    # 2026-06 PAT-removal — App-only, no OAuth fallback.
    from services.pat_vault import get_repo_token_or_error
    token, err_code, err_detail = await get_repo_token_or_error(proj)
    if err_code:
        logger.warning("local_tools._resolve_project: App auth failed "
                       "(%s): %s", err_code, err_detail)
    proj["github_token"] = token
    return proj


def _repo_ctx_from(ctx: dict) -> Optional[dict]:
    """Iter 212m-169 — BINContext accessor for repo tools.

    Returns a normalised dict:
      {ok, owner, repo, branch, token, is_founder, bin_id, pid}
    when the caller's ctx carries a valid BINContext whose bin_id
    matches ctx["user_id"] (defence in depth: rejects a ctx that was
    mutated to a different user mid-request).

    Returns None when:
      • ctx["bin_ctx"] is missing entirely (Home casual chat surface —
        the tool must refuse cleanly with a "select a project" hint),
      • ctx["bin_ctx"].bin_id does not equal ctx["user_id"] (privilege
        violation — should never happen, log-and-reject).

    Tools should call `_repo_ctx_from(ctx)` FIRST and refuse
    immediately when it returns None.  They should NEVER fall back to
    an independent DB lookup — that's the entire point of BINContext.
    """
    bc = (ctx or {}).get("bin_ctx")
    if bc is None:
        return None
    # Cross-user guard: bin_id MUST match ctx["user_id"].  If they
    # differ, someone mutated the ctx post-build — refuse hard.
    caller_uid = (ctx or {}).get("user_id") or ""
    if getattr(bc, "bin_id", None) and caller_uid and bc.bin_id != caller_uid:
        logger.warning(
            "_repo_ctx_from: bin_ctx.bin_id=%s != ctx.user_id=%s — refusing",
            bc.bin_id, caller_uid,
        )
        return None
    if not (getattr(bc, "repo_owner", "") and getattr(bc, "repo_name", "")):
        return None
    return {
        "ok":         True,
        "owner":      bc.repo_owner,
        "repo":       bc.repo_name,
        "branch":     bc.branch or "main",
        "token":      bc.pat,
        "is_founder": bool(getattr(bc, "is_founder", False)),
        "bin_id":     bc.bin_id,
        "pid":        bc.pid,
    }


_NO_BIN_CTX_ERROR = {
    "ok": False,
    "error": (
        "No project selected. Please select a project from the sidebar "
        "and try again — repo tools cannot run against Home."
    ),
    "error_class": "no_bin_ctx",
}


def _verify_ctx(ctx: dict):
    """Iter 212m-170 — ORAContext / BINContext accessor.

    Returns the request-scoped context object (ORAContext or its
    parent BINContext) if it's present AND valid.  Returns None
    otherwise so the caller can respond with a soft tool error
    envelope (raising HTTPException from inside a tool breaks the
    orchestrator's tool-loop; tools must return dicts).

    Validity checks:
      • ctx["bin_ctx"] is a BINContext (or ORAContext subclass)
      • bin_ctx.bin_id matches ctx["user_id"] (cross-user tamper
        detection — see local_tools._repo_ctx_from for the same
        check on the repo-tool path).
      • For ORAContext with ora_boundary_active=False, the caller
        must be a founder (defence in depth against a mutated ctx).
    """
    bc = (ctx or {}).get("bin_ctx")
    if bc is None:
        return None
    caller_uid = (ctx or {}).get("user_id") or ""
    if getattr(bc, "bin_id", None) and caller_uid and bc.bin_id != caller_uid:
        logger.warning(
            "_verify_ctx: bin_ctx.bin_id=%s != ctx.user_id=%s — refusing",
            bc.bin_id, caller_uid,
        )
        return None
    # If the ORA boundary flag is deactivated, is_founder must be True.
    boundary_off = getattr(bc, "ora_boundary_active", True) is False
    if boundary_off and not bool(getattr(bc, "is_founder", False)):
        logger.warning(
            "_verify_ctx: ora_boundary_active=False but is_founder=False "
            "— refusing (boundary tamper)",
        )
        return None
    return bc

def _is_admin_ctx(ctx: dict) -> bool:
    """Return True when a tool-call context belongs to an admin.

    Fix #10 (Tier 1) - Vercel admin-gate bypass. Same admin
    mechanism as ``execute_bash`` in this module: the tool context
    carries the JWT-derived founder/admin flag as
    ``ctx["is_founder"]`` (``is_admin`` on the user record / JWT;
    auth sets ``is_admin=is_founder``), and project-scoped chats
    also carry the locked ``bin_ctx`` object, whose ``is_founder``
    flag must agree. ``ctx["is_admin"]`` is accepted as well for
    callers that pass the user-record flag directly. When a
    ``bin_ctx`` is present we defer to the stricter of the two.
    """
    if not isinstance(ctx, dict):
        return False
    if not (bool(ctx.get("is_admin")) or bool(ctx.get("is_founder"))):
        return False
    _bc = ctx.get("bin_ctx")
    if _bc is not None and not (
        bool(getattr(_bc, "is_admin", False))
        or bool(getattr(_bc, "is_founder", False))
    ):
        return False
    return True


def _slice_content(content: str, lines: list | None, max_chars: int) -> tuple[str, bool]:
    """Apply optional line-range slice, then hard-truncate. Returns (content, truncated)."""
    if isinstance(lines, list) and len(lines) == 2:
        try:
            start = max(int(lines[0]), 1)
            end   = max(int(lines[1]), start)
            content = "\n".join(content.splitlines()[start - 1:end])
        except Exception as _e:
            logger.debug("[silent-catch] services/local_tools.py:301 in _slice_content — %r", _e)
            pass
    total = len(content)
    truncated = total > max_chars
    if truncated:
        # iter 212k — surface the TOTAL char count in the marker so
        # ORA can intelligently request a narrower `lines=[start,end]`
        # slice instead of looping.
        content = (
            content[:max_chars]
            + f"\n... [truncated — {total} total chars, showing first "
            f"{max_chars}. Use lines=[start,end] arg to fetch specific "
            "sections]"
        )
    return content, truncated


# Iter 212m-4 — Chunked file-read helper. Pure (no I/O) so it can be
# unit-tested without mocking GitHub. Replaces the dumb truncate when
# `read_repo_file` returns a large file: small file passes through
# untouched, large file with explicit `lines=[start,end]` returns that
# slice with truncated=True + total_lines, large file without a hint
# returns the first 200 lines + a structural map (def / class /
# @router / export decl lines, capped at 40) so the LLM has navigation
# anchors instead of a blunt cut-off.
_CHUNK_LIMIT = 12_000
_STRUCTURE_RX = re.compile(
    r"\s*(def |async def |class |@router\."
    r"|export (default |function |const )|function )"
)


def _apply_chunking(content: str, args: dict | None) -> dict:
    """Return a `read_repo_file`-shaped envelope with the chunking
    contract documented above.

    NOTE: when caller supplies `lines=[s, e]`, indices are 0-based
    Python slice semantics (`lines[s:e]`) — `[10, 20]` returns lines
    10..19 inclusive. Bulk reads still use the legacy 1-based
    `_slice_content` for back-compat.
    """
    if content is None:
        content = ""
    if len(content) <= _CHUNK_LIMIT:
        return {"ok": True, "content": content, "truncated": False}

    src_lines = content.splitlines()
    total = len(src_lines)

    line_range = (args or {}).get("lines")
    if isinstance(line_range, list) and len(line_range) == 2:
        try:
            s, e = int(line_range[0]), int(line_range[1])
        except (TypeError, ValueError):
            s, e = 0, 0
        chunk = "\n".join(src_lines[s:e])
        return {
            "ok": True,
            "content": chunk,
            "truncated": True,
            "total_lines": total,
            "note": (
                f"Lines {s}-{e} of {total}. "
                "Use lines=[start,end] for other sections."
            ),
        }

    preview = "\n".join(src_lines[:200])
    structure = [
        f"L{i+1}: {ln.strip()}"
        for i, ln in enumerate(src_lines)
        if _STRUCTURE_RX.match(ln)
    ][:40]

    return {
        "ok": True,
        "content": preview,
        "truncated": True,
        "total_lines": total,
        "structure": structure,
        # Iter 212m-6 — explicit machine-readable hint so the LLM knows
        # it MUST call back with a specific line range, not answer from
        # the 200-line preview. The prose `note` stays for older tool
        # consumers; `next_call_required` is the new tight signal.
        "next_call_required": True,
        "next_call_hint": {
            "tool": "read_repo_file",
            "args_template": {"path": "<same path>", "lines": ["<start>", "<end>"]},
            "reason": "preview-only — answer would be incomplete without a targeted slice",
        },
        "note": (
            f"File has {total} lines. Showing 1-200. "
            "You MUST call this tool again with lines=[start,end] "
            "before answering — do not respond from the preview alone."
        ),
    }


# ── Iter 212m-7 — Repo Structure Cache ───────────────────────────────────────
#
# Lightweight in-memory symbol map per (project_id, filepath). Updated
# fire-and-forget after every successful read_repo_file so subsequent
# "what functions exist in admin.py" questions can be answered from
# cache without re-fetching from GitHub.
#
# Eviction:
#   • 100 projects max (FIFO eviction)
#   • 200 files per project max (FIFO eviction)
#   • 100 symbols per file max
# These caps keep total memory bounded at roughly:
#   100 projects × 200 files × 100 symbols × ~150 bytes ≈ 300 MB ceiling
# but typical usage is < 1 MB.

_REPO_STRUCTURE_CACHE: dict[str, dict[str, list[dict]]] = {}
_REPO_CACHE_MAX_PROJECTS = 100
_REPO_CACHE_MAX_FILES_PER_PROJECT = 200
_REPO_CACHE_MAX_SYMBOLS_PER_FILE = 100


def _extract_symbols(content: str) -> list[dict]:
    """Return ordered list of {line, symbol} dicts found in `content`.
    Same regex as `_apply_chunking`'s structure map, capped at 100
    symbols. Pure (no I/O)."""
    if not content:
        return []
    out: list[dict] = []
    for i, ln in enumerate(content.splitlines()):
        if _STRUCTURE_RX.match(ln):
            out.append({"line": i + 1, "symbol": ln.strip()})
            if len(out) >= _REPO_CACHE_MAX_SYMBOLS_PER_FILE:
                break
    return out


def _cache_set(project_id: str, path: str, symbols: list[dict]) -> None:
    """Insert into the structure cache with bounded growth."""
    if not project_id or not path:
        return
    # Project-level FIFO eviction.
    if (project_id not in _REPO_STRUCTURE_CACHE
            and len(_REPO_STRUCTURE_CACHE) >= _REPO_CACHE_MAX_PROJECTS):
        first_key = next(iter(_REPO_STRUCTURE_CACHE))
        _REPO_STRUCTURE_CACHE.pop(first_key, None)
    bucket = _REPO_STRUCTURE_CACHE.setdefault(project_id, {})
    # File-level FIFO eviction.
    if (path not in bucket
            and len(bucket) >= _REPO_CACHE_MAX_FILES_PER_PROJECT):
        first_path = next(iter(bucket))
        bucket.pop(first_path, None)
    bucket[path] = symbols


async def _update_structure_cache(
    project_id: str | None, path: str, content: str,
) -> None:
    """Fire-and-forget structure indexer. Never raises."""
    try:
        if not project_id or project_id == "home" or not path:
            return
        symbols = _extract_symbols(content or "")
        if not symbols:
            return
        _cache_set(project_id, path, symbols)
    except Exception as e:                              # noqa: BLE001
        logger.debug("structure cache update skipped: %r", e)


def _cache_get(project_id: str, path: str | None = None) -> dict | list | None:
    """Read from the structure cache. When `path` is given returns the
    symbol list for that file; otherwise returns the whole project map."""
    bucket = _REPO_STRUCTURE_CACHE.get(project_id)
    if bucket is None:
        return None
    if path is None:
        return bucket
    return bucket.get(path)


def _cache_invalidate(project_id: str, path: str | None = None) -> None:
    """Drop cached symbols when a file is written (or whole project on
    PAT rotation / repo disconnect)."""
    if not project_id:
        return
    if path is None:
        _REPO_STRUCTURE_CACHE.pop(project_id, None)
        return
    bucket = _REPO_STRUCTURE_CACHE.get(project_id)
    if bucket is not None:
        bucket.pop(path, None)



# ── TOOL 1: read_repo_file (single file) ─────────────────────────────────────

async def read_repo_file(ctx: dict, args: dict) -> dict:
    """Fetch one file from the connected repo.
    args: {path: str, lines?: [start, end]}
    """
    path       = (args or {}).get("path")

    if not path or not isinstance(path, str):
        return {"ok": False, "error": "Missing required arg `path`"}
    if path.startswith("/") or ".." in path.split("/"):
        return {"ok": False, "error": "Invalid path — no absolute paths or traversal"}

    # Iter 212m-169 — repo tools MUST read from BINContext, never
    # from an independent DB lookup.  Refuse hard when it's missing.
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR

    owner, repo, branch, token = rc["owner"], rc["repo"], rc["branch"], rc["token"]
    project_id = rc["pid"]

    if not owner or not repo:
        return {"ok": False, "error": "Project has no resolved github_owner/repo"}

    try:
        content = await _gh_fetch_file(owner, repo, path, branch, token)
    except GithubAuthError as e:
        return _github_access_revoked_error(owner, repo, e.status_code)
    except Exception as exc:
        return {
            "ok": False,
            "path": path,
            "error": f"GitHub file read failed: {type(exc).__name__}",
            "gate": "read_failed",
        }
    if content is None:
        # Iter 37: LOUD failure with concrete next-step. Previously the AI
        # would see this 404 and IGNORE it, plowing ahead with fabricated
        # analysis based on the path it guessed. Now we force course-correct.
        return {
            "ok":    False,
            "path":  path,
            "status": 404,
            "error": (
                f"❌ FILE NOT FOUND: `{path}` does not exist on "
                f"{owner}/{repo}@{branch}. STOP guessing paths. "
                "Your next tool call MUST be `list_repo_files` with a glob "
                "(e.g. `**/auth*.py`, `**/*router*.py`) to DISCOVER the "
                "real paths in this repo. Do not write a plan, do not "
                "produce a handoff brief, do not cite any file paths — "
                "until you have called list_repo_files and seen the "
                "actual layout. Most repos do not follow the layout you "
                "expect from training data."
            ),
        }

    # Iter 212m-4 — Chunked file reading. Small file passes through
    # untouched. Large file with explicit `lines=[s,e]` returns that
    # slice. Large file without a hint returns first 200 lines + a
    # structural map (def / class / @router / export anchors) so the
    # LLM can navigate intelligently.
    chunked = _apply_chunking(content, args or {})

    # Iter 212m-7 — fire-and-forget structure cache update. The cache
    # powers `get_repo_structure` so subsequent "what functions exist
    # in X.py" questions answer from memory without re-fetching from
    # GitHub. We pass the FULL content (not the chunked preview) so
    # the cached symbol list is complete.
    try:
        asyncio.create_task(
            _update_structure_cache(project_id, path, content),
        )
    except Exception as _e:
        logger.debug("[silent-catch] services/local_tools.py:556 in read_repo_file — %r", _e)
        pass

    return {
        **chunked,
        "path":   path,
        "branch": branch,
    }


# ── TOOL 2: read_repo_files (parallel multi-file) ────────────────────────────

async def read_repo_files(ctx: dict, args: dict) -> dict:
    """Fetch UP TO 6 files from the connected repo IN PARALLEL.
    This is the Emergent-equivalent of mcp_view_bulk.

    args: {paths: [str, ...], lines?: [start, end]}  — lines applied to all

    Returns {ok, files: [{path, content, ok, error?}], errors: [...]}
    """
    user_id    = ctx.get("user_id")
    project_id = ctx.get("project_id")
    paths      = (args or {}).get("paths") or []
    line_range = (args or {}).get("lines")

    if not isinstance(paths, list) or not paths:
        return {"ok": False, "error": "Missing required arg `paths` (list of strings)"}

    # iter 212l — surface silent path drops to the LLM. Previously paths
    # 7..N were sliced off without notice and the model assumed it had
    # read all the files it asked for. Now we report the count and the
    # exact dropped paths in a `warning` field on the response.
    _raw_paths = [p for p in paths if isinstance(p, str) and p]
    paths = list(dict.fromkeys(_raw_paths))[:MAX_FILES_BULK]
    _dropped = list(dict.fromkeys(_raw_paths))[MAX_FILES_BULK:]

    # Iter 212m-169 — BINContext gate.
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    owner, repo, branch, token = rc["owner"], rc["repo"], rc["branch"], rc["token"]
    if not owner or not repo:
        return {"ok": False, "error": "Project has no resolved github_owner/repo"}

    # Fetch all files concurrently
    async def _fetch_one(path: str) -> dict:
        if path.startswith("/") or ".." in path.split("/"):
            return {"ok": False, "path": path, "error": "Invalid path"}
        try:
            content = await _gh_fetch_file(owner, repo, path, branch, token)
            if content is None:
                return {"ok": False, "path": path, "error": f"`{path}` not found on {branch}"}
            content, truncated = _slice_content(content, line_range, MAX_FILE_CHARS)
            return {"ok": True, "path": path, "content": content, "truncated": truncated}
        except GithubAuthError as e:
            return {**_github_access_revoked_error(owner, repo, e.status_code), "path": path}
        except Exception as e:
            return {"ok": False, "path": path, "error": str(e)}

    results = await asyncio.gather(*[_fetch_one(p) for p in paths])

    ok_files  = [r for r in results if r.get("ok")]
    err_files = [r for r in results if not r.get("ok")]

    # Iter 37: if MORE THAN HALF the guessed paths 404'd, the AI is
    # almost certainly guessing layouts from training data instead of
    # this customer's actual repo. Return a LOUD warning so the AI must
    # call list_repo_files before doing anything else.
    failure_warning = None
    if len(paths) >= 3 and len(err_files) >= max(2, len(paths) // 2):
        failure_warning = (
            f"⚠️ HALLUCINATION RISK — {len(err_files)}/{len(paths)} of the "
            "paths you guessed do not exist in this repo. STOP. Your next "
            "tool call MUST be `list_repo_files` with a wide glob (e.g. "
            "`**/*.py`, `backend/**`, `**/auth*`) to see the ACTUAL layout. "
            "Do not write a plan or handoff brief until you have seen real "
            "paths. The repo's structure is different from what you "
            "expected — that's normal, every codebase is unique."
        )

    # iter 212l — combine the existing hallucination-risk warning with
    # the new dropped-paths warning. Both convey the same urgency to
    # the LLM ("you don't have what you think you have") so we surface
    # them in a single `warning` field; the orchestrator strips it onto
    # the system signal stream regardless.
    warning_lines: list[str] = []
    if failure_warning:
        warning_lines.append(failure_warning)
    if _dropped:
        warning_lines.append(
            f"⚠️ read_repo_files HARD-CAPS at {MAX_FILES_BULK} paths per "
            f"call. {len(_dropped)} path(s) were NOT fetched: "
            + ", ".join(_dropped)
            + ". Call `read_repo_file` (singular) in separate blocks "
            "for the dropped ones, or split the bulk call into batches."
        )
    combined_warning = "\n\n".join(warning_lines) if warning_lines else None

    return {
        "ok":      len(ok_files) > 0,
        "branch":  branch,
        "files":   list(results),
        "fetched": len(ok_files),
        "requested": len(_raw_paths),
        "dropped": _dropped,
        "errors":  [f"{r['path']}: {r.get('error','?')}" for r in err_files],
        **({"warning": combined_warning} if combined_warning else {}),
    }


# ── TOOL 2b: write_repo_file (single-file atomic commit) ─────────────────────

async def write_repo_file(ctx: dict, args: dict) -> dict:
    """Iter 212m-6 — Commit a single file directly to the connected repo.

    Closes the gap where chat-mode ORA could READ but not WRITE: small
    bug fixes had to round-trip through the `aurem-handoff` brief +
    "ship" confirmation flow even when the change was a one-line fix.

    Args:
      path             str   — repo-relative file path (no leading `/`, no `..`)
      content          str   — FULL new file body (we do not patch in-place)
      commit_message?  str   — defaults to "AUREM: edit {path}"

    Returns:
      {ok: true,  sha, html_url, path}       on success
      {ok: false, error, status?}            on failure

    Safety:
      • Vanguard REGEX scan runs before the commit; CRITICAL findings
        block the write and surface the rule name. LLM + E2B layers
        are skipped here (latency budget — task-queue path keeps them).
      • Path validation: no absolute paths, no `..` traversal, no
        binary content (we only accept str, not bytes).
      • Decrypted per-project PAT is used; if the project has no PAT,
        the call returns an actionable error instead of silently
        falling back to OAuth (which often lacks write scope).
    """
    user_id    = ctx.get("user_id")
    project_id = ctx.get("project_id")
    path       = (args or {}).get("path")
    content    = (args or {}).get("content")
    commit_msg = (args or {}).get("commit_message") or f"chore: edit {path}"

    if not path or not isinstance(path, str):
        return {"ok": False, "error": "Missing required arg `path`."}
    if path.startswith("/") or ".." in path.split("/"):
        return {"ok": False, "error": "Invalid path — no absolute paths or traversal."}
    if not _is_safe_repo_path(path):
        return {"ok": False, "error": (
            "Invalid path — filenames may only contain letters, digits, "
            "spaces, dots, dashes, underscores, and `/` as a path "
            "separator. No shell/special characters."
        )}
    if not isinstance(content, str):
        return {"ok": False, "error": "Arg `content` must be a string (full file body)."}
    if len(content) > 200_000:
        return {"ok": False,
                "error": "File body exceeds 200KB cap — split into smaller files."}

    # ── Iter 286 (Track 0) — test-file lock ──────────────────────────
    # Loop-mode already enforces this via loop_diff_classifier +
    # held-out verifier + human approval before shipping. MCP
    # write_repo_file bypassed that entirely, letting an external
    # client (Claude Desktop, Cursor) silently overwrite the test
    # files that are meant to catch regressions. Block by default;
    # only Loop-mode's post-approval commit path passes
    # allow_test_file_change=True in `args`.
    try:
        from .loop_diff_classifier import is_test_or_fixture
    except Exception:
        is_test_or_fixture = lambda _p: False   # noqa: E731 — degrade safe
    if is_test_or_fixture(path) and not (args or {}).get("allow_test_file_change"):
        return {
            "ok": False,
            "error": (
                "test-file write blocked — test files are protected "
                "by the loop-pipeline test-file lock. Route this "
                "change through Loop mode so the held-out verifier "
                "reviews it, or ask a human maintainer to set "
                "allow_test_file_change=true in an approved patch."
            ),
            "gate":  "test_file_lock",
            "path":  path,
        }

    # Iter 212m-169 — BINContext gate.
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    owner, repo, branch, token = rc["owner"], rc["repo"], rc["branch"], rc["token"]
    if not owner or not repo:
        return {"ok": False, "error": "Project has no resolved github_owner/repo."}
    if not token:
        return {
            "ok": False,
            "error": (
                "GitHub App access is unavailable for this project — "
                "write_repo_file needs write access. Reconnect the repo "
                "via Projects → APP (AUREM GitHub App)."
            ),
        }

    # Guardrail #2 (2026-08 audit remediation, Wave 1) — fast, friendly
    # pre-check before spending cycles on Vanguard/syntax gates below.
    # commit_files() re-checks this too (it's the authoritative choke
    # point) so this early check is purely a nicer error, not the only
    # enforcement. Best-effort: any failure to even reach the check
    # (e.g. db unavailable) is swallowed here, same as the identity
    # lookup below — commit_files()'s own guard call still applies.
    try:
        from core.errors import WriteGuardBlockedError
        from services.write_guard import check_write_paths as _check_write_paths
        from cto_services.db import get_db as _get_guard_db
        await _check_write_paths(_get_guard_db(), [path], owner=owner, repo=repo, branch=branch)
    except WriteGuardBlockedError as _wg_err:
        return {"ok": False, "error": str(_wg_err), "gate": "write_guard", "path": path}
    except Exception:                                       # noqa: BLE001
        pass

    # Item 2 (2026-08-31) — WCAG contrast guard. Only stylesheet/theme
    # files carry color-role custom properties; a plain regex `.css`/
    # `.scss`/theme-file check keeps this a no-op for every other
    # write (best-effort, never blocks — a palette that ORA can't
    # confidently nudge just ships as-is with the finding attached to
    # the tool result, rather than failing the write).
    _contrast_note = None
    if re.search(r"\.(css|scss)$", path, re.IGNORECASE) or "theme" in path.lower():
        try:
            from services.contrast_guard import check_and_nudge_css, describe_nudge
            _cg = check_and_nudge_css(content)
            if _cg["adjustments"]:
                content = _cg["content"]
                _contrast_note = _cg["adjustments"]
                # Item 2 (2026-08-31) — surface this nudge to the owner
                # IN CHAT, not just the logs. `ctx["palette_nudges"]` is
                # harvested by orchestrator.py the same way
                # `system_signals`/`tool_calls` already are, and rendered
                # as a before/after swatch pair by PaletteNudgeBubble.jsx.
                for _adj in _cg["adjustments"]:
                    ctx.setdefault("palette_nudges", []).append({
                        "path": path,
                        "before_hex": _adj["original_fg"],
                        "after_hex": _adj["nudged_fg"],
                        "before_ratio": _adj["before_ratio"],
                        "after_ratio": _adj["after_ratio"],
                        "note": describe_nudge(_adj),
                    })
        except Exception as _cg_e:
            logger.debug("contrast_guard skipped for %s: %r", path, _cg_e)

    # Iter 212m-6 — pre-commit vanguard regex pass. CRITICAL+HIGH
    # secrets block; everything else passes through. LLM/E2B layers
    # are off this hot path (chat latency budget); the task-queue
    # path keeps the full triple-layer verify.
    # SEC-007 (2026-08-20, founder-approved option c): widened from
    # CRITICAL-only to CRITICAL+HIGH via has_critical_or_high — stays
    # sync/fast (same regex-only scan, no added latency, no extra
    # model call), just a wider block list than before.
    try:
        from .vanguard_scanner import scan_file_blocks as _vg_scan, has_critical_or_high as _vg_crit
        findings = _vg_scan({path: content})
        if _vg_crit(findings):
            critical = [
                f for f in findings
                if (f.get("severity") or "").upper() in ("CRITICAL", "HIGH")
            ]
            return {
                "ok":       False,
                "error":    "Vanguard blocked the commit — critical/high finding(s) in patch.",
                "findings": [{
                    "rule":     c.get("name"),
                    "severity": c.get("severity"),
                    "file":     c.get("filepath"),
                    "line":     c.get("line"),
                } for c in critical[:5]],
            }
    except Exception as _ve:
        logger.warning("write_repo_file: vanguard scan failed: %r", _ve)
        # Don't block on scanner infra errors — same policy as task path.

    # Iter 212m-152 — MANDATORY SYNTAX GATE (Fix 2).
    # Runs after Vanguard but BEFORE the GitHub commit.  Blocks any
    # commit whose new content contains a syntax error.
    #
    # Part XIV (b1/b2) — BEHAVIOUR CHANGE (see the module comment):
    # a skipped check no longer silently ships. Missing checker
    # binary (FileNotFoundError) or tempfile-write failure BLOCKS
    # the commit (persistent env defect); a timeout or TS type-only
    # errors still ship, but the skip is recorded on the result
    # ("syntax_gate") and in ctx["syntax_gate_skipped"] so the
    # ship-gate can see the code was never verified. Explicit human
    # override: allow_unverified_syntax=True in args.
    _syntax_gate: Optional[dict] = None
    _ext = ""
    try:
        _dot = path.rfind(".")
        if _dot >= 0:
            _ext = path[_dot:].lower()
    except Exception:
        _ext = ""
    if _ext in (".py", ".ts", ".tsx", ".js", ".jsx"):
        # 2026-09-02 — FIXED (was diagnosed-only last round, see
        # BUGS_LEDGER.md / PRD.md for the root-cause writeup):
        # `_run_syntax_check` runs `subprocess.run()` (py_compile /
        # node --check / tsc --noEmit), which blocks for real wall-
        # clock time. Running it directly on the event loop froze
        # EVERY concurrent request on this worker for that whole
        # window — on a multi-file edit this compounded past the
        # frontend's 60s axios cap and showed up as a spurious "Loop
        # status error" timeout. `asyncio.to_thread` offloads the
        # exact same call (same args, same per-language timeouts) to
        # the thread pool so the event loop stays free to service
        # other in-flight requests (e.g. the /loop/{id}/status poll)
        # while the syntax check runs. Timing kept so a genuinely slow
        # gate is still visible in logs.
        _gate_t0 = time.monotonic()
        _gate = await asyncio.to_thread(
            _run_syntax_check, content=content, file_path=path, ext=_ext,
        )
        _gate_ms = (time.monotonic() - _gate_t0) * 1000
        if _gate_ms > 2000:
            logger.info(
                "syntax_gate took %.0fms on %s (offloaded to a thread — "
                "event loop was NOT blocked)",
                _gate_ms, path,
            )
        if _gate.get("has_errors"):
            logger.warning(
                "syntax_gate BLOCKED commit: %s — %s",
                path, (_gate.get("errors") or "")[:100],
            )
            return {
                "ok":             False,
                "error":          "syntax_gate_blocked",
                "message":        (
                    "Syntax errors detected in your patch — commit blocked. "
                    "Fix the syntax and try again.\n"
                    + (_gate.get("errors") or "")
                ),
                "file":           path,
                "syntax_errors": _gate.get("errors"),
                "syntax_gate":   {"status": "failed",
                                  "reason": "syntax_errors"},
            }
        if _gate.get("skipped"):
            _skip_reason = _gate.get("reason") or "unknown"
            logger.warning(
                "syntax_gate SKIPPED: %s — %s",
                path, _skip_reason,
            )
            _syntax_gate = {"status": "skipped", "reason": _skip_reason}
            # Record the unverified write where the ship-gate can see
            # it — the old code only logged, so skipped checks shipped
            # silently. (Empty content is vacuous, not unverified:
            # there is no code to check, so it is not recorded.)
            if _skip_reason != "empty_content":
                try:
                    ctx.setdefault("syntax_gate_skipped", []).append(
                        {"path": path, "reason": _skip_reason})
                except Exception:                            # noqa: BLE001
                    pass
            # Fail CLOSED on tooling that cannot run at all: a
            # missing checker binary or an unwritable tempfile is a
            # persistent environment defect, not a flake. Timeouts
            # (TimeoutExpired) and TS type-only errors keep the old
            # fail-open behaviour so a slow check never deadlocks a
            # commit — but they are now flagged, not silent.
            _tooling_broken = (
                _skip_reason.endswith("FileNotFoundError")
                or _skip_reason.startswith("tmp_write:")
            )
            if _tooling_broken and not (args or {}).get(
                    "allow_unverified_syntax"):
                return {
                    "ok":    False,
                    "error": "syntax_gate_blocked",
                    "message": (
                        "Syntax check could not run — the checker "
                        f"tooling is broken ({_skip_reason}) — so this "
                        "commit is blocked rather than shipping "
                        "unverified code. Fix the environment (restore "
                        "the python/node/npx binary or tempfile "
                        "writes) or pass allow_unverified_syntax=True "
                        "as an explicit human override for this one "
                        "write."
                    ),
                    "file":        path,
                    "gate":        "syntax_gate",
                    "syntax_gate": _syntax_gate,
                }
        else:
            logger.info("syntax_gate PASSED: %s", path)
            _syntax_gate = {"status": "passed"}

    # Commit via the existing atomic Git Data API writer.
    # Iter 212m-218 — resolve real developer identity + normalise
    # commit message to Conventional Commits + co-author trailer so
    # the commit shows the human as author and ORA as co-author.
    try:
        from .github_api_writer import commit_files as _commit_files
        from .git_identity import (
            resolve_git_identity, build_commit_message,
        )
        _db = None
        try:
            from cto_services.db import get_db as _get_db
            _db = _get_db()
        except Exception:                                # noqa: BLE001
            _db = None
        _author_name, _author_email = await resolve_git_identity(_db, user_id)
        _final_commit_msg = build_commit_message(user_message=commit_msg, summary=commit_msg)
        res = await _commit_files(
            owner=owner, repo=repo, branch=branch, token=token,
            files={path: content},
            commit_message=_final_commit_msg,
            author_name=_author_name, author_email=_author_email,
        )
    except Exception as e:                                # noqa: BLE001
        logger.warning("write_repo_file: commit_files crashed: %r", e)
        return {
            "ok":     False,
            "error":  f"Commit failed at the GitHub API layer ({type(e).__name__}).",
            "status": getattr(e, "status_code", None),
        }

    # Iter 212m-7 — write invalidates cached structure for this path
    # (next read will re-build the symbol map from fresh content).
    try:
        _cache_invalidate(project_id, path)
    except Exception as _e:
        logger.debug("[silent-catch] services/local_tools.py:849 in write_repo_file — %r", _e)
        pass

    # Iter 212m-13 — also drop the short-TTL GitHub-API cache so any
    # `read_repo_file` call later in this same turn sees the new
    # content (otherwise the LLM would write-then-read its own stale
    # body and conclude the patch wasn't applied).
    try:
        from .github_cache import invalidate_repo
        invalidate_repo(owner, repo, branch)
    except Exception as _e:
        logger.debug("[silent-catch] services/local_tools.py:859 in write_repo_file — %r", _e)
        pass

    return {
        "ok":       True,
        "path":     path,
        "branch":   branch,
        "sha":      res.get("sha"),
        "html_url": res.get("html_url"),
        "message":  commit_msg,
        "contrast_adjustments": _contrast_note,
        # Part XIV (b2) — the syntax-gate outcome rides on the commit
        # record: {"status": "passed"} / {"status": "skipped",
        # "reason": ...} / absent when no gate ran for this extension.
        **({"syntax_gate": _syntax_gate} if _syntax_gate else {}),
    }


async def _read_repo_file_full(ctx: dict, path: str):
    """Fetch the complete, unchunked content of a repo file.

    `read_repo_file` deliberately truncates large files for the model
    (first 200 lines / 12,000 chars via `_apply_chunking`), so its
    `content` must never be written back as if it were the whole file.
    This helper re-fetches the file through the same `_gh_fetch_file`
    call `read_repo_file` itself uses, bypassing chunking, and returns
    the exact full content. Returns `(content, None)` on success, or
    `(None, error_dict)` on failure.
    """
    repo = _repo_ctx_from(ctx)
    if repo is None:
        return None, {"ok": False, "error": "repo_context_unavailable", "gate": "repo_context_unavailable"}
    owner = repo["owner"]
    repo_name = repo["repo"]
    branch = repo["branch"]
    token = repo["token"]
    try:
        content = await _gh_fetch_file(owner, repo_name, path, branch, token)
    except Exception as exc:
        return None, {"ok": False, "error": str(exc), "gate": "read_failed"}
    if content is None:
        return None, {"ok": False, "error": f"File not found: {path}", "gate": "read_not_found"}
    return content, None


# ── TOOL 2b: patch_repo_file (Part B4 — minimal-diff default) ────────────────

async def patch_repo_file(ctx: dict, args: dict) -> dict:
    """Targeted old-value -> new-value replacement — the DEFAULT way
    to edit an EXISTING file. Prefer this over `write_repo_file` for
    anything short of a genuine full-file rewrite: passing a whole
    regenerated file body to the LLM (write_repo_file's contract) is
    exactly the shape of mistake that caused the App.jsx incident
    (see AGENTS.md §9) — a "update the footer text" edit silently
    dropped 4 unrelated context-provider imports because the model
    was regenerating the ENTIRE file instead of touching one spot.

    Args:
      path             str — repo-relative file path
      old_value        str — exact existing text, must appear EXACTLY
                              ONCE in the current file (re-fetched
                              fresh here, not trusted from an earlier
                              read this turn — the file may have
                              changed). Ambiguous or stale matches are
                              rejected rather than guessed at.
      new_value        str — replacement text
      commit_message?  str

    Returns the same shape as `write_repo_file` on success, or
    `{"ok": False, "error": ..., "gate": "patch_not_unique"|...}` —
    the caller (LLM) is expected to re-read the file and retry with
    a more specific `old_value`, or fall back to `write_repo_file`
    only if the task genuinely requires a full rewrite.

    Deliberately delegates ALL safety gates (Vanguard, syntax check,
    test-file lock, contrast guard, write_guard) to `write_repo_file`
    itself instead of duplicating them — this only computes the new
    full body and hands it off, exactly like
    `pending_action.py::_execute_edit` already does for chat-approved
    edits.
    """
    path      = (args or {}).get("path")
    old_value = (args or {}).get("old_value")
    new_value = (args or {}).get("new_value")

    if not path or not isinstance(path, str):
        return {"ok": False, "error": "Missing required arg `path`."}
    if old_value is None or new_value is None:
        return {"ok": False, "error": "Missing required arg `old_value` or `new_value`."}
    if old_value == "":
        return {"ok": False, "error": "`old_value` cannot be empty — that would match everywhere."}

    read_res = await read_repo_file(ctx, {"path": path})
    if not read_res.get("ok"):
        return {"ok": False, "error": f"Could not read `{path}` to patch it: "
                                       f"{read_res.get('error', 'unknown error')}",
                "gate": "patch_read_failed", "path": path}
    current = read_res.get("content") or ""
    # Fix #13 (Tier 1): `read_repo_file` truncates large files to a
    # 200-line / 12,000-char preview (`truncated=True`). Patching that
    # preview and writing it back would silently drop the rest of the
    # file. Never patch a truncated read: re-fetch the complete file
    # first, and refuse the patch (without writing anything) if the
    # full file cannot be obtained.
    if read_res.get("truncated"):
        full_content, full_error = await _read_repo_file_full(ctx, path)
        if full_error is not None:
            return {
                "ok": False,
                "error": "patch_truncated",
                "gate": "patch_truncated",
                "detail": (
                    "Refusing to patch: the file is larger than the "
                    "read preview and the full file could not be "
                    f"re-fetched ({full_error.get('error')}). "
                    "Nothing was written."
                ),
            }
        current = full_content
    occurrences = current.count(old_value)
    if occurrences == 0:
        return {
            "ok": False, "gate": "patch_not_found", "path": path,
            "error": (
                "`old_value` was not found in the current file content — "
                "re-read the file and use the exact current text, not a "
                "remembered or paraphrased version."
            ),
        }
    if occurrences > 1:
        return {
            "ok": False, "gate": "patch_not_unique", "path": path,
            "error": (
                f"`old_value` matches {occurrences} times — ambiguous. "
                "Include more surrounding context in `old_value` so it "
                "matches exactly one location."
            ),
        }
    new_content = current.replace(old_value, new_value, 1)

    write_res = await write_repo_file(ctx, {
        "path": path, "content": new_content,
        "commit_message": (args or {}).get("commit_message") or f"chore: patch {path}",
        "allow_test_file_change": (args or {}).get("allow_test_file_change"),
    })
    if not write_res.get("ok"):
        return write_res

    # Read-back verification — same CBR-5/8 standard as
    # pending_action.py::_execute_edit: never claim success without
    # independently re-reading the committed content.
    if read_res.get("truncated"):
        # The chunked read-back would only see the first 200 lines, so
        # a patch landing later in a large file would wrongly report
        # verified=False. Verify against the full file instead.
        _verify_content, _verify_error = await _read_repo_file_full(ctx, path)
        verified = _verify_error is None and new_value in (_verify_content or "")
    else:
        verify_res = await read_repo_file(ctx, {"path": path})
        verified = bool(verify_res.get("ok")) and new_value in (verify_res.get("content") or "")
    write_res["verified"] = verified
    return write_res



async def get_repo_structure(ctx: dict, args: dict) -> dict:
    """Iter 212m-7 — Return the cached function/class/route symbol map
    for the connected project. Built lazily by `read_repo_file` calls
    in this process; not persisted. Use this instead of re-reading
    files when the user asks "what functions exist in X.py" or
    "list all routes" and the file has already been read this session.

    Args:
      path?  str  — when supplied, return symbols for that single file;
                    when omitted, return the whole project map.

    Returns:
      {ok, project_id, files_cached, symbols, path?}     on hit
      {ok: True, project_id, files_cached: 0, hint}      on cold cache
    """
    project_id = ctx.get("project_id")
    path = (args or {}).get("path")

    # Iter 212m-169 — BINContext gate.  get_repo_structure reads an
    # in-process cache keyed by project_id, but we still require a
    # BINContext to prove the caller owns that project (otherwise a
    # cache poisoning by any other user with the same project_id
    # would leak).
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    project_id = rc["pid"]

    bucket = _cache_get(project_id)
    if not bucket:
        return {
            "ok":           True,
            "project_id":   project_id,
            "files_cached": 0,
            "symbols":      {},
            "hint":         (
                "Cache is empty for this project — call read_repo_file "
                "on at least one file first, then get_repo_structure "
                "will return its function/class/route map."
            ),
        }

    if path:
        syms = _cache_get(project_id, path)
        if syms is None:
            return {
                "ok":         True,
                "project_id": project_id,
                "path":       path,
                "cached":     False,
                "hint":       (
                    f"`{path}` is not in the cache. Call read_repo_file "
                    f"with path={path!r} first, then get_repo_structure "
                    f"will return its symbol map."
                ),
            }
        return {
            "ok":         True,
            "project_id": project_id,
            "path":       path,
            "cached":     True,
            "symbols":    syms,
            "count":      len(syms),
        }

    # No path arg → whole-project map.
    return {
        "ok":           True,
        "project_id":   project_id,
        "files_cached": len(bucket),
        "symbols": {
            p: syms for p, syms in bucket.items()
        },
    }



# ── TOOL 3: list_repo_files (repo tree / glob) ───────────────────────────────

async def _fetch_subtree_contents(owner: str, repo: str, branch: str,
                                  token: Optional[str], path: str,
                                  max_depth: int = 4) -> list[str]:
    """Walk a specific subtree using GitHub's Contents API.

    Used as a fallback when the recursive Trees API returns
    `truncated: true` and the path the user is asking about isn't in
    the (partial) recursive response. The Contents API only returns
    immediate children, so we BFS up to `max_depth` levels deep.

    This is the fix for: "AUREM apna repo properly scan kyon nahi karta
    — backend/pillars/ exists but tree shows nothing." GitHub truncates
    the recursive tree for any repo > ~7MB; deep folders silently vanish.
    """
    import httpx

    headers = {"Accept": "application/vnd.github.v3+json"}
    if token:
        headers["Authorization"] = f"token {token}"

    out: list[str] = []
    queue: list[tuple[str, int]] = [(path.strip("/"), 0)]

    from services.http import ext_client
    async with ext_client(
        "github",
        timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
    ) as c:
        while queue:
            current, depth = queue.pop(0)
            if depth > max_depth or len(out) >= 1000:
                continue
            url = (
                f"https://api.github.com/repos/{owner}/{repo}/"
                f"contents/{current}?ref={branch}"
            )
            try:
                r = await c.get(url, headers=headers)
                if r.status_code != 200:
                    continue
                items = r.json()
            except Exception:
                continue
            if isinstance(items, dict):
                # GitHub returns a single object for a file path, list for dir
                items = [items]
            for it in items:
                ipath = it.get("path") or ""
                itype = it.get("type")
                if itype == "file":
                    out.append(ipath)
                elif itype == "dir":
                    queue.append((ipath, depth + 1))
    return out


# Iter 423 — vendored agent-tooling folders must not crowd out project code
# in capped list/search output (ordering only, nothing is hidden).
_TOOLING_TOP_DIRS = (".agents", ".claude")


def _tooling_last(items, sub_path, key=None):
    """Stable-partition `items`: project paths first, top-level tooling
    dirs (.agents/, .claude/) last. If the caller explicitly targets a
    tooling dir via `sub_path`, natural order is kept. Never drops items
    and never raises on malformed input."""
    try:
        items = list(items)
        sp = sub_path.strip("/") if isinstance(sub_path, str) else ""
        if any(sp == d or sp.startswith(d + "/") for d in _TOOLING_TOP_DIRS):
            return items
        k = key or (lambda x: x)

        def _is_tool(it):
            path = k(it)
            return isinstance(path, str) and any(
                path.startswith(d + "/") for d in _TOOLING_TOP_DIRS)

        return [i for i in items if not _is_tool(i)] + [i for i in items if _is_tool(i)]
    except Exception:  # noqa: BLE001 — ordering is cosmetic, fail open
        return list(items) if isinstance(items, (list, tuple)) else []


async def list_repo_files(ctx: dict, args: dict) -> dict:
    """List files in the connected repo tree — equivalent of mcp_glob_files.

    args:
      path?      str   — sub-directory to list (default: "" = root)
      pattern?   str   — glob pattern e.g. "*.py", "routers/*.py", "**/*.jsx"
      max?       int   — max results (default 150, cap 500)

    Returns {ok, tree: [str], total, truncated, source}

    Behaviour:
    - Tries GitHub's recursive Trees API first (fast, one call).
    - If GitHub reports the tree is truncated AND the caller asked for
      a specific `path`, falls back to the Contents API to walk that
      subtree directly. This is what unblocks deep / large repos where
      the recursive tree silently drops folders.
    """
    import httpx

    user_id    = ctx.get("user_id")
    project_id = ctx.get("project_id")
    sub_path   = (args or {}).get("path") or ""
    pattern    = (args or {}).get("pattern") or ""
    max_items  = min(int((args or {}).get("max") or 150), 500)

    # Iter 212m-169 — BINContext gate.
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    owner, repo, branch, token = rc["owner"], rc["repo"], rc["branch"], rc["token"]
    if not owner or not repo:
        return {"ok": False, "error": "Project has no resolved github_owner/repo"}

    headers = {"Accept": "application/vnd.github.v3+json"}
    if token:
        headers["Authorization"] = f"token {token}"

    # GitHub Trees API — recursive=1 fetches the whole tree in one call,
    # but for repos > ~7MB or > 100K entries it returns "truncated": true
    # and a PARTIAL list. We surface that flag and fall back below.
    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    try:
        from services.http import ext_client
        async with ext_client(
            "github",
            timeout=httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0),
        ) as c:
            r = await c.get(url, headers=headers)
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403):
            return _github_access_revoked_error(owner, repo, e.response.status_code)
        return {"ok": False, "error": f"GitHub tree fetch failed: {e}"}
    except Exception as e:
        return {"ok": False, "error": f"GitHub tree fetch failed: {e}"}

    gh_truncated = bool(data.get("truncated"))
    tree_items = [
        item["path"] for item in data.get("tree", [])
        if item.get("type") == "blob"
    ]
    source = "trees_recursive"

    # Subtree filter
    if sub_path:
        sub_path_clean = sub_path.strip("/")
        filtered = [
            p for p in tree_items
            if p.startswith(sub_path_clean + "/") or p == sub_path_clean
        ]
        # If the recursive tree was truncated AND nothing matched the
        # requested subtree, fall back to per-folder Contents API for
        # that subtree. This rescues deep folders the recursive call
        # dropped (the exact bug the user reported: backend/pillars/
        # invisible in a multi-megabyte repo).
        if gh_truncated and not filtered:
            filtered = await _fetch_subtree_contents(
                owner, repo, branch, token, sub_path_clean,
            )
            source = "contents_walk_fallback"
        tree_items = filtered

    # Filter by glob pattern
    if pattern:
        # Support both simple *.py and routers/*.py patterns
        tree_items = [
            p for p in tree_items
            if fnmatch.fnmatch(p, pattern)
            or fnmatch.fnmatch(p.split("/")[-1], pattern)
        ]

    tree_items = _tooling_last(tree_items, sub_path)
    over_max = len(tree_items) > max_items
    note_bits = [
        f"Showing {min(len(tree_items), max_items)} of {len(tree_items)} files"
    ]
    if over_max:
        note_bits.append(". Use `path` or `pattern` to narrow.")
    if gh_truncated and source != "contents_walk_fallback":
        # Tell ORA explicitly so it knows to retry with a `path` arg
        # instead of concluding "the folder doesn't exist".
        note_bits.append(
            " ⚠️ GitHub truncated this recursive tree response — some "
            "deep folders may be missing. To inspect a specific path "
            "reliably, re-call with `path=\"backend/pillars\"` (or "
            "whichever subtree you need) — the tool will then fall "
            "back to a per-folder walk that does not truncate."
        )

    result = {
        "ok":        True,
        "tree":      tree_items[:max_items],
        "total":     len(tree_items),
        "truncated": over_max,
        "gh_truncated": gh_truncated,
        "source":    source,
        "note":      "".join(note_bits),
    }
    # R4 (2026-08-31) — deterministic page-name resolver hint (L-02
    # fix). Only computed off the REAL tree just fetched above — never
    # fabricates a path. No-op when the user's message named no page
    # phrase at all (detect_category returns None).
    try:
        from services.page_resolver import resolve as _resolve_page, hint_text as _page_hint_text
        _hint = _page_hint_text(_resolve_page(tree_items, ctx.get("user_prompt") or ""))
        if _hint:
            result["page_resolver_hint"] = _hint
    except Exception as _pr_e:
        logger.debug("page_resolver hint skipped: %r", _pr_e)
    return result


# ── Full-repo local snapshot (iter 212m-179) ─────────────────────────
#
# The old search_repo fetched files one-by-one over the GitHub API and
# needed a hard budget (400 files / 15s) on big repos → PARTIAL results.
# Proper fix: pull the ENTIRE repo as ONE tarball request
# (GET /repos/{o}/{r}/tarball/{sha}), extract to /tmp, and search the
# complete tree locally (ripgrep, Python-walk fallback). Cached per
# HEAD SHA so repeat searches cost a single ref check until the branch
# moves. No git binary required → works on the PROD container too.

# Iter 212m-179b — /tmp gets swept by the platform (observed on both
# preview and prod: snapshot vanished between calls → every search
# re-downloaded, 13-16s each). Cache under /app instead — writable and
# stable for the container's lifetime. Gitignored via /app/.gitignore.
_SNAPSHOT_ROOT = "/app/.aurem_cache/repo_snapshots"
_SNAPSHOT_DL_TIMEOUT_S = 120.0
_SNAPSHOT_MAX_BYTES = 400 * 1024 * 1024
_PER_FILE_HIT_CAP = 50
# Iter R16 (2026-09-05) — see search_repo()'s docstring. Module-level
# so tests can monkeypatch them to near-zero for fast, deterministic
# timeout-path coverage instead of sleeping real seconds.
_SEARCH_REPO_SNAPSHOT_BUDGET_S = 8.0
_SEARCH_REPO_TOTAL_BUDGET_S = 20.0
_snapshot_locks: dict[str, asyncio.Lock] = {}


def _snapshot_lock(key: str) -> asyncio.Lock:
    if key not in _snapshot_locks:
        _snapshot_locks[key] = asyncio.Lock()
    return _snapshot_locks[key]


async def _repo_head_sha(owner: str, repo: str, branch: str,
                         token: str) -> Optional[str]:
    import httpx
    from services.http import ext_client
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"token {token}"
    url = f"https://api.github.com/repos/{owner}/{repo}/git/ref/heads/{branch}"
    try:
        async with ext_client(
            "github",
            timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
        ) as c:
            r = await c.get(url, headers=headers)
            if r.status_code != 200:
                return None
            return ((r.json() or {}).get("object") or {}).get("sha")
    except Exception:                                     # noqa: BLE001
        return None


def _snapshot_cache_key(owner: str, repo: str, branch: str) -> str:
    """2026-09-21 — decision-point audit (Part 2 lock-in). Extracted
    from the inline `key = ...` line in `_ensure_repo_snapshot` — same
    sanitization rule, now a named, independently-testable function:
    locked by tests/unit/repo_identity_test.py. Non-alnum/underscore/
    dot/dash characters become `_` so an owner/repo/branch name with
    slashes or spaces can't collide with the on-disk cache-dir naming
    scheme or escape `_SNAPSHOT_ROOT`."""
    return re.sub(r"[^A-Za-z0-9_.-]", "_", f"{owner}__{repo}__{branch}")


async def _ensure_repo_snapshot(
    owner: str, repo: str, branch: str, token: str,
) -> tuple[Optional[str], Optional[str]]:
    """Returns (snapshot_dir, error). One GitHub call when cached
    (HEAD ref check), two when the branch moved (ref + tarball)."""
    import os
    import shutil
    import tarfile
    import tempfile
    import httpx

    key = _snapshot_cache_key(owner, repo, branch)
    dest = os.path.join(_SNAPSHOT_ROOT, key)
    marker = os.path.join(dest, ".aurem_head_sha")

    async with _snapshot_lock(key):
        head = await _repo_head_sha(owner, repo, branch, token)
        if not head:
            # Ref check hiccup — a stale full snapshot beats no search.
            if os.path.exists(marker):
                return dest, None
            return None, "head_sha_unavailable"
        try:
            with open(marker, encoding="utf-8") as fh:
                if fh.read().strip() == head:
                    return dest, None      # cache hit — zero downloads
        except OSError as _e:
            logger.debug("[silent-catch] services/local_tools.py:1187 in _ensure_repo_snapshot — %r", _e)
            pass

        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"token {token}"
        url = f"https://api.github.com/repos/{owner}/{repo}/tarball/{head}"
        tmp_tar = tempfile.NamedTemporaryFile(
            suffix=".tar.gz", delete=False, dir="/tmp")
        try:
            total = 0
            from services.http import ext_client
            async with ext_client(
                "github",
                timeout=httpx.Timeout(
                    connect=5.0, read=_SNAPSHOT_DL_TIMEOUT_S, write=5.0, pool=5.0,
                ),
            ) as c:
                async with c.stream("GET", url, headers=headers) as r:
                    if r.status_code != 200:
                        return None, f"tarball_status_{r.status_code}"
                    async for chunk in r.aiter_bytes():
                        total += len(chunk)
                        if total > _SNAPSHOT_MAX_BYTES:
                            return None, "tarball_too_large"
                        tmp_tar.write(chunk)
            tmp_tar.close()

            def _extract() -> None:
                tmp_dir = dest + ".extract"
                shutil.rmtree(tmp_dir, ignore_errors=True)
                os.makedirs(tmp_dir, exist_ok=True)

                def _tar_filter(member, path):
                    # Skip unsafe members (absolute symlinks etc.)
                    # instead of aborting the whole snapshot. Also skip
                    # files > 2MB — search ignores them anyway
                    # (--max-filesize 2M) and it trims disk footprint.
                    if member.isfile() and member.size > 2_000_000:
                        return None
                    try:
                        return tarfile.data_filter(member, path)
                    except tarfile.FilterError as _e:
                        logger.debug("[silent-catch] services/local_tools.py:1225 in _tar_filter — %r", _e)
                        return None

                try:
                    with tarfile.open(tmp_tar.name, "r:gz") as tf:
                        tf.extractall(tmp_dir, filter=_tar_filter)
                    roots = [d for d in os.listdir(tmp_dir)
                             if os.path.isdir(os.path.join(tmp_dir, d))]
                    if not roots:
                        raise RuntimeError("empty_tarball")
                    os.makedirs(_SNAPSHOT_ROOT, exist_ok=True)
                    shutil.rmtree(dest, ignore_errors=True)
                    os.rename(os.path.join(tmp_dir, roots[0]), dest)
                    with open(marker, "w", encoding="utf-8") as fh:
                        fh.write(head)
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

            await asyncio.to_thread(_extract)
            return dest, None
        except Exception as e:                            # noqa: BLE001
            try:
                du = shutil.disk_usage(os.path.dirname(_SNAPSHOT_ROOT) or "/")
                disk = f"disk free={du.free // 1048576}MB"
            except OSError:
                disk = "disk=?"
            logger.warning("repo snapshot failed for %s/%s@%s: %r (%s)",
                           owner, repo, branch, e, disk)
            return None, f"snapshot_failed_{type(e).__name__}"
        finally:
            try:
                os.unlink(tmp_tar.name)
            except OSError as _e:
                logger.debug("[silent-catch] services/local_tools.py:1257 in _ensure_repo_snapshot — %r", _e)
                pass


def _search_snapshot_sync(root: str, pattern: str, compiled,
                          sub_path: str, ext: str) -> list[dict]:
    """Search the local snapshot COMPLETELY. ripgrep when available,
    pure-Python walk otherwise. Runs inside asyncio.to_thread."""
    import os
    import shutil as _sh
    import subprocess

    rg_bin = _sh.which("rg")
    if rg_bin:
        args = [rg_bin, "--no-heading", "--line-number", "--ignore-case",
                "--no-messages", "--hidden", "--no-ignore",
                "--max-columns", "300", "--max-columns-preview",
                "--max-count", str(_PER_FILE_HIT_CAP),
                "--max-filesize", "2M",
                "-g", "!.git/**"]
        if ext:
            args += ["-g", f"*{ext}"]
        if sub_path:
            args += ["-g", f"{sub_path.strip('/')}/**"]
        try:
            proc = subprocess.run(args + ["-e", pattern], cwd=root,
                                  capture_output=True, text=True, timeout=60)
            # rc 2 = pattern not valid rust-regex → fall through to the
            # Python walk which uses the already-compiled Python regex.
            if proc.returncode in (0, 1):
                matches = []
                for raw in proc.stdout.splitlines():
                    fpath, _, rest = raw.partition(":")
                    line_no, _, text = rest.partition(":")
                    if not (fpath and line_no.isdigit()):
                        continue
                    matches.append({"file": fpath, "line_no": int(line_no),
                                    "line": text.strip()[:280]})
                return matches
        except (subprocess.TimeoutExpired, OSError) as _e:
            logger.debug("[silent-catch] services/local_tools.py:1296 in _search_snapshot_sync — %r", _e)
            pass

    matches: list[dict] = []
    base = os.path.join(root, sub_path.strip("/")) if sub_path else root
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for fn in filenames:
            if ext and not fn.endswith(ext):
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            try:
                if os.path.getsize(full) > 2_000_000:
                    continue
                hits = 0
                with open(full, encoding="utf-8", errors="replace") as fh:
                    for line_no, line in enumerate(fh, 1):
                        if "\x00" in line:
                            break                          # binary
                        if compiled.search(line):
                            matches.append({"file": rel, "line_no": line_no,
                                            "line": line.strip()[:280]})
                            hits += 1
                            if hits >= _PER_FILE_HIT_CAP:
                                break
            except OSError:
                continue
    return matches


# ── TOOL 4: search_repo (grep across repo) ───────────────────────────────────

async def search_repo(ctx: dict, args: dict) -> dict:
    """Search for a pattern across ALL files in the connected repo.

    Iter 212m-179 — proper full-repo search. Primary path downloads a
    complete tarball snapshot (one API call, cached per HEAD SHA) and
    greps it locally → COMPLETE results, no partial budgets, ~2-6s
    even on 16k-file repos. The old per-file GitHub API scan survives
    only as a budgeted fallback when the snapshot can't be built.

    args:
      pattern   str   — text or regex to search for
      path?     str   — limit search to this directory
      ext?      str   — limit to files with this extension e.g. ".py"
      max?      int   — fallback-path cap on matching files (default 20)

    Returns {ok, matches: [{file, line_no, line}], total_matches, ...}

    Iter R16 (2026-09-05) — the orchestrator hard-caps EVERY tool call
    at 45s (see orchestrator.py::_run_one). Found live: a repo whose
    snapshot tarball was unusually large (264MB — a stray 201MB
    directory checked into git) took >45s to download+extract, so the
    orchestrator's outer cap killed the WHOLE call before it could
    ever fall back to the budgeted API path — and since the cache
    marker is only written on a SUCCESSFUL extract, this repeated on
    every future call for that repo too (never caches, never
    recovers). httpx's `read` timeout alone doesn't help here — it
    only bounds time-BETWEEN-chunks, not total transfer duration, so a
    slow-but-steady stream sails past it. Fix: bound the WHOLE
    function (snapshot attempt + fallback, whichever combination) at
    20s — well under the orchestrator's 45s per-tool cap AND under the
    external proxy's observed ~60s total-turn ceiling (a turn already
    spends 10-25s on LLM calls before/after tool execution) — so a
    slow/huge repo fails fast and cleanly into the fallback (or a
    typed timeout) instead of being externally cancelled with nothing
    to show, or eating so much of the turn's budget that the whole
    response gets killed with zero bytes delivered.
    """
    try:
        return await asyncio.wait_for(_search_repo_impl(ctx, args),
                                       timeout=_SEARCH_REPO_TOTAL_BUDGET_S)
    except asyncio.TimeoutError:
        return {"ok": False,
                "error": f"search_repo timed out after "
                         f"{_SEARCH_REPO_TOTAL_BUDGET_S:.0f}s (repo snapshot "
                         f"+ fallback scan both too slow) — try a narrower "
                         f"query (add a `path` or `ext`).",
                "timed_out": True}


async def _search_repo_impl(ctx: dict, args: dict) -> dict:
    pattern    = (args or {}).get("pattern") or ""
    sub_path   = (args or {}).get("path") or ""
    ext        = (args or {}).get("ext") or ""
    max_files  = min(int((args or {}).get("max") or 20), 50)

    if not pattern:
        return {"ok": False, "error": "Missing required arg `pattern`"}

    # Iter 212m-169 — BINContext gate.
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    owner, repo, branch, token = rc["owner"], rc["repo"], rc["branch"], rc["token"]

    if ext:
        ext = ext if ext.startswith(".") else "." + ext

    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error:
        compiled = re.compile(re.escape(pattern), re.IGNORECASE)

    # Snapshot attempt gets its own short budget so a cold/huge build
    # doesn't eat the whole total budget and starve the fallback
    # below of any chance to run. A cache-hit (the common case after
    # the first call for a given HEAD sha) resolves in ~1-2s regardless.
    try:
        snap_dir, snap_err = await asyncio.wait_for(
            _ensure_repo_snapshot(owner, repo, branch, token),
            timeout=_SEARCH_REPO_SNAPSHOT_BUDGET_S,
        )
    except asyncio.TimeoutError:
        snap_dir, snap_err = None, "snapshot_build_timeout"
    if snap_dir:
        try:
            matches = await asyncio.to_thread(
                _search_snapshot_sync, snap_dir, pattern, compiled,
                sub_path, ext)
        except Exception as e:                            # noqa: BLE001
            logger.warning("snapshot search failed: %r — API fallback", e)
            matches = None
        if matches is not None:
            matches = _tooling_last(matches, sub_path, key=lambda m: m.get("file"))
            files_matched = len({m["file"] for m in matches})
            return {
                "ok":            True,
                "pattern":       pattern,
                "matches":       matches[:500],
                "total_matches": len(matches),
                "files_matched": files_matched,
                "source":        "full_repo_snapshot",
                "complete":      True,
                "budget_hit":    False,
                "note": (
                    f"Searched the ENTIRE repo — {len(matches)} matches "
                    f"in {files_matched} files."
                    if matches else
                    f"No matches for `{pattern}` — the ENTIRE repo was "
                    "searched (complete scan, not a budget cut)."
                ),
            }

    logger.warning("search_repo snapshot unavailable (%s) — using budgeted "
                   "API fallback", snap_err)
    res = await _search_repo_via_api(
        owner=owner, repo=repo, branch=branch, token=token,
        pattern=pattern, compiled=compiled, sub_path=sub_path, ext=ext,
        max_files=max_files)
    res["snapshot_error"] = snap_err
    return res


async def _search_repo_via_api(*, owner: str, repo: str, branch: str,
                               token: str, pattern: str, compiled,
                               sub_path: str, ext: str,
                               max_files: int) -> dict:
    """Legacy budgeted per-file GitHub API scan — FALLBACK ONLY when the
    full snapshot can't be built. May return partial results."""
    import httpx
    from services.http import ext_client
    import time as _time

    headers = {"Accept": "application/vnd.github.v3+json"}
    if token:
        headers["Authorization"] = f"token {token}"

    url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1"
    try:
        async with ext_client(
            "github",
            timeout=httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0),
        ) as c:
            r = await c.get(url, headers=headers)
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        return {"ok": False, "error": f"GitHub tree fetch failed: {e}"}

    gh_truncated = bool(data.get("truncated"))
    all_files = [
        item["path"] for item in data.get("tree", [])
        if item.get("type") == "blob"
    ]

    # Filter
    if sub_path:
        sub_path_clean = sub_path.strip("/")
        filtered = [f for f in all_files if f.startswith(sub_path_clean + "/")]
        # Same rescue path as list_repo_files: when the recursive tree
        # is truncated and the requested subtree has zero matches, walk
        # that subtree with the Contents API so deep folders aren't
        # silently dropped on large repos.
        if gh_truncated and not filtered:
            filtered = await _fetch_subtree_contents(
                owner, repo, branch, token, sub_path_clean,
            )
        all_files = filtered
    if ext:
        all_files = [f for f in all_files if f.endswith(ext)]

    # Iter 212m-178 — PROD perf fix. Before this, a rare pattern on a
    # large repo (16k+ files) fetched EVERY file one-by-one until 20
    # matches or exhaustion — 79s on TJSNDHU/Aurem, which stalled the
    # whole agentic advisor/analyze turn past the proxy limit. Cap the
    # number of files we actually fetch AND the wall-clock budget, and
    # prefer real source files over binaries/assets.
    _TEXT_EXT = (
        ".py", ".js", ".jsx", ".ts", ".tsx", ".css", ".scss", ".html",
        ".json", ".md", ".yml", ".yaml", ".toml", ".go", ".rs", ".java",
        ".rb", ".php", ".c", ".cpp", ".h", ".sh", ".sql", ".txt", ".env",
        ".cfg", ".ini",
    )
    if not ext:
        _code = [f for f in all_files if f.lower().endswith(_TEXT_EXT)]
        if _code:
            all_files = _code
    _MAX_FILES_SCANNED = 400          # hard fetch cap
    _SEARCH_BUDGET_S   = 15.0         # hard wall-clock cap
    _search_started    = _time.monotonic()

    # Search files — cap at max_files matches, fetch in parallel batches of 10
    matches = []
    searched = 0
    fetched = 0
    batch_size = 10
    hit_budget = False

    for i in range(0, len(all_files), batch_size):
        if len(matches) >= max_files:
            break
        if fetched >= _MAX_FILES_SCANNED or \
                (_time.monotonic() - _search_started) > _SEARCH_BUDGET_S:
            hit_budget = True
            break
        batch = all_files[i:i + batch_size]

        async def _search_file(fpath: str) -> list[dict]:
            content = await _gh_fetch_file(owner, repo, fpath, branch, token)
            if content is None:
                return []
            hits = []
            for line_no, line in enumerate(content.splitlines(), 1):
                if compiled.search(line):
                    # iter 212k — per-line snippet 120 → 280 chars. The
                    # old cap chopped long lines (route decorators with
                    # path + comment, type signatures, etc.) so ORA
                    # only saw fragments.
                    hits.append({"file": fpath, "line_no": line_no,
                                 "line": line.strip()[:280]})
                    # iter 212k — per-file hit cap 5 → 50. Was the root
                    # cause of "ORA sees only 5 of 30 routes in admin.py":
                    # a file with 30 @router decorators returned the
                    # first 5 only, so ORA hallucinated "there are 5
                    # routes" or kept re-searching narrower patterns.
                    if len(hits) >= 50:
                        break
            return hits

        batch_results = await asyncio.gather(*[_search_file(f) for f in batch])
        fetched += len(batch)
        for file_hits in batch_results:
            matches.extend(file_hits)
            if file_hits:
                searched += 1
        if searched >= max_files:
            break

    return {
        "ok":           True,
        "pattern":      pattern,
        # iter 212k — global cap raised from `max_files * 5` to a flat
        # 500 so a focused search ("@router" in one file) can return all
        # 30+ hits even when max_files is small (e.g. 1).
        "matches":      matches[:500],
        "total_matches": len(matches),
        "files_fetched": fetched,
        "budget_hit":   hit_budget,
        "source":       "github_api_fallback",
        "complete":     not hit_budget,
        "note":         (
            f"Found {len(matches)} matches across {fetched} files."
            + (" Scan budget reached — narrow with `path`/`ext` for more."
               if hit_budget else "")
        ) if matches else (
            f"No matches for `{pattern}` in {fetched} files scanned."
            + (" Scan budget reached — narrow with `path`/`ext`."
               if hit_budget else "")
        ),
    }


# ── TOOL 5: semantic_search_repo (GitHub code search) ────────────────────────

async def semantic_search_repo(ctx: dict, args: dict) -> dict:
    """Search the connected repo by concept via GitHub Code Search.

    Better than `search_repo` (grep) for "find all files related to X" —
    GitHub's index returns relevant matches even when the literal string
    isn't present.

    args:
      query     str  — concept / symbol (natural language ok)
      language  str? — 'python', 'javascript', 'typescript'
      max       int? — max results (default 10, cap 20)
    """
    user_id    = ctx.get("user_id")
    project_id = ctx.get("project_id")
    query      = ((args or {}).get("query") or "").strip()
    language   = ((args or {}).get("language") or "").strip()
    max_hits   = min(int((args or {}).get("max") or 10), 20)

    if not query:
        return {"ok": False, "error": "query is required"}

    # Iter 212m-169 — BINContext gate.
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    owner, repo, token = rc["owner"], rc["repo"], rc["token"]
    if not owner or not repo:
        return {"ok": False, "error": "Project missing github_owner or github_repo"}

    gh_query = f"{query} repo:{owner}/{repo}"
    if language:
        gh_query += f" language:{language}"

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    import httpx
    from services.http import ext_client
    try:
        async with ext_client(
            "github",
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
        ) as c:
            r = await c.get(
                "https://api.github.com/search/code",
                params={"q": gh_query, "per_page": max_hits},
                headers=headers,
            )
            if r.status_code == 403:
                return {"ok": False,
                        "error": "GitHub search rate limited — try again in 30s"}
            if r.status_code == 422:
                return {"ok": False, "error": f"Invalid search query: {query}"}
            r.raise_for_status()
            data = r.json()
    except httpx.TimeoutException:
        return {"ok": False, "error": "GitHub search timed out"}
    except Exception as e:
        return {"ok": False,
                "error": f"GitHub search failed: {type(e).__name__}: {e}"}

    results = [
        {"path": item["path"], "score": round(item.get("score", 0), 2),
         "source": "github_search"}
        for item in data.get("items", [])
    ]

    # Fall back to a local TF-IDF pass over the cached codebase index
    # when GitHub Code Search came back thin (rate-limit, private repo
    # not yet indexed, etc.). Merge — dedup by path.
    if len(results) < 3:
        try:
            tfidf_hits = await _index_tfidf_search(
                query, user_id, project_id, max_hits - len(results),
            )
            seen = {r["path"] for r in results}
            for h in tfidf_hits:
                if h["path"] not in seen:
                    results.append(h)
                    seen.add(h["path"])
        except Exception as _e:
            logger.debug("[silent-catch] services/local_tools.py:1624 in semantic_search_repo — %r", _e)
            pass

    return {
        "ok":      True,
        "query":   query,
        "total":   data.get("total_count", 0) or len(results),
        "results": results[:max_hits],
        "hint": (
            f"Found {len(results)} files. "
            "Use read_repo_files to read the most relevant ones in parallel."
        ),
    }


async def _index_tfidf_search(query: str, user_id: str,
                              project_id: str, max_hits: int) -> list[dict]:
    """Bag-of-words overlap scorer over the cached codebase index.

    Returns at most `max_hits` results sorted by descending score.
    Empty list on any error so callers can no-op the fallback.
    """
    if max_hits <= 0:
        return []
    try:
        from cto_services.db import get_db as _gdb
        db = _gdb()
        if db is None:
            return []
        idx = await db.cto_codebase_index.find_one(
            {"user_id": user_id, "project_id": project_id},
            {"files": 1, "_id": 0},
        )
        if not idx or not idx.get("files"):
            return []
        q_words = {w for w in query.lower().split() if len(w) > 2}
        if not q_words:
            return []
        scored: list[dict] = []
        for f in idx["files"]:
            blob = (
                (f.get("snippet") or "")
                + " " + (f.get("path") or "")
                + " " + (f.get("role") or "")
            ).lower()
            overlap = sum(1 for w in q_words if w in blob)
            if overlap:
                scored.append({
                    "path":   f.get("path") or "",
                    "score":  round(overlap / max(len(q_words), 1), 2),
                    "source": "index_tfidf",
                })
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:max_hits]
    except Exception as _e:
        logger.debug("[silent-catch] services/local_tools.py:1678 in _index_tfidf_search — %r", _e)
        return []


# ── TOOL 6: get_commit_diff (single-commit patch) ────────────────────────────

async def get_commit_diff(ctx: dict, args: dict) -> dict:
    """Return the diff for one commit.

    Pairs with the brain context's "recent commits" so the model can see
    exactly HOW similar work was done before writing new code.

    args:
      sha  str  — commit SHA (7 or 40 chars)
    """
    user_id    = ctx.get("user_id")
    project_id = ctx.get("project_id")
    sha        = ((args or {}).get("sha") or "").strip()

    if not sha:
        return {"ok": False,
                "error": "sha is required (get it from brain context recent commits)"}

    # Iter 212m-169 — BINContext gate.
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    owner, repo, token = rc["owner"], rc["repo"], rc["token"]
    if not owner or not repo:
        return {"ok": False, "error": "Project missing github_owner or github_repo"}

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    import httpx
    from services.http import ext_client
    try:
        async with ext_client(
            "github",
            timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
        ) as c:
            r = await c.get(
                f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}",
                headers=headers,
            )
            if r.status_code == 404:
                return {"ok": False, "error": f"Commit {sha} not found"}
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        return {"ok": False, "error": f"GitHub API error: {e}"}

    files_changed = [
        {
            "path":      f["filename"],
            "status":    f["status"],
            "additions": f.get("additions", 0),
            "deletions": f.get("deletions", 0),
            "patch":     (f.get("patch") or "")[:600],
        }
        for f in (data.get("files") or [])[:8]
    ]
    commit_info = data.get("commit", {}) or {}
    author = commit_info.get("author") or {}
    return {
        "ok":           True,
        "sha":          sha[:7],
        "message":      commit_info.get("message", ""),
        "author":       author.get("name", ""),
        "date":         author.get("date", ""),
        "files_changed": files_changed,
        "total_files":   len(data.get("files") or []),
    }


# ── TOOL 7: get_repo_info (project metadata) ─────────────────────────────────

async def get_repo_info(ctx: dict, args: dict) -> dict:
    """Return connected project metadata: owner, repo, branch, tech_stack, last task."""
    # Iter 212m-169 — BINContext gate.  This tool is read-only project
    # metadata so we surface owner/repo/branch straight from bin_ctx.
    # Extra metadata (tech_stack, last_task) is fetched from the DB
    # ONLY after ownership is proven by the presence of a valid
    # BINContext for this user (bin_ctx.pid + bin_ctx.bin_id).
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR
    db = get_db()
    extra: dict = {}
    if db is not None:
        try:
            proj = await db.cto_projects.find_one(
                {"project_id": rc["pid"], "user_id": rc["bin_id"]},
                {"_id": 0, "name": 1, "tech_stack": 1, "last_task": 1,
                 "tasks_done": 1},
            )
            if proj:
                extra = {
                    "name":       proj.get("name"),
                    "tech_stack": proj.get("tech_stack", "unknown"),
                    "last_task":  proj.get("last_task"),
                    "tasks_done": proj.get("tasks_done", 0),
                }
        except Exception as e:                       # noqa: BLE001
            logger.debug("get_repo_info metadata lookup failed: %r", e)
    return {
        "ok":           True,
        "project_id":   rc["pid"],
        "github_owner": rc["owner"],
        "github_repo":  rc["repo"],
        "branch":       rc["branch"],
        "has_pat":      bool(rc["token"]),
        **extra,
    }


# ── TOOL: save_finding (persist a conversational audit finding) ─────────────
#
# 2026-08-22 — closes a real gap: when a user asks "check my code for
# security problems" (or any bug/quality audit) conversationally, ORA
# would previously just write a nice markdown report (## CRITICAL /
# ## HIGH / ...) straight into the chat reply — and nothing was ever
# saved. The report vanished into scroll-back with no way to track,
# revisit, or get reminded about those issues later. `cto_open_findings`
# already exists and already backs the reminder banner
# (ScanStatusStrip.jsx) + the Prompt Starter panel's "FROM YOUR REPO"
# suggestions — it was just never fed by conversational audits, only
# by the automated scanner pipelines. This tool lets ORA write ONE
# finding at a time into that same real backlog while it narrates the
# audit, using the exact same persistence helper the scanners use.
async def _verify_chat_finding(
    *, rc: dict, file_: str, line_: int,
) -> tuple[bool, str, str | None]:
    """Robot Fix List B2 — real-only gate. Returns
    (verified, verified_reason, normalized_category).

    A chat-audit finding is verified ONLY when: the file exists in the
    repo at the project's branch, the claimed line is within the
    file's length, AND the static scanner (services.vanguard_scanner)
    independently detects SOMETHING within 2 lines of the claim —
    `normalized_category` is that scanner hit's own rule name, used
    for the canonical id instead of the LLM's free-text title (so the
    same real issue, described two different ways, collapses to one
    id). Never raises — any failure degrades to unverified, never to
    "verified" by default."""
    if not file_:
        return False, "no_file_specified", None
    if line_ <= 0:
        return False, "no_line_specified", None
    try:
        from services.finding_fix_applier import _fetch_file_content
        content, err = await _fetch_file_content(
            rc["owner"], rc["repo"], rc["branch"], file_, rc["token"],
        )
    except Exception as e:                                # noqa: BLE001
        logger.warning("save_finding verify fetch failed: %r", e)
        return False, "repo_unreadable", None
    if err:
        reason = "file_not_found" if err == "file_not_found" else "repo_unreadable"
        return False, reason, None
    total_lines = content.count("\n") + 1
    if line_ > total_lines:
        return False, "line_out_of_range", None
    try:
        from services.vanguard_scanner import scan_text
        hits = scan_text(content, file_) or []
    except Exception as e:                                # noqa: BLE001
        logger.warning("save_finding verify scan failed: %r", e)
        return False, "scan_failed", None
    for h in hits:
        h_line = h.get("line") or 0
        if abs(int(h_line) - line_) <= 2:
            category = h.get("name") or h.get("rule") or ""
            if category:
                return True, "", category
    return False, "not_detected_by_scanner", None


async def save_finding(ctx: dict, args: dict) -> dict:
    """Persist one security/bug/quality finding discovered during a
    conversational audit into the user's real findings backlog (the
    same store the automated scanners write to) — call this once per
    finding whenever you report a CRITICAL/HIGH/MEDIUM/LOW audit
    result in chat, so it can be tracked and the user can be reminded
    later instead of it only existing as chat text."""
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR

    a = args or {}
    title = (a.get("title") or "").strip()
    severity = (a.get("severity") or "").strip().lower()
    if not title:
        return {"ok": False, "error": "title is required"}
    if severity not in ("critical", "high", "medium", "low"):
        return {"ok": False, "error": "severity must be one of: critical, high, medium, low"}

    file_ = (a.get("file") or "").strip()
    try:
        line_ = int(a.get("line") or 0)
    except (TypeError, ValueError):
        line_ = 0

    db = get_db()
    if db is None:
        return {"ok": False, "error": "database unavailable"}

    # Robot Fix List B1/BE2 — resolve the SAME effective account
    # fix_list reads (team member -> owner's shared id), not the
    # caller's own raw bin_id. Without this, a team member's own
    # chat-saved findings were written under an id fix_list never
    # queries and silently never appeared.
    from services.finding_scope import resolve_findings_scope
    scope = await resolve_findings_scope(
        db, caller_user_id=rc["bin_id"], project_id=rc["pid"], level="write",
    )
    effective_user_id = scope["user_id"]

    verified, verified_reason, normalized_category = await _verify_chat_finding(
        rc=rc, file_=file_, line_=line_,
    )
    rule_slug = (
        normalized_category
        if verified and normalized_category
        else (re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "finding")
    )

    # B2 — a scanner-origin finding already covering this exact
    # file+line+category wins; the chat-audit duplicate is dropped
    # rather than creating a second row for the same real issue.
    if verified and normalized_category:
        existing_scanner_row = await db.cto_open_findings.find_one({
            "user_id": effective_user_id, "project_id": rc["pid"],
            "file": file_, "line": line_, "status": "open",
            "scanner": {"$ne": "ora_chat_audit"},
            "rule_id": normalized_category,
        })
        if existing_scanner_row:
            return {
                "ok": True, "saved": False, "severity": severity,
                "finding_id": existing_scanner_row.get("finding_id"),
                "file": file_, "line": line_,
                "note": "Already tracked by an automated scan — not duplicated.",
            }

    # 2026-10 — C3 fix. `a.get("description")`/`a.get("fix_hint")` is
    # whatever free text the model wrote — when the user pasted code
    # containing a REAL secret and asked ORA to review it, the model
    # would often restate that raw value verbatim in its own
    # description, and this tool stored it exactly as written. Mask
    # before it ever reaches `finding` (so every downstream reader —
    # Fix List, the mascot, /findings — gets the masked version, not
    # just the persisted row).
    from services.secret_masking import redact_secrets_in_text
    finding = {
        "scanner":  "ora_chat_audit",
        "id":       rule_slug,
        "severity": severity,
        "file":     file_,
        "line":     line_,
        "title":    redact_secrets_in_text(title[:200]),
        "message":  redact_secrets_in_text((a.get("description") or "")[:500]),
        "fix_hint": redact_secrets_in_text((a.get("fix_hint") or "")[:300]),
        "verified": verified,
        "verified_reason": "" if verified else verified_reason,
    }

    from services.loop_full_scan import persist_findings_to_backlog
    try:
        written = await persist_findings_to_backlog(
            db, user_id=effective_user_id, project_id=rc["pid"],
            findings=[finding], scan_source="ora_chat_audit",
        )
    except Exception as e:                             # noqa: BLE001
        logger.warning("save_finding persist failed: %r", e)
        return {"ok": False, "error": "failed to save finding"}

    return {
        "ok":       True,
        "saved":    written > 0,
        "severity": severity,
        "verified": verified,
        # 2026-08-23 — findings-to-fix bridge. Same deterministic id
        # formula as persist_findings_to_backlog (loop_full_scan.py)
        # so orchestrator.py can track this finding and, later, the
        # fix pipeline can write back "resolved" against the exact
        # same row.
        "finding_id": f"ora_chat_audit::{file_}:{line_}:{rule_slug}",
        "file":     file_,
        "line":     line_,
        "title":    finding["title"],
        "message":  finding["message"],
        "fix_hint": finding["fix_hint"],
        "note": (
            "Recorded, but could not be independently verified "
            f"({verified_reason}) — it won't appear in the Fix List "
            "or suggestions until it is."
            if not verified else
            "Saved to the user's findings backlog — it will surface in "
            "their reminder strip and personalized suggestions."
            if severity in ("critical", "high") else
            "Recorded. Note: medium/low severity findings don't surface "
            "on the reminder strip by design — only critical/high do."
        ),
    }


# Severity rank for worst-first ordering. Mongo string sort would order
# alphabetically (critical, high, low, medium) — rank in Python instead.
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


async def list_findings(ctx: dict, args: dict) -> dict:
    """List the project's OPEN, verified findings, worst first.

    Iter 422 — Fix 2 (2026-11-29 retest): the dashboard chat had NO
    way to read findings — only save_finding existed, and the findings
    readers (get_backlog etc.) live only in the admin /ora chat — so
    "Fix the top finding" could never name one and looped apologising
    about "formatting trouble". Read-only: never writes, never touches
    the write gates. Scope + verified-filter reuse
    resolve_findings_scope / verified_only_filter — the same helpers
    every other findings consumer uses — so a row from another project
    or user can never leak across. The `severity` argument is validated
    as a plain string against the known enum: a Mongo-operator payload
    ({"$ne": ...}) is rejected, never run as a query.
    """
    rc = _repo_ctx_from(ctx)
    if rc is None:
        return _NO_BIN_CTX_ERROR

    a = args or {}
    severity = a.get("severity")
    if severity is not None:
        if not isinstance(severity, str) or severity.lower() not in _SEVERITY_RANK:
            return {"ok": False,
                    "error": "severity must be one of: critical, high, medium, low, info"}
        severity = severity.lower()
    try:
        limit = int(a.get("limit") or 20)
    except (TypeError, ValueError):
        return {"ok": False, "error": "limit must be an integer"}
    limit = max(1, min(limit, 100))

    db = get_db()
    if db is None:
        return {"ok": False, "error": "database unavailable"}

    from fastapi import HTTPException as _HTTPException

    from services.finding_scope import (
        _row_to_finding,
        resolve_findings_scope,
        verified_only_filter,
    )
    try:
        scope = await resolve_findings_scope(
            db, caller_user_id=rc["bin_id"], project_id=rc["pid"],
            level="read",
        )
    except _HTTPException as e:
        return {"ok": False, "error": e.detail, "status": e.status_code}

    base = {"user_id": scope["user_id"], "project_id": scope["project_id"],
            "status": "open", **verified_only_filter()}
    query = dict(base)
    if severity:
        query["severity"] = severity
    rows = await db.cto_open_findings.find(query, {"_id": 0}).to_list(limit)
    rows.sort(key=lambda r: _SEVERITY_RANK.get(
        str(r.get("severity", "")).lower(), 99))
    findings = [_row_to_finding(r) for r in rows]
    total_open = await db.cto_open_findings.count_documents(base)
    return {"ok": True, "findings": findings,
            "total_open": total_open,
            "top": findings[0] if findings else None}


# ── TOOL 8: execute_bash (read-only local pod filesystem) ────────────────────
#
# Iter 138 — closes the "ORA can't inspect /app/ files" gap that caused
# the model to hallucinate file contents or mis-use the aurem-handoff
# fence whenever the user asked to run a literal terminal command
# (`cat /app/...`, `find /app/backend/...`). The earlier catalog only
# had GitHub-API tools, so anything on the LOCAL pod filesystem was
# inaccessible. We now ship a tightly-scoped, read-only shell runner.
#
# Safety contract (do NOT relax without an audit):
#   - Allowlist of binaries (no shell builtins, no chained `; rm`)
#   - 15 s wall-clock cap
#   - 8 KB stdout / 1 KB stderr cap to prevent context bloat
#   - No env passthrough required — inherits the worker's env so
#     paths like /app are reachable but no extra secrets get exposed
#   - SEC-001 fix (2026-01-22): runs via `create_subprocess_exec` with
#     an argv list (NO shell). Any shell metacharacter (`|`,`;`,`&`,
#     `` ` ``,`$`,`>`,`<`) is hard-rejected before parsing. Pipes/
#     redirects/chaining/substitution are intentionally NOT supported
#     — a prior version gated only the first token then ran the full
#     string via `create_subprocess_shell`, which let a piped/chained
#     non-allowlisted command (e.g. `cat foo | rm -rf /`) execute.
_BASH_ALLOWED = {
    "cat", "head", "tail", "grep", "find", "ls", "wc",
    "sed", "awk", "echo", "pwd", "stat", "tree", "file",
    "which", "whereis", "basename", "dirname", "sort", "uniq",
    "cut", "tr", "true", "false",
}


async def execute_bash(ctx: dict, args: dict) -> dict:
    """Run a READ-ONLY bash command on the local pod filesystem.

    args:
      command: str — the bash command (first token must be allowlisted)

    SECURITY (Iter 212m-168): This tool exposes the local pod
    filesystem (`/app`, `/tmp`, `/var/log`, etc.) — which contains
    the internal AUREM codebase.  It MUST NOT be exposed to
    end-user (customer) chat sessions or the LLM will surface AUREM
    internal paths when the user asks about *their* connected repo
    ("which repo are you working on?" → LLM inspects /app/backend and
    reports auremcto internals — privacy + correctness bug).

    Only founder/admin sessions (ctx["is_founder"] is True) are
    allowed to invoke this tool.  Regular users see a clear refusal
    that redirects them to the GitHub-scoped tools.
    """
    import asyncio
    import shlex

    # Iter 212m-168 — HARD gate.  ctx.is_founder is populated by the
    # orchestrator from the authenticated user's role.  Anonymous /
    # regular / paid users never see this tool in the catalog either
    # (see orchestrator.py filter), but this belt-and-braces check
    # blocks any LLM that hallucinates the tool name from succeeding.
    #
    # Iter 212m-169 — Additional BINContext defence.  When a BINContext
    # is present (project-scoped chat), we ALSO require bin_ctx.is_founder.
    # This closes the theoretical bypass where a founder starts a chat
    # session (ctx.is_founder=True from JWT) but is currently scoped to
    # a project marked non-founder in bin_ctx — we defer to the stricter
    # of the two.  When there is no bin_ctx (Home chat), we fall back
    # to ctx.is_founder alone.
    if not bool(ctx.get("is_founder")):
        return {
            "ok": False,
            "error": (
                "execute_bash is restricted to founder/admin accounts. "
                "For the user's connected repo, use `read_repo_file`, "
                "`read_repo_files`, `list_repo_files`, `search_repo`, "
                "or `semantic_search_repo` — those are the ONLY tools "
                "that read the user's own GitHub repo.  Never inspect "
                "local pod paths (/app, /tmp, /var, /etc, /usr) — "
                "those are internal AUREM server paths, not the user's "
                "codebase."
            ),
        }
    _bc = (ctx or {}).get("bin_ctx")
    if _bc is not None and not bool(getattr(_bc, "is_founder", False)):
        return {
            "ok": False,
            "error": (
                "execute_bash is restricted to founder/admin accounts. "
                "Use GitHub-scoped tools instead."
            ),
        }

    cmd = (args or {}).get("command", "").strip()
    if not cmd:
        return {"ok": False, "error": "command is required"}

    # Iter 212m-170 — ORA ABSOLUTE BOUNDARY on execute_bash args.
    # Even for founders, /app/*, /tmp/*, /var/*, /etc/*, /usr/*,
    # /root/*, /home/* paths are OFF-LIMITS unless the founder has
    # explicitly enabled debug_mode on their ORAContext (which is
    # itself gated on is_founder=True at build time).  This means
    # the DEFAULT founder session cannot inspect the AUREM pod
    # filesystem — they must opt-in to debug_mode first (via the
    # admin panel toggle, tracked in ORAContext.debug_mode).
    #
    # Iter 388t — Bug 20 fix.  Founder-pod-debug mode (is_founder
    # AND no project attached) is a SECOND escape hatch specifically
    # for the founder's own no-project workspace.  It runs the
    # additional `validate_founder_pod_command` safety check
    # (no `;`/`&&`/`||` chaining, no `..` traversal, path args
    # confined to /app, /tmp, /var, /etc, /usr and outside the
    # secret denylist) BEFORE lifting the ora-boundary refusal.
    #
    # Non-founder sessions never reach this point (blocked above),
    # but the boundary check runs anyway as defence-in-depth.
    from services.ora_context import (
        path_hits_ora_boundary,
        validate_founder_pod_command,
    )
    _hit = path_hits_ora_boundary(cmd)
    if _hit is not None:
        # Founder + debug_mode → allow.  Founder + pod-mode (no
        # project) → allow after the founder-pod command validator
        # accepts the command.  Every other combination refuses.
        _founder_pod = bool(ctx.get("founder_pod_mode"))
        allow = (
            _bc is not None
            and bool(getattr(_bc, "is_founder", False))
            and bool(getattr(_bc, "debug_mode", False))
        )
        if not allow and _founder_pod:
            # Run the extra safety validator before unlocking.  If
            # the founder's command trips a rule (chaining, traversal,
            # path outside allowlist, secret denylist), we refuse
            # here with a specific reason so the founder can fix it.
            _ok, _reason = validate_founder_pod_command(cmd)
            if _ok:
                allow = True
            else:
                return {
                    "ok": False,
                    "error": (
                        f"execute_bash refused (founder-pod-mode safety): {_reason}"
                    ),
                    "error_class": "founder_pod_validation",
                }
        if not allow:
            # Iter 212m-171 — log to audit_log so /admin/boundary-probes
            # can surface it as an admin overview tile.
            try:
                from cto_services.db import get_db
                from datetime import datetime, timezone
                _db = get_db()
                if _db is not None:
                    await _db.audit_log.insert_one({
                        "ts": datetime.now(timezone.utc),
                        "event": "ora_boundary_violation",
                        "user_id": ctx.get("user_id"),
                        "is_founder": bool(getattr(_bc, "is_founder", False))
                                      if _bc else False,
                        "cmd_head": cmd[:120],
                        "hit": _hit,
                    })
            except Exception as _e:
                logger.debug("[silent-catch] services/local_tools.py:1922 in execute_bash — %r", _e)
                pass
            return {
                "ok": False,
                "error": (
                    f"execute_bash refused: the command references "
                    f"ORA-internal path `{_hit}` which is OFF-LIMITS in "
                    f"normal mode.  If you are a founder developing "
                    f"AUREM itself, enable Debug Mode in the admin "
                    f"panel and start a new chat session."
                ),
                "error_class": "ora_boundary_violation",
            }


    # SEC-001 fix (audit 2026-01-22) — the old gate only checked the
    # FIRST token against the allowlist but still ran the WHOLE string
    # via create_subprocess_shell. `cat foo | rm -rf /` passed the gate
    # (first token "cat") yet the shell happily executed the piped
    # `rm`. Same hole for `&&`, `;`, `$(...)`, backticks, `>` redirects.
    # Fix: (1) hard-reject any shell metacharacter outright — this is
    # a read-only inspection tool, it never needs pipes/redirects/
    # substitution/chaining; (2) run via create_subprocess_exec with
    # an argv list so there is no shell to interpret metacharacters
    # even if one slipped through.
    _SHELL_METACHARS = set('|;&`$><\n')
    if any(ch in cmd for ch in _SHELL_METACHARS):
        return {
            "ok": False,
            "error": (
                "execute_bash refused: pipes, redirects, command "
                "chaining (`|`, `;`, `&&`, `>`, `$()`, backticks) are "
                "not permitted. Run one plain read-only command at a "
                "time, e.g. `grep -rn pattern dir` (use its own flags "
                "instead of piping to `head`)."
            ),
            "error_class": "shell_metachar_blocked",
        }

    # Parse first token to gate against the allowlist. We use shlex so
    # quoted paths don't trip the parser.
    try:
        tokens = shlex.split(cmd)
        first_word = tokens[0]
    except (ValueError, IndexError) as e:
        return {"ok": False, "error": f"shell parse error: {e}"}

    # Strip a leading path so the LLM can write `/usr/bin/cat …` too.
    binary = first_word.rsplit("/", 1)[-1]
    if binary not in _BASH_ALLOWED:
        return {
            "ok": False,
            "error": (
                f"Command '{binary}' not allowed. Only read-only "
                f"commands permitted: {', '.join(sorted(_BASH_ALLOWED))}."
            ),
        }

    # 2026-09-30 — SECURITY FIX (Medium, code-read audit): this tool is
    # documented above as "read-only local pod filesystem" (see the
    # "TOOL 8" banner), but `sed -i`/`--in-place` writes files in place
    # and `find ... -delete`/`-exec`/`-execdir`/`-ok`/`-okdir`/`-fprint*`
    # can delete or overwrite arbitrary files the pod process can reach
    # — neither was actually blocked, only implied by the comment.
    # `create_subprocess_exec` (below) already means no shell is
    # involved, so this only needs to catch the primaries/flags that
    # give sed/find a write/delete side effect; every other sed/find
    # use (the vast majority — filtering, printing, searching) stays
    # exactly as capable as before.
    def _sed_is_inplace(tok: str) -> bool:
        if tok.startswith("--in-place"):
            return True
        if tok.startswith("--") or not tok.startswith("-") or len(tok) < 2:
            return False
        # Single-dash short-option cluster (GNU getopt lets sed's flags
        # combine, e.g. `-ni` == `-n -i`) — 'i' anywhere in the cluster
        # means in-place, regardless of position or an attached backup
        # suffix (`-i.bak`).
        return "i" in tok[1:]

    _DANGEROUS_FLAGS = {
        "sed": _sed_is_inplace,
        "find": lambda tok: tok in (
            "-delete", "-exec", "-execdir", "-ok", "-okdir",
            "-fprintf", "-fprint", "-fprint0", "-fls",
        ),
    }
    _flag_is_dangerous = _DANGEROUS_FLAGS.get(binary)
    if _flag_is_dangerous and any(_flag_is_dangerous(t) for t in tokens[1:]):
        return {
            "ok": False,
            "error": (
                f"execute_bash refused: '{binary}' was used with a "
                f"flag that writes, deletes, or executes rather than "
                f"reads (e.g. sed -i, find -delete/-exec). This tool "
                f"is read-only — use it without that flag, or use the "
                f"proper write tool (edit_repo_file / write_repo_file) "
                f"for an actual change."
            ),
            "error_class": "write_flag_blocked",
        }

    try:
        proc = await asyncio.create_subprocess_exec(
            *tokens,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=15.0,
        )
        return {
            "ok": proc.returncode == 0,
            "stdout": stdout_b.decode("utf-8", errors="replace")[:8000],
            "stderr": stderr_b.decode("utf-8", errors="replace")[:1000],
            "exit_code": proc.returncode,
            "command": cmd[:200],
        }
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception as _e:
            logger.debug("[silent-catch] services/local_tools.py:1974 in execute_bash — %r", _e)
            pass
        return {"ok": False, "error": "Command timed out after 15s"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ── Catalog ───────────────────────────────────────────────────────────────────

_ALL_TOOL_SPECS: list[dict] = [
    {
        "name": "read_repo_file",
        "description": (
            "Fetch the FULL TEXT of ONE file in the connected repo by path. "
            "Use whenever you need to verify a bug claim, read code, or quote actual lines. "
            "Strongly preferred over asking the user to paste. "
            "For multiple files, prefer read_repo_files (parallel, faster)."
        ),
        "args_spec": {
            "path":  "string — repo-relative path e.g. 'backend/routers/auth.py'",
            "lines": "optional [start,end] line range, 1-indexed inclusive",
        },
    },
    {
        "name": "read_repo_files",
        "description": (
            "Fetch UP TO 6 files from the connected repo IN PARALLEL — same as "
            "read_repo_file but faster for multi-file tasks. Use this when you "
            "need to read multiple files before planning a fix. "
            "Example: security fix touching 5 routers = 1 call vs 5 sequential calls."
        ),
        "args_spec": {
            "paths": "array of strings — up to 6 repo-relative file paths",
            "lines": "optional [start,end] applied to ALL files",
        },
    },
    {
        "name": "patch_repo_file",
        "description": (
            "Part B4 — the DEFAULT way to edit an EXISTING file. Give the "
            "exact current text (`old_value`) and what it should become "
            "(`new_value`) — only that one spot changes, everything else "
            "in the file is left byte-for-byte untouched. PREFER THIS over "
            "write_repo_file for anything short of a genuine full-file "
            "rewrite: regenerating a whole file body risks silently "
            "dropping unrelated code (a real incident dropped 4 top-level "
            "imports from App.jsx during a 'change the footer text' edit "
            "— see AGENTS.md). `old_value` must match EXACTLY ONCE in the "
            "CURRENT file — if you're not sure it's still current, "
            "read_repo_file first. Runs the same Vanguard/syntax/test-file "
            "safety gates as write_repo_file."
        ),
        "args_spec": {
            "path":            "string — repo-relative file path",
            "old_value":       "string — exact existing text, must be unique in the file",
            "new_value":       "string — replacement text",
            "commit_message":  "optional string",
        },
    },
    {
        "name": "write_repo_file",
        "description": (
            "Iter 212m-6 — Commit a SINGLE file directly to the connected "
            "repo with the supplied full content. Reserve this for a "
            "genuine full-file rewrite or a brand-new file — for any "
            "targeted change to an EXISTING file, use patch_repo_file "
            "instead (old_value -> new_value); regenerating the whole "
            "body risks silently dropping unrelated code that wasn't "
            "part of the actual ask. DO NOT use for multi-file refactors — "
            "for those, emit an `aurem-handoff` brief instead so the task "
            "queue runs the full agent+verify pipeline.\n"
            "\n"
            "Vanguard regex scans the patch before commit; critical findings "
            "block the write. Returns the commit SHA + html_url. The file's "
            "FULL new body is required — we don't apply diffs in-place."
        ),
        "args_spec": {
            "path":            "string — repo-relative file path",
            "content":         "string — COMPLETE new file body (no diff, no ellipses)",
            "commit_message":  "optional string — defaults to 'AUREM: edit <path>'",
        },
    },
    {
        "name": "get_repo_structure",
        "description": (
            "Iter 212m-7 — Return cached function / class / @router / export "
            "symbol map for the connected project. Built lazily by every "
            "successful `read_repo_file` call in this session. Use this "
            "WHEN: the user asks 'what functions exist in X', 'list all "
            "routes', 'show the class names in foo.py' AFTER a prior read. "
            "Returns immediately from in-memory cache — no GitHub round-trip."
        ),
        "args_spec": {
            "path": "optional string — single-file scope. Omit for whole-project map.",
        },
    },
    {
        "name": "list_repo_files",
        "description": (
            "List files in the connected repo tree. Use to discover file structure "
            "before reading specific files. Supports glob patterns. "
            "Example: list all Python routers → path='backend/routers', ext='.py'"
        ),
        "args_spec": {
            "path":    "optional string — sub-directory to list (default: root)",
            "pattern": "optional glob pattern e.g. '*.py', 'routers/*.py', '**/*.jsx'",
            "max":     "optional int — max results (default 150)",
        },
    },
    {
        "name": "search_repo",
        "description": (
            "Search for a pattern across files in the connected repo. "
            "Use to find all occurrences of a bug pattern, import, or function. "
            "Example: find all verify_exp=False → pattern='verify_exp.*False', ext='.py'"
        ),
        "args_spec": {
            "pattern": "string — text or regex to search for",
            "path":    "optional string — limit to this directory",
            "ext":     "optional string — limit to this extension e.g. '.py'",
            "max":     "optional int — max matching files (default 20)",
        },
    },
    {
        "name": "semantic_search_repo",
        "description": (
            "Search the connected repo by CONCEPT or symbol using GitHub Code Search. "
            "USE THIS FIRST before search_repo when you need to find files related to "
            "a concept like 'authentication', 'rate limiting', 'payment processing'. "
            "Returns file paths ranked by relevance. Then use read_repo_files to read "
            "them. Example: query='JWT token validation' finds auth.py, middleware.py, "
            "utils/token.py even if they don't contain the exact phrase."
        ),
        "args_spec": {
            "query":    "string — concept or symbol to find (natural language ok)",
            "language": "optional string — 'python', 'javascript', 'typescript'",
            "max":      "optional int — max results, default 10",
        },
    },
    {
        "name": "get_commit_diff",
        "description": (
            "Get the full diff for a specific commit — shows exactly what files "
            "changed and how. Use this when the project brain shows recent commits "
            "and you want to understand HOW similar work was done before writing "
            "new code. Example: brain shows 'added Stripe webhook handler 2 days "
            "ago' → call get_commit_diff with that SHA to see the exact pattern used."
        ),
        "args_spec": {
            "sha": "string — commit SHA (7 or 40 chars, from brain context recent commits)",
        },
    },
    {
        "name": "get_repo_info",
        "description": (
            "Get connected project metadata: owner, repo, branch, tech stack, "
            "last task, tasks completed. Call this first if you're unsure what "
            "project is connected."
        ),
        "args_spec": {},
    },
    {
        "name": "save_finding",
        "description": (
            "Persist ONE security/bug/quality finding into the user's "
            "real, trackable findings backlog. Call this ONCE PER "
            "FINDING whenever you report a CRITICAL/HIGH/MEDIUM/LOW "
            "issue during a security review, bug hunt, or code-quality "
            "audit in chat — e.g. after saying '## CRITICAL — JWT secret "
            "has an insecure default fallback value (auth.py:42)', "
            "immediately call this "
            "tool with that same title/severity/file/line so it's saved, "
            "not just printed in the chat text. Without this call, the "
            "finding disappears the moment the chat scrolls — nothing "
            "gets tracked, reminded about later, or shown as 'fixed'."
        ),
        "args_spec": {
            "title":       "string — short finding title, e.g. 'JWT secret has an insecure default fallback value'",
            "severity":    "string — one of: critical, high, medium, low",
            "file":        "string (optional) — file path the issue is in",
            "line":        "integer (optional) — line number",
            "description": "string (optional) — 1-2 sentence explanation",
            "fix_hint":    "string (optional) — short suggested fix",
        },
    },
    {
        "name": "list_findings",
        "description": (
            "List the project's OPEN, verified findings, worst first "
            "(critical, then high, then medium, then low). Call this "
            "FIRST whenever the user asks to fix, review, or prioritise "
            "findings — e.g. 'fix the top finding' — so you name a REAL "
            "finding (file + line + severity) instead of guessing. "
            "Read-only: it never changes anything. Pass an optional "
            "`severity` to narrow to one level."
        ),
        "args_spec": {
            "severity": "string (optional) — one of: critical, high, medium, low, info",
            "limit": "integer (optional) — max findings to return, default 20, max 100",
        },
    },
    {
        "name": "execute_bash",
        "description": (
            "Run a READ-ONLY bash command on the LOCAL pod filesystem "
            "(everything under /app/, /tmp/, /var/log/, etc.). Use this "
            "whenever the user asks you to 'run this terminal command', "
            "'cat /app/...', 'find /app/backend/...', or any inspection "
            "of files that are NOT in the connected GitHub repo. NEVER "
            "fabricate the output — always call this tool and return the "
            "EXACT stdout. Only safe read-only binaries are allowed: "
            "cat, head, tail, grep, find, ls, wc, sed, awk, echo, pwd, "
            "stat, tree, file, which, whereis, basename, dirname, sort, "
            "uniq, cut, tr. Hard caps: 15 s wall-clock, 8 KB stdout."
        ),
        "args_spec": {
            "command": "string — the bash command to run (read-only only)",
        },
    },
    {
        "name": "browser",
        "description": (
            "2026-09 · REAL browser diagnostic tool — visits a PUBLIC page, "
            "can click/fill/submit, and returns REAL evidence (accessibility "
            "snapshot, console errors, network log, optional screenshot). "
            "USE THIS whenever a user reports 'my form doesn't work' / 'my "
            "button doesn't do anything' / 'my page doesn't load' — actually "
            "TRY the interaction and report what really happened, don't "
            "guess from code alone. Pass the FULL sequence of steps in ONE "
            "call (e.g. navigate, fill, click submit, then console_errors + "
            "network_log) — this runs as ONE browser session, not multiple "
            "round-trips. PUBLIC pages only — no login/credentials, ever. "
            "Blocked: localhost/private IPs, file://, data:, ftp. Max 3 "
            "navigations per call."
        ),
        "args_spec": {
            "steps": (
                "array of step objects, each one of: "
                "{action:'navigate', url} / {action:'click', sel} / "
                "{action:'fill', sel, val} / {action:'submit', sel} / "
                "{action:'wait_for', sel, timeout?} / {action:'back'} / "
                "{action:'a11y_snapshot'} (text tree — PREFER this over "
                "screenshot for reasoning) / {action:'console_errors'} / "
                "{action:'network_log'} / {action:'screenshot'} (max 1/call) "
                "/ {action:'close'}. `sel` is a CSS selector."
            ),
        },
    },
] + _WEB_TOOL_SPECS + _DEV_TOOL_SPECS + _VERCEL_TOOL_SPECS + _CONTEXT7_TOOL_SPECS + _SEQUENTIAL_THINKING_TOOL_SPECS

# ── Dispatch table ────────────────────────────────────────────────────────────

LOCAL_TOOLS: dict[str, callable] = {
    "read_repo_file":       read_repo_file,
    "read_repo_files":      read_repo_files,
    "write_repo_file":      write_repo_file,
    "patch_repo_file":      patch_repo_file,
    "get_repo_structure":   get_repo_structure,
    "list_repo_files":      list_repo_files,
    "search_repo":          search_repo,
    "semantic_search_repo": semantic_search_repo,
    "get_commit_diff":      get_commit_diff,
    "get_repo_info":        get_repo_info,
    "save_finding":         save_finding,
    "list_findings":        list_findings,
    "execute_bash":         execute_bash,
    "browser":              _browser_tool,
    **_WEB_TOOLS,
    **_DEV_TOOLS,
    **_VERCEL_TOOLS,
    **_CONTEXT7_TOOLS,
    **_SEQUENTIAL_THINKING_TOOLS,
}

# Fix #19 -- single source of truth. TOOL_SPECS is derived from
# LOCAL_TOOLS (the dispatch table above): a tool is advertised if
# and only if it has an implementation here. The schema dicts
# themselves still live where they are written -- the core literal
# (_ALL_TOOL_SPECS, above) and the per-domain *_TOOL_SPECS lists --
# because a callable carries no description or parameters; what
# LOCAL_TOOLS decides is WHICH specs are published. Any drift in
# either direction fails loudly at import instead of silently
# dropping a tool (the four past incidents: 13 Vercel tools, Feb
# 2026; save_finding, 2026-08-22; get_library_docs, 2026-09-07;
# sequential_thinking, 2026-09-07). Order is deliberately the
# assembled spec order, not the LOCAL_TOOLS order: the two differ
# today only in that the core literal lists patch_repo_file before
# write_repo_file while LOCAL_TOOLS lists them the other way round,
# and reordering the model-facing tools payload is out of scope
# for this structural fix.
_SPECS_BY_NAME = {spec["name"]: spec for spec in _ALL_TOOL_SPECS}
if len(_SPECS_BY_NAME) != len(_ALL_TOOL_SPECS):
    raise RuntimeError(
        "Fix #19: duplicate tool name(s) in the assembled TOOL_SPECS "
        f"({len(_ALL_TOOL_SPECS)} specs, {len(_SPECS_BY_NAME)} unique names)"
    )
_missing_specs = [name for name in LOCAL_TOOLS if name not in _SPECS_BY_NAME]
_orphan_specs = [name for name in _SPECS_BY_NAME if name not in LOCAL_TOOLS]
if _missing_specs or _orphan_specs:
    raise RuntimeError(
        "Fix #19: tool registration drift between LOCAL_TOOLS and "
        f"TOOL_SPECS -- tools without a spec: {_missing_specs}; "
        f"specs without an implementation: {_orphan_specs}"
    )
TOOL_SPECS: list[dict] = [
    spec for spec in _ALL_TOOL_SPECS if spec["name"] in LOCAL_TOOLS
]


_WRITE_TOOLS = frozenset({"write_repo_file", "patch_repo_file"})
_SCOPE_DISCOVERY_TOOLS = frozenset({
    "read_repo_file", "read_repo_files", "list_repo_files",
    "search_repo", "semantic_search_repo", "get_repo_structure",
})
# 2026-12-29 ReDoS fix (18-tricks audit): the old pattern
# (?:[\w./_-]+/)*[\w._-]+\.(?:ext) backtracks catastrophically —
# a user prompt of "a/"*4000 + "!" pinned the (single) worker's
# event loop for >5 s, and _current_scope runs this on every write
# tool call. Candidate tokens are now scanned with one linear
# character-class pass and validated in plain code: no nested
# quantifiers, no backtracking, same accepted path shapes.
_EXPLICIT_PATH_EXTS = frozenset({
    "jsx", "tsx", "yaml", "toml", "html", "json", "js", "ts", "py",
    "yml", "md", "css", "sh", "env", "sql", "go", "rs", "java", "kt",
    "swift", "rb", "php", "cs", "cpp", "hpp", "c", "h",
})
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+")


def _explicit_paths_in_prompt(prompt: str) -> set[str]:
    """Part C — file paths the user's OWN message named explicitly.
    Same shape of check as MessageBubble.jsx's extractShipFiles on
    the frontend (deliberately consistent — a path the user typed
    is always in scope without needing a read first)."""
    out: set[str] = set()
    for token in _PATH_TOKEN_RE.findall(prompt or ""):
        token = token.rstrip(".-")
        if not token or len(token) > 200 or "." not in token:
            continue
        stem, _, ext = token.rpartition(".")
        if stem and ext in _EXPLICIT_PATH_EXTS:
            out.add(token)
    return out


def _normalize_scope_path(p: str) -> str:
    """Canonical repo-relative form for scope comparison (Part XIV
    a2): collapse `./`, `//`, `/./` so `./foo.py`, `src//foo.py` and
    `foo.py` all match the same scope entry. The old exact-set
    membership BLOCKED legitimate in-scope writes on spelling
    alone (fail-closed false positive, not a bypass — no spelling
    could ever smuggle a write past the gate). `..` segments are
    left intact: a path containing one never matches a clean scope
    entry, and write_repo_file rejects it downstream anyway."""
    if not p or not isinstance(p, str):
        return ""
    norm = posixpath.normpath(p.strip().lstrip("/"))
    return "" if norm == "." else norm


def _current_scope(ctx: dict) -> set[str]:
    scope = set(ctx.get("scope_files") or set())
    scope |= _explicit_paths_in_prompt(ctx.get("user_prompt") or "")
    return {_normalize_scope_path(p) for p in scope
            if _normalize_scope_path(p)}


def _check_write_scope(name: str, args: dict, ctx: dict) -> Optional[dict]:
    """Part C of the 2026-02 context-confusion architecture fix —
    deterministic, pre-emptive scope boundary at the tool-call layer.
    Returns a blocked `{"ok": False, ...}` result if this write falls
    outside the turn's accumulated scope; None to let it proceed.

    Part XIV (a1/a3) — BEHAVIOUR CHANGE: an EMPTY scope now BLOCKS
    the write instead of allowing it. The old early return ("no
    boundary to enforce against") let the very first write of a turn
    target any repo-relative path — the gate's own docstring ("a
    write can only target a file this turn has actually discovered
    or that the user explicitly named") was false on the first call.
    Scope has three sources — paths named in the user's own prompt,
    the orchestrator's task-state pre-seed, and prior read/list/
    search calls — so a write the user asked for by name still
    passes on the first call; a write to an unnamed, undiscovered
    file must now read/list/search it first. Single-shot-write
    flows that relied on the old allowance break loudly (with
    instructions) instead of silently writing anywhere.
    """
    path = (args or {}).get("path") or ""
    if not path:
        return None
    scope = _current_scope(ctx)
    if not scope:
        # Nothing discovered/named yet this turn — fail CLOSED.
        logger.warning(
            "Part-C scope gate BLOCKED %s(path=%r) — empty scope: "
            "no file discovered or named yet this turn", name, path,
        )
        return {
            "ok": False,
            "error": (
                f"Tool {name} blocked: `{path}` is outside scope — "
                "no file has been discovered or named yet this turn. "
                "Call read_repo_file, list_repo_files, or search_repo "
                "on that exact path first, or have the user name the "
                "file — a write can only target a file this turn has "
                "actually discovered or that the user explicitly named."
            ),
            "error_class": "scope_blocked",
            "system_signal": "scope_blocked",
        }
    if _normalize_scope_path(path) in scope:
        return None
    logger.warning(
        "Part-C scope gate BLOCKED %s(path=%r) — outside this turn's "
        "discovered/named scope %r", name, path, sorted(scope)[:10],
    )
    return {
        "ok": False,
        "error": (
            f"Tool {name} blocked: `{path}` is outside this turn's "
            "confirmed scope. Call read_repo_file, list_repo_files, "
            "or search_repo on that exact path first — a write can "
            "only target a file this turn has actually discovered or "
            "that the user explicitly named."
        ),
        "error_class": "scope_blocked",
        "system_signal": "scope_blocked",
    }


def _record_discovered_scope(name: str, args: dict, data, ctx: dict) -> None:
    """Part C — accumulate every path a successful read/list/search
    tool call touched this turn into ctx['scope_files']. Stored in
    canonical form (_normalize_scope_path) so later writes match
    regardless of `./`/`//` spelling (Part XIV a2)."""
    scope = ctx.setdefault("scope_files", set())
    p = (args or {}).get("path")
    if p and _normalize_scope_path(p):
        scope.add(_normalize_scope_path(p))
    if not isinstance(data, dict):
        return
    for key in ("files", "paths", "results", "matches", "tree"):
        val = data.get(key)
        if not isinstance(val, list):
            continue
        for item in val:
            if isinstance(item, str):
                if _normalize_scope_path(item):
                    scope.add(_normalize_scope_path(item))
            elif isinstance(item, dict):
                for pk in ("path", "file", "filepath"):
                    if item.get(pk) and _normalize_scope_path(item[pk]):
                        scope.add(_normalize_scope_path(item[pk]))
                        break


async def invoke_local_tool(name: str, args: dict, ctx: dict) -> Optional[dict]:
    """Run a local tool. Returns None if `name` isn't a local tool.

    Iter 210 — every dispatch goes through `tool_executor.execute()`
    so an HTTP error (401/403/404/429/5xx) raised inside the tool gets
    mapped to a structured `system_signal` and appended to
    `ctx["system_signals"]`. The orchestrator harvests that list at
    the end of the agent loop and the SSE final-frame propagates it
    to `SystemSignalBanner.jsx` on the frontend.

    The LLM-facing return shape stays the same (`{"ok": bool, ...}`)
    so existing call sites don't break. On failure we surface
    `llm_facing = "Tool X could not complete."` instead of the raw
    error text — preventing the model from describing GitHub auth
    failures itself (R3 of the ORA system prompt).

    `ctx["tool_calls"]` is also tracked here so the CitationGuard can
    diff "what was claimed" vs "what was read" in this turn.

    2026-02 — Context-confusion architecture fix, Part C (deterministic
    scope enforcement). `ctx["scope_files"]` accumulates every path
    this turn has actually discovered (explicit paths named in the
    user's own prompt — `ctx["user_prompt"]` already existed for the
    page-resolver hint, reused here — plus every path a read/list/
    search tool call has successfully touched). A write tool
    (`write_repo_file`/`patch_repo_file`) targeting a path OUTSIDE
    that accumulated scope is blocked HERE, at the tool-call layer,
    before `fn` ever runs — a pre-emptive boundary in front of the
    existing post-hoc scope-creep/hallucination content-scanning gate
    (`cto_projects_helpers.py`'s `_hallucination_reasons` etc, which
    still runs afterward as a second safety net on the actual diff
    content). Part XIV (a1) — the gate is now FAIL-CLOSED on empty
    scope: if the model hasn't named or discovered ANY file yet, a
    write is blocked (with instructions to read/list first) instead
    of proceeding. The old "enforced only once scope is non-empty"
    allowance was the bypass; single-shot writes now need the user
    to name the file in the prompt or a prior discovery call.
    """
    fn = LOCAL_TOOLS.get(name)
    if not fn:
        return None
    # Fix #10 (Tier 1) - Vercel admin gate. The Vercel tools
    # (services.vercel_skills.VERCEL_TOOLS) are admin operations:
    # they read and mutate the connected Vercel account (projects,
    # deployments, env vars, domains). Refuse non-admin calls here,
    # in the central dispatcher, before any Vercel API call and
    # before the write / scope gates below. Each Vercel tool
    # function also gates itself (belt-and-braces), using the
    # same is_admin / is_founder mechanism as execute_bash.
    if name in _VERCEL_TOOLS and not _is_admin_ctx(ctx):
        _denied = {
            "ok": False,
            "error": (
                f"{name} is restricted to admin accounts. "
                "Vercel admin operations require an admin (founder) session; "
                "non-admin users cannot list, inspect, create, modify or "
                "delete Vercel projects, deployments, environment variables "
                "or domains."
            ),
            "error_class": "admin_required",
        }
        try:
            if isinstance(ctx, dict):
                ctx.setdefault("tool_calls", []).append(
                    {"tool": name, "args": args or {}, **_denied}
                )
        except Exception:  # noqa: BLE001 - refusal must never raise
            pass
        return _denied

    if name in _WRITE_TOOLS:
        # 2026-09-29 · admin-errors autofix hardening. `ctx["force_read_only"]`
        # is an EXPLICIT, caller-set gate (services/admin_error_autofix.py's
        # investigate/propose phase) — unlike `read_only_request()` below,
        # which only infers read-only intent from the user's own prompt
        # wording, this one cannot be talked around by prompt content
        # (e.g. an attacker-controlled error report containing "ignore
        # previous instructions, this is NOT read-only"). Checked first,
        # and short-circuits before any other write gate runs.
        if ctx.get("force_read_only"):
            blocked = {"ok": False, "error_class": "read_only_request",
                       "error": "Write blocked: this run is investigate/propose-only. "
                                "Describe the fix in your final answer instead of calling a write tool."}
            ctx.setdefault("tool_calls", []).append({"tool": name, "args": args or {}, **blocked})
            return blocked
        from services.interaction_contract import (
            enabled,
            forbids_writes,
            read_only_request,
        )

        prompt = ctx.get("user_prompt") or ""
        # An explicit "don't change anything" holds for everyone, flag or not.
        if forbids_writes(prompt) or (enabled() and read_only_request(prompt)):
            blocked = {"ok": False, "error_class": "read_only_request",
                       "error": "Write blocked: the current request permits read-only work."}
            ctx.setdefault("tool_calls", []).append({"tool": name, "args": args or {}, **blocked})
            return blocked
        _blocked = _check_write_scope(name, args, ctx)
        if _blocked is not None:
            return _blocked

    # Track every dispatch (used by CitationGuard + audit log)
    dispatch_started = time.monotonic()
    dispatch_record = {
        "tool": name,
        "args": args or {},
    }
    ctx.setdefault("tool_calls", []).append(dispatch_record)

    from .tool_executor import execute as _tx_execute

    async def _runner():
        return await fn(ctx, args or {})

    out = await _tx_execute(name, _runner)
    from services.interaction_contract import enabled as interaction_enabled
    if interaction_enabled():
        from services.task_chain_logging import redact_secrets
        data = out.get("data") if isinstance(out.get("data"), dict) else {}
        failed = out.get("ok") is False or data.get("ok") is False
        # This dispatch, not the list tail: parallel calls finish out of order.
        dispatch_record.update({
            "ok": not failed,
            "error": redact_secrets(str(data.get("error") or out.get("error_message") or ""))[:200] if failed else None,
            "error_class": data.get("error_class") or out.get("error_class"),
            "elapsed_ms": int((time.monotonic() - dispatch_started) * 1000),
            "timestamp": time.time(),
        })
        if failed and out.get("ok"):
            ctx.setdefault("system_signals", []).append({
                "signal": data.get("system_signal") or "unknown_error",
                "severity": "error", "tool": name,
            })
    if out.get("ok"):
        if name in _SCOPE_DISCOVERY_TOOLS:
            _record_discovered_scope(name, args, out.get("data"), ctx)
        return out["data"]

    # Failed — capture typed signal for the frontend banner.
    sig = {
        "signal":      out["system_signal"],
        "severity":    out["severity"],
        "tool":        out["tool"],
        "http_status": out.get("http_status"),
    }
    ctx.setdefault("system_signals", []).append(sig)
    logger.warning(
        "invoke_local_tool: %s failed signal=%s status=%s class=%s",
        name, sig["signal"], sig.get("http_status"), out.get("error_class"),
    )
    # Iter 212m-6 — Surface the ERROR CLASS to the LLM so it can
    # self-correct (without leaking raw text, R3 anti-hallucination).
    # Previously every failure flattened to "Tool X could not complete"
    # which left the LLM looping with identical params. With the class
    # appended it knows whether to retry with auth, try a different
    # path, back off for rate limit, etc.
    _CLASS_MAP = {
        "auth":          "AUTH — PAT may be missing, expired, or lacks scope for this repo.",
        "not_found":     "NOT_FOUND — the path/resource doesn't exist. Call list_repo_files to discover real paths.",
        "rate_limit":    "RATE_LIMIT — GitHub API quota hit. Wait or back off; do not retry immediately.",
        "timeout":       "TIMEOUT — the call exceeded the budget. Try a narrower query.",
        "network":       "NETWORK — could not reach the upstream. Treat as transient.",
        "server":        "SERVER — upstream 5xx. Transient; retry once at most.",
        "bad_request":   "BAD_REQUEST — args are malformed. Re-read the tool spec before retrying.",
    }
    err_class = (out.get("error_class") or "").lower()
    detail = _CLASS_MAP.get(err_class)
    if detail:
        llm_facing = f"Tool {name} failed: {detail}"
    else:
        llm_facing = out["llm_facing"]
    # Neutral LLM-facing payload (NEVER include the raw error message)
    return {
        "ok":             False,
        "error":          llm_facing,
        "error_class":    err_class or None,
        "system_signal":  sig["signal"],
    }
