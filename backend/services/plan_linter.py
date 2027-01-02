"""Plan linter (2027-01-01): a plan is checked by code, not only by prompt.

Pure module: no DB, no LLM, no I/O. Cheap (microseconds), so it can run on
every plan. `loop_engine_plan._generate_plan` calls it after the plan parses
and the acceptance criteria validate; in `enforce` mode a failure triggers
the existing repair retry with the exact error text.

Rules
  errors   (plan rejected in enforce mode)
    * unsafe path: not a string, empty, NUL byte, absolute (`/x`, `C:\\x`,
      `\\\\srv`), home (`~`), or any `..` segment
    * path not in repo: its directory does not exist in the repo map
      (a NEW file inside an existing directory is allowed, with a warning)
    * too many files (PLAN_LINT_MAX_FILES, default 25)
  warnings (recorded, never reject)
    * duplicate path, new file, file not mentioned in any bullet

Limits: the repo-map existence check only catches invented directories and
moved files, not a typo in the last filename of a directory that exists.
With no repo map the existence check is skipped; safety rules still apply.
Flag PLAN_LINT = off (default) | warn | enforce.
"""
from __future__ import annotations

import os
import re
from typing import Any

DEFAULT_MAX_FILES = 25
_MAX_ERRORS = 50
_WIN_ABS = re.compile(r"^[A-Za-z]:")


def mode() -> str:
    v = os.environ.get("PLAN_LINT", "").strip().lower()
    return v if v in ("warn", "enforce") else "off"


def _max_files() -> int:
    try:
        n = int(os.environ.get("PLAN_LINT_MAX_FILES", ""))
        return n if n > 0 else DEFAULT_MAX_FILES
    except ValueError:
        return DEFAULT_MAX_FILES


def _show(p: Any) -> str:
    return repr(p)[:120]


def _unsafe(p: Any) -> str | None:
    if not isinstance(p, str):
        return f"unsafe path (not a string): {_show(p)}"
    s = p.strip()
    if not s:
        return "unsafe path (empty)"
    if "\x00" in s:
        return f"unsafe path (NUL byte): {_show(s)}"
    if s.startswith(("/", "\\", "~")) or _WIN_ABS.match(s):
        return f"unsafe path (absolute or home): {_show(s)}"
    if ".." in s.replace("\\", "/").split("/"):
        return f"unsafe path (parent traversal): {_show(s)}"
    return None


def normalize(p: str) -> str:
    s = p.strip().replace("\\", "/")
    s = re.sub(r"/{2,}", "/", s)
    while s.startswith("./"):
        s = s[2:]
    return s.rstrip("/")


def _dirs_of(paths: set[str]) -> set[str]:
    out: set[str] = set()
    for p in paths:
        parts = p.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            out.add("/".join(parts[:i]))
    return out


def _plan_lists(plan: Any) -> tuple[list, str]:
    files = plan.get("files_to_change") if isinstance(plan, dict) else None
    bullets = plan.get("bullets") if isinstance(plan, dict) else None
    text = " ".join(str(b) for b in bullets).lower() \
        if isinstance(bullets, list) else ""
    return (files if isinstance(files, list) else []), text


def _check_known(p: str, known: set[str], known_dirs: set[str]) -> tuple[str | None, str | None]:
    """(error, warning) for a safe, normalized path against the repo map."""
    if not known or p in known:
        return None, None
    parent = p.rsplit("/", 1)[0] if "/" in p else ""
    if parent and parent not in known_dirs:
        return f"path not in repo (directory does not exist): {_show(p)}", None
    return None, f"new file: {_show(p)}"


def _check_bullets(p: str, bullet_text: str) -> str | None:
    base = p.rsplit("/", 1)[-1].lower()
    if bullet_text and base not in bullet_text and p.lower() not in bullet_text:
        return f"file not mentioned in any bullet: {_show(p)}"
    return None


def _lint_one(raw: Any, seen: set[str], known: set[str], known_dirs: set[str],
              bullet_text: str) -> tuple[list[str], list[str]]:
    bad = _unsafe(raw)
    if bad:
        return [bad], []
    p = normalize(raw)
    if p in seen:
        return [], [f"duplicate path: {_show(p)}"]
    seen.add(p)
    err, warn = _check_known(p, known, known_dirs)
    orphan = _check_bullets(p, bullet_text)
    return ([err] if err else []), [w for w in (warn, orphan) if w]


def lint_plan(plan: Any, known_paths: Any | None = None,
              max_files: int | None = None) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    files, bullet_text = _plan_lists(plan)
    limit = max_files if max_files else _max_files()
    if len(files) > limit:
        errors.append(f"too many files: {len(files)} > {limit}; split the task")
    known = {normalize(p) for p in (known_paths or []) if isinstance(p, str)}
    known_dirs = _dirs_of(known)
    seen: set[str] = set()
    for raw in files[:500]:
        e, w = _lint_one(raw, seen, known, known_dirs, bullet_text)
        errors += e
        warnings += w
    errors = [e[:300] for e in errors[:_MAX_ERRORS]]
    warnings = [w[:300] for w in warnings[:_MAX_ERRORS]]
    return {"ok": not errors, "errors": errors, "warnings": warnings}
