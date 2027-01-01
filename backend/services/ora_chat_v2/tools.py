"""
services/ora_chat_v2/tools.py — Admin ORA Chat rebuild, P5.

The ONLY read-only tools exposed to the model (function calling).
They double as the READ risk-tier of the P4 action catalog — no
approval needed, they execute instantly. A model attempt to call
anything not in TOOL_SCHEMAS is rejected here and logged.

web_verify / web_inspect (2026-08-30) — the 2 web-inspect tools,
wrapping services.web_inspect (itself a thin wrapper over the
existing V1 verify engine, L17 reuse-first). Target: ANY external
http/https URL, no per-project lock. The SSRF/loopback/sandbox fence
in services.deploy_verify holds even for the admin's own request.

2026-11-29 · ORA Dot P0 GitHub wiring — 8 more read tools
(`github_*`), wrapping services.local_tools' repo tools via
invoke_local_tool. They act on the CONNECTED repo (project pinned
to the session, named in [SYSTEM STATE]), not the pod checkout —
the 4 Phase 3.3 tools above still read the live AUREM checkout.
Writes are NOT tools here: github_write_file / github_patch_file /
github_save_finding are catalog actions (catalog.py) behind the
approval card, and they commit via PR, never straight to a branch.

2026-02 · Phase 3.3 — read_source_file / find_source_files /
search_code_defs / get_repo_tree wire the EXISTING read-only
`services/ora_chat/codebase_index` module (already used by the
legacy /slash pipeline) into the actual v2 engine that /message runs
on. Before this, the v2 tool catalog had zero way to look at real
source — every code-related answer was a guess dressed up as
knowledge. `codebase_index` reads straight off `/app/backend` and
`/app/frontend/src` on disk (15-min in-memory TTL, force-refreshed on
every call here via `_ensure_fresh()` inside each helper) — there is
no separate snapshot/copy to fall out of sync; it always reflects
whatever is currently checked out in this pod.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from services.ora_chat import codebase_index as _codebase

logger = logging.getLogger(__name__)

_INVESTIGATION_DIR = "/app/memory"


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {"type": "function", "function": {
        "name": "get_funnel_stats",
        "description": "7-day signup funnel stage counts, stalls, hard-breaks.",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "default": 7}}}}},
    {"type": "function", "function": {
        "name": "get_alerts",
        "description": "Recent admin bell/notification events, counted by kind.",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "default": 7}}}}},
    {"type": "function", "function": {
        "name": "get_backlog",
        "description": "Parked + queued internal backlog items, with status.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "get_production_status",
        "description": "Current live build hash + health.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "read_investigation",
        "description": "Read a memory/investigation_*.md file by name.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "get_recent_loop_failures",
        "description": "True count + per-error-code breakdown of failed fix-loops in the window (newest 20 shown when truncated).",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "default": 7}}}}},
    {"type": "function", "function": {
        "name": "web_verify",
        "description": "Deterministic (zero-LLM) deploy-verify engine against ANY external http/https URL — version/TTFB/runtime/breakage/geometry checks + screenshots. Use for 'check if <url> deployed OK' / 'run deploy-verify on <url>' / 'is the pricing page good?'.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "web_inspect",
        "description": "Fetch a pruned snapshot of ANY external http/https URL and get a plain-English, ADVISORY-ONLY answer (via an LLM) to a specific question about it — e.g. 'why is this page showing X?', 'summarize this page', 'does this layout look broken?'. Never proposes fixes or takes actions.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}, "question": {"type": "string"}},
            "required": ["url", "question"]}}},
    {"type": "function", "function": {
        "name": "get_repo_tree",
        "description": "Top-level directory/file listing of the real AUREM repo (backend + frontend/src), grouped by folder. Filenames only, not content — use read_source_file to see what's actually inside one.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "find_source_files",
        "description": "Glob-search real repo-relative file paths, e.g. '*Drawer.jsx' or 'services/ora_chat/*.py'. Use this to locate a file before reading it.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"}}, "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "read_source_file",
        "description": "Read the ACTUAL current content of one real source file by its repo-relative path (e.g. 'backend/routers/ora_chat.py'). This is the only way to ground a claim about what code does or contains — never describe a file's contents without calling this first.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "search_code_defs",
        "description": "Find which real file(s) define a function/class name, e.g. 'run_turn' or 'PrivateRoute'.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}}, "required": ["name"]}}},
    # ORA Dot P0 GitHub wiring (2026-11-29) — the 8 connected-repo
    # reads. Unlike the 4 tools above (which read the live AUREM
    # checkout on this pod), these act on the CONNECTED repo named in
    # [SYSTEM STATE] (owner/repo@branch, from the project pinned to
    # this session). No project pinned → they refuse, never guess.
    # Descriptions say "connected repo" so the model never assumes
    # AUREM. Wraps services.local_tools via invoke_local_tool, so the
    # scope gate + auth handling are the fix pipeline's, not new code.
    {"type": "function", "function": {
        "name": "github_read_file",
        "description": "Read ONE file from the connected repo (see [SYSTEM STATE] for owner/repo@branch) by repo-relative path.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "lines": {"type": "array", "items": {"type": "integer"}}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "github_read_files",
        "description": "Read UP TO 6 files from the connected repo IN PARALLEL by repo-relative paths.",
        "parameters": {"type": "object", "properties": {
            "paths": {"type": "array", "items": {"type": "string"}},
            "lines": {"type": "array", "items": {"type": "integer"}}},
            "required": ["paths"]}}},
    {"type": "function", "function": {
        "name": "github_list_files",
        "description": "List files in the connected repo tree, optionally under a sub-directory and/or matching a glob pattern.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "pattern": {"type": "string"},
            "max": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "github_search",
        "description": "Search for a text/regex pattern across files in the connected repo.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"}, "path": {"type": "string"},
            "ext": {"type": "string"}, "max": {"type": "integer"}},
            "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "github_search_concept",
        "description": "Search the connected repo by CONCEPT or symbol (GitHub Code Search) — use first when looking for files about an idea like 'authentication' or 'rate limiting'.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}, "language": {"type": "string"},
            "max": {"type": "integer"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "github_repo_info",
        "description": "Connected project metadata: owner, repo, branch, tech stack, last task. Call first if unsure which project is connected.",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "github_commit_diff",
        "description": "Full diff for one commit in the connected repo — what files changed and how.",
        "parameters": {"type": "object", "properties": {
            "sha": {"type": "string"}}, "required": ["sha"]}}},
    {"type": "function", "function": {
        "name": "github_repo_structure",
        "description": "Cached function/class/route symbol map for the connected project (built by prior reads). Use after reading files to ask 'what functions exist in X'.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}}}}},
]

_KNOWN_TOOLS = {s["function"]["name"] for s in TOOL_SCHEMAS}

# Gap 2 (2026-12-31) — model-supplied args are checked against the tool's
# own schema and a bad call is REJECTED loudly, never trimmed to "what
# fits". `days` is left to the tools' own `_validated_days`, which already
# rejects loudly with its own `invalid_days` error.
_SCHEMA_BY_NAME = {s["function"]["name"]: s["function"].get("parameters") or {}
                   for s in TOOL_SCHEMAS}
_SELF_VALIDATED = {("get_alerts", "days"), ("get_funnel_stats", "days"),
                   ("get_recent_loop_failures", "days")}
_KEY_LOG_MAX = 64


def _safe_key(key) -> str:
    """Key names only ever appear in problems/logs: cap length and drop
    control characters so a hostile key cannot forge a log line."""
    return "".join(c if c.isprintable() else "?" for c in str(key))[:_KEY_LOG_MAX]


def _type_ok(value, spec: dict) -> bool:
    t = spec.get("type")
    if t == "string":
        return isinstance(value, str)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        if not isinstance(value, list):
            return False
        item = spec.get("items")
        return all(_type_ok(v, item) for v in value) if isinstance(item, dict) else True
    return True


def validate_tool_args(name: str, args) -> list[str]:
    """Return a sorted list of problems; an empty list means the call may
    run. Problems name argument KEYS only, never values."""
    schema = _SCHEMA_BY_NAME.get(name)
    if schema is None:
        return ["unknown_tool"]
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return ["args_not_object"]
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    problems: list[str] = []
    for key in args:
        if key not in props:
            problems.append(f"unknown_arg:{_safe_key(key)}")
    for key in required:
        val = args.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            problems.append(f"missing_required:{key}")
    for key, spec in props.items():
        if key not in args or (name, key) in _SELF_VALIDATED:
            continue
        val = args[key]
        if val is None:  # null on an optional arg == omitted
            continue
        if key in required and isinstance(val, str) and not val.strip():
            continue  # already reported as missing_required
        if not _type_ok(val, spec):
            problems.append(f"wrong_type:{key}")
    return sorted(problems)

# Part XIV (a1/a2/a3) — shared `days` validation. The three windowed
# tools used to do `int(days or 7)` with no type or bounds check:
# days=10**30 overflowed timedelta in get_alerts, silently widened
# get_recent_loop_failures to an all-time window (float path), and
# flowed unvalidated into compute_journey_watch_card (same timedelta
# overflow downstream); days=-5 queried the future (empty result),
# days=0 silently became 7 while the return echoed 0, days="abc"
# raised ValueError, and days=7.9 silently truncated to 7. Reject
# instead of clamping: a silently narrowed window would lie to the
# model just as badly as a widened one. Max 365 (a full year) is a
# plausible admin window; anything larger is a mistake, not a query.
_MAX_DAYS = 365


def _validated_days(days, default: int = 7) -> tuple:
    """Validate a `days` window arg. Returns (value, None) on success,
    or (None, error_dict) with {"error": "invalid_days", ...} — the
    caller returns the error dict as the tool result (never raises,
    so execute_tool surfaces it instead of an OverflowError)."""
    if days is None:
        return default, None
    if isinstance(days, bool):
        return None, {"error": "invalid_days",
                      "detail": "days must be an integer number of days, not a boolean"}
    if isinstance(days, float):
        if not days.is_integer():
            return None, {"error": "invalid_days",
                          "detail": f"days must be a whole number of days, got {days!r}"}
        days = int(days)
    elif isinstance(days, str):
        s = days.strip()
        if not s.lstrip("-").isdigit():
            return None, {"error": "invalid_days",
                          "detail": f"days must be an integer number of days, got {days!r}"}
        days = int(s)
    elif not isinstance(days, int):
        return None, {"error": "invalid_days",
                      "detail": f"days must be an integer number of days, got {type(days).__name__}"}
    if days < 1:
        return None, {"error": "invalid_days",
                      "detail": f"days must be >= 1, got {days}"}
    if days > _MAX_DAYS:
        return None, {"error": "invalid_days",
                      "detail": f"days must be <= {_MAX_DAYS}, got {days}"}
    return days, None


async def get_funnel_stats(db, days: int = 7) -> dict:
    days, err = _validated_days(days)
    if err is not None:
        return err
    from services.journey_watch import compute_journey_watch_card
    return await compute_journey_watch_card(db, period_days=days)


async def get_alerts(db, days: int = 7) -> dict:
    days, err = _validated_days(days)
    if err is not None:
        return err
    since = datetime.now(timezone.utc) - timedelta(days=days)
    by_kind: dict[str, int] = {}
    cur = db.health_notifications.find(
        {"created_at_dt": {"$gte": since}}, {"_id": 0, "category": 1, "name": 1})
    rows = 0
    async for row in cur:
        rows += 1
        k = row.get("category") or "other"
        by_kind[k] = by_kind.get(k, 0) + 1
    return {"days": days, "total": rows, "by_kind": by_kind}


async def get_backlog(db) -> dict:
    # Part XIV (c2) — the 30-item cap was silent. Report the true
    # total (count_documents) so the model knows items were cut.
    total = await db.ora_backlog_items.count_documents({})
    cur = db.ora_backlog_items.find(
        {}, {"_id": 0, "backlog_id": 1, "title": 1, "status": 1, "note": 1,
             "updated_at": 1},
    ).sort("updated_at", -1).limit(30)
    items = [row async for row in cur]
    return {"items": items, "total": total,
            "truncated": total > len(items)}


async def get_production_status(db) -> dict:
    from services.ora_chat_v2.state_block import _production_status
    return await _production_status(db)


_SAFE_NAME_RE = None


async def read_investigation(db, name: str) -> dict:
    import re
    global _SAFE_NAME_RE
    if _SAFE_NAME_RE is None:
        _SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\.]+$")
    name = (name or "").strip()
    if not name.startswith("investigation_") or not name.endswith(".md") \
            or not _SAFE_NAME_RE.match(name) or "/" in name or ".." in name:
        return {"error": "invalid_name", "detail": "must be memory/investigation_*.md"}
    path = os.path.join(_INVESTIGATION_DIR, name)
    real = os.path.realpath(path)
    # Part XIV (b1) — trailing separator: without it, a sibling dir
    # such as /app/memory2/... satisfies the prefix check. The name
    # allowlist above currently blocks every escape input, so this is
    # defence-in-depth — one future refactor of the name rules must
    # not silently re-open the traversal.
    if not real.startswith(os.path.realpath(_INVESTIGATION_DIR) + os.sep):
        return {"error": "invalid_name"}
    if not os.path.isfile(real):
        return {"error": "not_found", "name": name}
    # Part XIV (b2) — the old f.read(20000) silently dropped the tail
    # with no signal. Read the first 20,000 chars, then count (not
    # store) the rest so total_chars is exact without holding a huge
    # file in memory, and flag the cut.
    with open(real, "r", encoding="utf-8", errors="replace") as f:
        content = f.read(20000)
        total_chars = len(content)
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            total_chars += len(chunk)
    truncated = total_chars > len(content)
    return {"name": name, "content": content,
            "truncated": truncated, "total_chars": total_chars}


async def get_recent_loop_failures(db, days: int = 7) -> dict:
    days, err = _validated_days(days)
    if err is not None:
        return err
    since = time.time() - days * 86400
    flt = {"state": "failed", "updated_at": {"$gte": since}}
    # Part XIV (c3) — `count` used to be len(rows): the capped count
    # presented as the window total. Report the TRUE window total via
    # count_documents; the 20-row cap still bounds the payload.
    total = await db.loop_sessions.count_documents(flt)
    cur = db.loop_sessions.find(
        flt,
        {"_id": 0, "error_code": 1, "updated_at": 1, "loop_id": 1},
    ).sort("updated_at", -1).limit(20)
    rows = [r async for r in cur]
    # Part XIV (a4) — the old return read only rows[0]'s error_code,
    # so a model asking "what kinds of failures are happening?" got
    # one class and no hint others existed. Count every code in the
    # shown rows. When truncated, by_error_code covers only the newest
    # 20 (flagged by by_error_code_truncated) — the true total is in
    # `count`/`total`.
    by_error_code: dict[str, int] = {}
    for r in rows:
        code = r.get("error_code") or "unknown"
        by_error_code[code] = by_error_code.get(code, 0) + 1
    truncated = total > len(rows)
    return {"days": days, "count": total, "total": total,
            "shown": len(rows), "truncated": truncated,
            "by_error_code": by_error_code,
            "by_error_code_truncated": truncated,
            "last_error_class": rows[0].get("error_code") if rows else None}


async def web_verify(db, url: str, user_id: str = "") -> dict:
    from services.web_inspect import run_web_verify
    return await run_web_verify(url, db=db, user_id=user_id)


async def web_inspect(db, url: str, question: str, user_id: str = "") -> dict:
    from services.web_inspect import run_web_inspect
    return await run_web_inspect(url, question, db=db, user_id=user_id)


async def get_repo_tree(db) -> dict:
    return {"tree": await _codebase.compact_tree(max_files=150)}


async def find_source_files(db, pattern: str) -> dict:
    # Part XIV (c5) — find_files used to silently slice at 25.
    # Forward the total/truncated flags so the model knows matches
    # were cut instead of assuming the list is complete.
    return {"pattern": pattern,
            **await _codebase.find_files(pattern, limit=25,
                                         include_total=True)}


async def read_source_file(db, path: str) -> dict:
    return await _codebase.read_file(path, max_lines=200)


async def search_code_defs(db, name: str) -> dict:
    # Part XIV (c7) — search_defs used to silently slice at 15.
    return {"name": name,
            **await _codebase.search_defs(name, limit=15,
                                          include_total=True)}


# ── ORA Dot P0 GitHub wiring (2026-11-29) ──────────────────────────
# Thin wrappers over services.local_tools' repo tools, reached only
# through invoke_local_tool so the fix pipeline's scope gate, auth
# mapping and write-guard all apply unchanged. The per-turn ctx
# (bin_ctx + user_id + fresh scope_files) arrives from the engine
# via execute_tool's local_ctx kwarg — never from model output.
async def _call_local_tool(name: str, args: dict, ctx: dict) -> dict | None:
    """Lazy import boundary — local_tools pulls in the whole
    fix-pipeline import chain; tools.py stays light at import time.
    Tests patch this name (tools._call_local_tool) instead of
    importing local_tools."""
    from services.local_tools import invoke_local_tool
    return await invoke_local_tool(name, args, ctx)


async def _github_invoke(local_ctx, local_name: str, args: dict) -> dict:
    """Route one github_* read through invoke_local_tool. No ctx →
    the same clean 'no project selected' refusal local_tools uses;
    invoke_local_tool is never called, so no other project's token
    is touched and nothing is guessed."""
    if not local_ctx or not local_ctx.get("bin_ctx"):
        from services.local_tools import _NO_BIN_CTX_ERROR
        return dict(_NO_BIN_CTX_ERROR)
    res = await _call_local_tool(local_name, args, local_ctx)
    if res is None:
        return {"ok": False, "error": "tool_unavailable",
                "detail": local_name}
    return res


async def github_read_file(db, path=None, lines=None, local_ctx=None) -> dict:
    args = {"path": path}
    if lines is not None:
        args["lines"] = lines
    return await _github_invoke(local_ctx, "read_repo_file", args)


async def github_read_files(db, paths=None, lines=None, local_ctx=None) -> dict:
    args = {"paths": paths}
    if lines is not None:
        args["lines"] = lines
    return await _github_invoke(local_ctx, "read_repo_files", args)


async def github_list_files(db, path=None, pattern=None, max=None, local_ctx=None) -> dict:
    args = {}
    if path is not None:
        args["path"] = path
    if pattern is not None:
        args["pattern"] = pattern
    if max is not None:
        args["max"] = max
    return await _github_invoke(local_ctx, "list_repo_files", args)


async def github_search(db, pattern=None, path=None, ext=None, max=None, local_ctx=None) -> dict:
    args = {"pattern": pattern}
    if path is not None:
        args["path"] = path
    if ext is not None:
        args["ext"] = ext
    if max is not None:
        args["max"] = max
    return await _github_invoke(local_ctx, "search_repo", args)


async def github_search_concept(db, query=None, language=None, max=None, local_ctx=None) -> dict:
    args = {"query": query}
    if language is not None:
        args["language"] = language
    if max is not None:
        args["max"] = max
    return await _github_invoke(local_ctx, "semantic_search_repo", args)


async def github_repo_info(db, local_ctx=None) -> dict:
    return await _github_invoke(local_ctx, "get_repo_info", {})


async def github_commit_diff(db, sha=None, local_ctx=None) -> dict:
    return await _github_invoke(local_ctx, "get_commit_diff", {"sha": sha})


async def github_repo_structure(db, path=None, local_ctx=None) -> dict:
    args = {}
    if path is not None:
        args["path"] = path
    return await _github_invoke(local_ctx, "get_repo_structure", args)


_DISPATCH: dict[str, Any] = {
    "get_funnel_stats": get_funnel_stats,
    "get_alerts": get_alerts,
    "get_backlog": get_backlog,
    "get_production_status": get_production_status,
    "read_investigation": read_investigation,
    "get_recent_loop_failures": get_recent_loop_failures,
    "web_verify": web_verify,
    "web_inspect": web_inspect,
    "get_repo_tree": get_repo_tree,
    "find_source_files": find_source_files,
    "read_source_file": read_source_file,
    "search_code_defs": search_code_defs,
    "github_read_file": github_read_file,
    "github_read_files": github_read_files,
    "github_list_files": github_list_files,
    "github_search": github_search,
    "github_search_concept": github_search_concept,
    "github_repo_info": github_repo_info,
    "github_commit_diff": github_commit_diff,
    "github_repo_structure": github_repo_structure,
}
_USER_ID_TOOLS = {"web_verify", "web_inspect"}


async def execute_tool(db, name: str, args: dict, *, user_id: str = "",
                       local_ctx=None) -> dict:
    """Dispatch a model tool-call. Anything not in TOOL_SCHEMAS is
    rejected + logged — the model cannot call an undefined tool.

    `local_ctx` is the turn's repo scope (bin_ctx + fresh
    scope_files), threaded in by the engine. Only the github_* reads
    receive it; the 12 existing tools ignore it. The kwargs
    allowlist below is the ONLY path model args take. Args are first
    checked against the tool's schema by `validate_tool_args`: an
    unknown, missing or wrong-typed arg rejects the whole call loudly
    (`invalid_tool_args`) instead of being dropped, so every new tool
    arg must be in its schema AND listed below."""
    if name not in _KNOWN_TOOLS:
        logger.warning("ora_chat_v2: rejected undefined tool call: %s", name)
        return {"error": "undefined_tool", "name": name}
    problems = validate_tool_args(name, args)
    if problems:
        logger.warning(
            "ora_chat_v2: invalid_tool_args tool=%s problems=%s "
            "(tool not run; values never logged)", name, problems[:20])
        return {"error": "invalid_tool_args", "tool": name,
                "problems": problems,
                "detail": (f"Tool '{name}' was not run: "
                           f"{'; '.join(problems[:10])}. Fix the arguments "
                           "and call it again.")}
    fn = _DISPATCH[name]
    try:
        kwargs = {k: v for k, v in (args or {}).items()
                  if k in ("days", "name", "url", "question", "pattern", "path",
                           "paths", "lines", "old_value", "new_value",
                           "content", "commit_message", "query", "language",
                           "max", "ext", "sha", "title", "severity", "file",
                           "line", "description", "fix_hint")}
        if name in _USER_ID_TOOLS:
            kwargs["user_id"] = user_id
        if name.startswith("github_"):
            kwargs["local_ctx"] = local_ctx
        return await fn(db, **kwargs)
    except Exception as e:  # noqa: BLE001
        logger.warning("ora_chat_v2 tool %s failed: %r", name, e)
        return {"error": type(e).__name__, "detail": str(e)[:200]}
