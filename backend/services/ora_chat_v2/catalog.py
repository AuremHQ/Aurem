"""
services/ora_chat_v2/catalog.py — Admin ORA Chat rebuild, P4.

The model never invents actions — it may only CHOOSE from this
catalog (data), and the backend executes deterministic code, never
model-generated code. Risk tiers: READ (P5 tools, no approval),
REVERSIBLE (one-click approval, ON by default), SENSITIVE (before/
after diff + explicit approval, OFF by default via ORA_CHAT_SENSITIVE).
DESTRUCTIVE is intentionally not defined anywhere in this file.

R1 (2026-11-26) — Ora executes tasks: the catalog now also covers
task execution the backend can already do deterministically — backlog
edits, an email to the admin, house-rules management. Every new
action reuses an existing backend function; nothing here writes repo
files, deploys, deletes, or talks to GitHub — those need a separate
product + security decision (see FIX-REPORT "needs Teji's call").

P0 GitHub wiring (2026-11-29) — that decision is now made (Teji):
ORA Dot may write to the CONNECTED repo (any founder project pinned
to the session) via github_write_file / github_patch_file, but ONLY
behind the approval card + the `sensitive` tier, and ONLY as a PR —
the helper commits onto a fresh `ora-dot/*` branch and opens a pull
request, never straight to the base branch. github_save_finding
writes only to the Mongo findings backlog, never to git.
"""
from __future__ import annotations

import logging
import os
import time

logger = logging.getLogger(__name__)

# env-whitelisted keys only — never arbitrary env editing (P4 rule).
_SLO_ENV_KEYS = {
    "connect_repo_click", "auth_started", "app_granted",
    "chat_opened", "verified", "graph_built",
}
SET_ENV_WHITELIST = {f"FUNNEL_SLO_{k.upper()}_MIN" for k in _SLO_ENV_KEYS} | {
    "ORA_CHAT_ACTIONS", "ORA_CHAT_SENSITIVE", "ORA_CHAT_RATE_LIMIT_PER_HOUR",
    "ORA_CHAT_DAILY_TOKEN_CAP",
}
TOGGLE_FLAG_WHITELIST = {"explain_plain_english_v1"}

ACTION_CATALOG = {
    "trigger_digest": {
        "name": "Send a digest email now",
        "risk": "reversible",
        "description": "Send the leak or funnel digest email to the admin now, instead of waiting for its daily schedule.",
        "params_schema": {"kind": {"type": "string", "enum": ["leak", "funnel"]},
                           "to": {"type": "string"}},
        "enabled_by_default": True,
        "idempotency_seconds": 3600,
    },
    "unpark_backlog_item": {
        "name": "Unpark a backlog item",
        "risk": "reversible",
        "description": "Move a parked backlog item back to queued.",
        "params_schema": {"id": {"type": "string"}},
        "enabled_by_default": True,
        "idempotency_seconds": 0,
    },
    "park_backlog_item": {
        "name": "Park a backlog item",
        "risk": "reversible",
        "description": "Mark a backlog item as parked, with a reason note.",
        "params_schema": {"id": {"type": "string"}, "note": {"type": "string"}},
        "enabled_by_default": True,
        "idempotency_seconds": 0,
    },
    "create_backlog_item": {
        "name": "Create a backlog item",
        "risk": "reversible",
        "description": "Add a new item to the internal backlog.",
        "params_schema": {"title": {"type": "string"}, "note": {"type": "string"}},
        "enabled_by_default": True,
        "idempotency_seconds": 0,
    },
    "set_funnel_slo": {
        "name": "Change a funnel stage's stall SLO",
        "risk": "sensitive",
        "description": "Change how many minutes a signup can sit in a funnel stage before Journey Watch flags it as stalled.",
        "params_schema": {"stage": {"type": "string"}, "minutes": {"type": "integer"}},
        "enabled_by_default": False,
        "idempotency_seconds": 0,
    },
    "set_env": {
        "name": "Change a whitelisted config value",
        "risk": "sensitive",
        "description": "Change one of a small whitelist of safe config values (SLO minutes, ORA_CHAT_* caps).",
        "params_schema": {"key": {"type": "string"}, "value": {"type": "string"}},
        "enabled_by_default": False,
        "idempotency_seconds": 0,
    },
    "toggle_flag": {
        "name": "Toggle a feature flag",
        "risk": "sensitive",
        "description": "Turn a whitelisted feature flag on or off.",
        "params_schema": {"flag_name": {"type": "string"}, "value": {"type": "boolean"}},
        "enabled_by_default": False,
        "idempotency_seconds": 0,
    },
    # R1 — task execution (2026-11-26). Each reuses an existing
    # deterministic backend function; the model supplies only the
    # params, never the code path or the recipient.
    "update_backlog_item": {
        "name": "Edit a backlog item",
        "risk": "reversible",
        "description": "Edit the title and/or note of an existing backlog item (fix a typo, clarify the task). Give at least one of title/note.",
        "params_schema": {"id": {"type": "string"}, "title": {"type": "string"}, "note": {"type": "string"}},
        "enabled_by_default": True,
        "idempotency_seconds": 0,
    },
    "email_admin": {
        "name": "Email the admin",
        "risk": "reversible",
        "description": "Send an email to the founder/admin (ADMIN_EMAIL only — the recipient is never a model parameter) with the given subject and body, via the same Resend path as the digests.",
        "params_schema": {"subject": {"type": "string"}, "body": {"type": "string"}},
        "enabled_by_default": True,
        "idempotency_seconds": 0,
    },
    "update_house_rules": {
        "name": "Update Ora's house rules",
        "risk": "sensitive",
        "description": "Replace Ora's own house rules with the given text (max 4000 chars). Versioned — the previous version stays in history and can be restored.",
        "params_schema": {"rules_text": {"type": "string"}},
        "enabled_by_default": False,
        "idempotency_seconds": 0,
    },
    "restore_house_rules": {
        "name": "Restore an earlier house-rules version",
        "risk": "sensitive",
        "description": "Restore a previous house-rules version by number. The restore itself is saved as a new version, so history is never destroyed.",
        "params_schema": {"version": {"type": "integer"}},
        "enabled_by_default": False,
        "idempotency_seconds": 0,
    },
    # ORA Dot P0 GitHub wiring (2026-11-29) — writes to the CONNECTED
    # repo (project pinned to the session, never a repo from model
    # params). The model proposes; the founder approves on the card;
    # the helper re-resolves the repo from the stored proposal,
    # re-reads the path to re-seed write scope, commits onto a fresh
    # ora-dot/* branch, and opens a PR. Never a direct-to-branch
    # commit. save_finding writes only to the Mongo findings backlog.
    "github_write_file": {
        "name": "Commit a file to the connected repo (via PR)",
        "risk": "sensitive",
        "description": "Commit <path> with the given full content to the connected repo: creates a new branch, commits there, and opens a pull request against the base branch. Use for a genuine full-file rewrite or a brand-new file; for a targeted edit use github_patch_file.",
        "params_schema": {"path": {"type": "string"}, "content": {"type": "string"}, "commit_message": {"type": "string"}},
        "enabled_by_default": False,
        "idempotency_seconds": 0,
    },
    "github_patch_file": {
        "name": "Patch a file in the connected repo (via PR)",
        "risk": "sensitive",
        "description": "Replace one exact <old_value> with <new_value> in <path> in the connected repo: creates a new branch, commits there, and opens a pull request against the base branch. old_value must match exactly once in the current file.",
        "params_schema": {"path": {"type": "string"}, "old_value": {"type": "string"}, "new_value": {"type": "string"}, "commit_message": {"type": "string"}},
        "enabled_by_default": False,
        "idempotency_seconds": 0,
    },
    "github_save_finding": {
        "name": "Save a finding to the connected project's backlog",
        "risk": "reversible",
        "description": "Persist one security/bug/quality finding (title + severity) into the connected project's findings backlog so it is tracked instead of disappearing when the chat scrolls. Writes to the database only, never to git.",
        "params_schema": {"title": {"type": "string"}, "severity": {"type": "string"}, "file": {"type": "string"}, "line": {"type": "integer"}, "description": {"type": "string"}, "fix_hint": {"type": "string"}},
        "enabled_by_default": True,
        "idempotency_seconds": 0,
    },
}


def catalog_prompt_block() -> str:
    """Rendered for the model's [ACTION CATALOG] context — includes
    SENSITIVE entries even when disabled, so the model can explain
    why it can't run one rather than pretending it doesn't exist."""
    sensitive_on = os.getenv("ORA_CHAT_SENSITIVE", "off").strip().lower() == "on"
    lines = ["[ACTION CATALOG — choose from this list only, propose at most 1 per turn]"]
    for action_id, spec in ACTION_CATALOG.items():
        disabled_note = ""
        if spec["risk"] == "sensitive" and not sensitive_on:
            disabled_note = " (currently DISABLED by the founder's env setting)"
        lines.append(f"- {action_id} [{spec['risk']}]{disabled_note}: {spec['description']}")
    lines.append("[/ACTION CATALOG]")
    return "\n".join(lines)


async def _check_idempotency(db, action_id: str, params: dict, window_s: int) -> bool:
    """True if this exact (action_id, params) already executed within
    the window — refused with a plain reason, not a silent retry."""
    if window_s <= 0:
        return False
    since = time.time() - window_s
    kind = (params or {}).get("kind")
    query = {"action_id": action_id, "event_type": "executed",
              "ts": {"$gte": since}}
    if kind:
        query["params.kind"] = kind
    row = await db.ora_chat_actions.find_one(query)
    return row is not None


async def execute_action(db, action_id: str, params: dict,
                       admin_id: str | None = None,
                       project_id: str | None = None,
                       proposal_id: str | None = None) -> dict:
    """Deterministic backend execution — never model-generated code.
    Returns {"ok": bool, "result"/"error": ...}.

    `admin_id` is the approving founder (threaded through by the
    approve endpoint, which already verified the proposal belongs to
    them). Only the house-rules actions need it — they write per-admin
    rows — and they fail closed ("admin_required") without it, so old
    callers that pass no admin_id keep working for the other actions.

    `project_id` / `proposal_id` are the ORA Dot P0 GitHub wiring
    (2026-11-29): the github_* helpers re-resolve the repo from the
    STORED proposal's project — never from model params — and the
    proposal_id names the PR branch. Old callers that pass neither
    keep working for the non-GitHub actions.
    """
    spec = ACTION_CATALOG.get(action_id)
    if spec is None:
        return {"ok": False, "error": "undefined_action"}

    if spec["risk"] == "sensitive" and \
            os.getenv("ORA_CHAT_SENSITIVE", "off").strip().lower() != "on":
        return {"ok": False, "error": "sensitive_actions_disabled",
                "detail": "ORA_CHAT_SENSITIVE is off — no execution, no env change."}

    if await _check_idempotency(db, action_id, params, spec["idempotency_seconds"]):
        return {"ok": False, "error": "idempotency_window_active",
                "detail": f"Already ran within the last {spec['idempotency_seconds']}s."}

    try:
        if action_id == "trigger_digest":
            return await _trigger_digest(db, params)
        if action_id == "unpark_backlog_item":
            return await _set_backlog_status(db, params["id"], "queued", None)
        if action_id == "park_backlog_item":
            return await _set_backlog_status(db, params["id"], "parked", params.get("note"))
        if action_id == "create_backlog_item":
            return await _create_backlog_item(db, params["title"], params.get("note"))
        if action_id == "set_funnel_slo":
            return await _set_funnel_slo(db, params["stage"], int(params["minutes"]))
        if action_id == "set_env":
            return await _set_env(params["key"], params["value"])
        if action_id == "toggle_flag":
            return await _toggle_flag(db, params["flag_name"], bool(params["value"]))
        if action_id == "update_backlog_item":
            return await _update_backlog_item(db, params)
        if action_id == "email_admin":
            return await _email_admin(params)
        if action_id == "update_house_rules":
            return await _update_house_rules(params, admin_id)
        if action_id == "restore_house_rules":
            return await _restore_house_rules(params, admin_id)
        if action_id == "github_write_file":
            return await _github_write_file(db, params, admin_id,
                                            project_id, proposal_id)
        if action_id == "github_patch_file":
            return await _github_patch_file(db, params, admin_id,
                                            project_id, proposal_id)
        if action_id == "github_save_finding":
            return await _github_save_finding(db, params, admin_id,
                                              project_id, proposal_id)
    except KeyError as e:
        return {"ok": False, "error": "missing_param", "detail": str(e)}
    except Exception as e:  # noqa: BLE001
        logger.warning("ora_chat_v2 execute_action(%s) failed: %r", action_id, e)
        return {"ok": False, "error": type(e).__name__, "detail": str(e)[:200]}
    return {"ok": False, "error": "unhandled_action"}


async def _trigger_digest(db, params: dict) -> dict:
    kind = params.get("kind")
    # Reuses the EXACT existing scheduler+Resend path (R15-style cost/infra
    # discipline) — these are the same internal functions the daily/weekly
    # cron already calls; both always send to ADMIN_EMAIL (no new
    # recipient-override system per "no new infra").
    if kind == "leak":
        from services.daily_digest import _run_once
        await _run_once()
    elif kind == "funnel":
        from services.journey_watch import _run_digest_once
        await _run_digest_once(db)
    else:
        return {"ok": False, "error": "invalid_kind"}
    return {"ok": True, "result": {"kind": kind, "sent_to": os.environ.get("ADMIN_EMAIL", "")}}


async def _set_backlog_status(db, backlog_id: str, status: str, note) -> dict:
    before = await db.ora_backlog_items.find_one({"backlog_id": backlog_id}, {"_id": 0})
    if before is None:
        return {"ok": False, "error": "not_found"}
    update = {"status": status, "updated_at": time.time()}
    if note is not None:
        update["note"] = note
    await db.ora_backlog_items.update_one({"backlog_id": backlog_id}, {"$set": update})
    return {"ok": True, "result": {"before": before, "after": {**before, **update}}}


async def _create_backlog_item(db, title: str, note) -> dict:
    import uuid
    backlog_id = uuid.uuid4().hex[:10]
    doc = {"backlog_id": backlog_id, "title": title, "note": note or "",
           "status": "queued", "created_at": time.time(), "updated_at": time.time()}
    await db.ora_backlog_items.insert_one(dict(doc))
    return {"ok": True, "result": doc}


async def _set_funnel_slo(db, stage: str, minutes: int) -> dict:
    if stage not in _SLO_ENV_KEYS:
        return {"ok": False, "error": "unknown_stage"}
    key = f"FUNNEL_SLO_{stage.upper()}_MIN"
    before = os.environ.get(key)
    os.environ[key] = str(minutes)
    await db.ora_chat_config.update_one(
        {"key": key}, {"$set": {"key": key, "value": str(minutes),
                                  "updated_at": time.time()}}, upsert=True)
    return {"ok": True, "result": {"key": key, "before": before, "after": str(minutes)}}


async def _set_env(key: str, value: str) -> dict:
    if key not in SET_ENV_WHITELIST:
        return {"ok": False, "error": "key_not_whitelisted"}
    before = os.environ.get(key)
    os.environ[key] = str(value)
    return {"ok": True, "result": {"key": key, "before": before, "after": str(value)}}


async def _toggle_flag(db, flag_name: str, value: bool) -> dict:
    if flag_name not in TOGGLE_FLAG_WHITELIST:
        return {"ok": False, "error": "flag_not_whitelisted"}
    before_doc = await db.feature_flags.find_one({"flag": flag_name}, {"_id": 0})
    before = (before_doc or {}).get("enabled")
    await db.feature_flags.update_one(
        {"flag": flag_name}, {"$set": {"enabled": value}}, upsert=True)
    from services.feature_flags import invalidate_cache
    invalidate_cache()
    return {"ok": True, "result": {"flag": flag_name, "before": before, "after": value}}


# ── R1 executors (2026-11-26) ─────────────────────────────────────
async def _update_backlog_item(db, params: dict) -> dict:
    """Edit the title and/or note of an existing backlog item. Same
    before/after shape as _set_backlog_status, so the approval card
    shows exactly what changed."""
    backlog_id = str(params.get("id") or "").strip()
    title = str(params.get("title") or "").strip() or None
    note = str(params.get("note") or "").strip() or None
    if not backlog_id:
        return {"ok": False, "error": "missing_param", "detail": "id"}
    if title is None and note is None:
        return {"ok": False, "error": "missing_param",
                "detail": "give at least one of title/note"}
    before = await db.ora_backlog_items.find_one(
        {"backlog_id": backlog_id}, {"_id": 0})
    if before is None:
        return {"ok": False, "error": "not_found"}
    update = {"updated_at": time.time()}
    if title is not None:
        update["title"] = title
    if note is not None:
        update["note"] = note
    await db.ora_backlog_items.update_one(
        {"backlog_id": backlog_id}, {"$set": update})
    return {"ok": True, "result": {"before": before, "after": {**before, **update}}}


async def _email_admin(params: dict) -> dict:
    """Send one email to the founder — and ONLY to the founder. The
    recipient is ADMIN_EMAIL from the server env, never a model
    parameter (there is no recipient field in the params_schema at
    all, so the model cannot redirect it). Reuses the digest's
    _send_via_resend so there is no second mail path. Returns ok
    False — never a fake "sent" — when the key is missing or the
    send fails; the Resend key is known 401 in prod until rotated.
    """
    subject = str(params.get("subject") or "").strip()
    body = str(params.get("body") or "").strip()
    if not subject or not body:
        return {"ok": False, "error": "missing_param",
                "detail": "subject and body are both required"}
    admin_email = os.environ.get("ADMIN_EMAIL", "").strip()
    if not admin_email:
        return {"ok": False, "error": "admin_email_not_configured"}
    from services.daily_digest import _send_via_resend
    sent = await _send_via_resend(admin_email, subject, body)
    if not sent:
        return {"ok": False, "error": "email_not_sent",
                "detail": "Resend send failed (check RESEND_API_KEY)"}
    return {"ok": True, "result": {"sent_to": admin_email, "subject": subject}}


def _require_house_rules_admin(admin_id):
    """House-rules rows are per-admin. No admin, no write — the
    approve endpoint always supplies the id it already verified."""
    if not admin_id:
        return {"ok": False, "error": "admin_required",
                "detail": "house-rules actions need the approving admin id"}
    return None


async def _update_house_rules(params: dict, admin_id) -> dict:
    """Replace Ora's own house rules. SENSITIVE by design: this
    rewrites the instructions Ora itself runs on, so it stays behind
    the ORA_CHAT_SENSITIVE flag + the approval card (which shows the
    exact text). The write itself is versioned — history + restore
    already exist in house_rules.py."""
    err = _require_house_rules_admin(admin_id)
    if err:
        return err
    text = str(params.get("rules_text") or "").strip()
    if not text:
        return {"ok": False, "error": "missing_param", "detail": "rules_text"}
    from services.ora_chat import house_rules
    try:
        out = await house_rules.update(admin_id, text)
    except ValueError as e:
        return {"ok": False, "error": "invalid_rules", "detail": str(e)[:200]}
    return {"ok": True, "result": {"version": out["rules"]["version"],
                                    "soft_warning": out.get("soft_warning")}}


async def _restore_house_rules(params: dict, admin_id) -> dict:
    """Restore a previous house-rules version. The restore is saved
    as a NEW version, so history is never destroyed."""
    err = _require_house_rules_admin(admin_id)
    if err:
        return err
    try:
        version = int(params.get("version"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "invalid_version",
                "detail": "version must be an integer"}
    from services.ora_chat import house_rules
    try:
        out = await house_rules.restore(admin_id, version)
    except ValueError as e:
        return {"ok": False, "error": "version_not_found", "detail": str(e)[:200]}
    return {"ok": True, "result": {"version": out["rules"]["version"],
                                    "soft_warning": out.get("soft_warning")}}


# ── ORA Dot P0 GitHub wiring (2026-11-29) ──────────────────────────
# The github_* helpers are the ONLY place model-supplied params meet
# a repo context. Three invariants, all fail-closed:
#  1. The repo comes ONLY from the stored proposal's project_id
#     (re-resolved here via repo_scope) — never from params. A
#     model-invented owner/repo in params is ignored outright.
#  2. Write scope is re-established at approve time: the turn's
#     scope_files are gone by then, so the helper re-reads the
#     target path (which re-seeds scope inside invoke_local_tool)
#     before writing. A path that vanished between propose and
#     approve fails instead of writing blind.
#  3. Writes are PR-first: commit onto a fresh ora-dot/* branch,
#     then open a PR against the base branch. Nothing commits
#     straight to the base branch from this path.
async def _call_local_tool(name: str, args: dict, ctx: dict) -> dict | None:
    """Lazy import boundary — same reason as tools._call_local_tool.
    Tests patch this name (catalog._call_local_tool)."""
    from services.local_tools import invoke_local_tool
    return await invoke_local_tool(name, args, ctx)


def _looks_like_not_found(result: dict) -> bool:
    """True when a failed read means 'this path does not exist'
    (as opposed to auth / rate-limit / network failure). The shape
    varies by layer — read_repo_file returns status 404, the
    invoke_local_tool failure mapping returns error_class
    not_found / NOT_FOUND text — so check all three."""
    if not isinstance(result, dict):
        return False
    if result.get("status") == 404:
        return True
    if (result.get("error_class") or "").lower() == "not_found":
        return True
    err = str(result.get("error") or "").lower()
    return "file not found" in err or "not_found" in err


async def _resolve_approve_ctx(db, admin_id, project_id):
    """Approve-time scope resolution (repo_scope.resolve_approve_ctx).
    Returns (local_ctx | None, error | None)."""
    from services.ora_chat_v2 import repo_scope
    return await repo_scope.resolve_approve_ctx(
        db, admin_id=admin_id, project_id=project_id)


async def _github_reseed_scope(local_ctx: dict, path: str,
                               *, allow_missing: bool):
    """Re-read the target path at approve time to re-seed the write
    scope (see invariant 2 above). Returns (ok, error_dict | None).
    allow_missing=True for write_repo_file (a brand-new file has
    nothing to re-read — scope then comes from the path named in the
    approve-time user_prompt); False for patch_repo_file (the file
    must still exist). Any non-not-found read failure fails CLOSED."""
    res = await _call_local_tool("read_repo_file", {"path": path}, local_ctx)
    if res is None:
        return False, {"ok": False, "error": "tool_unavailable"}
    if res.get("ok"):
        return True, None
    if _looks_like_not_found(res):
        if allow_missing:
            return True, None
        return False, {"ok": False, "error": "not_found",
                       "detail": f"{path} no longer exists — re-read it and propose again"}
    return False, {"ok": False, "error": "scope_blocked",
                   "detail": f"could not re-read {path} before writing "
                             f"({str(res.get('error', ''))[:120]}) — nothing was written"}


async def _github_commit_via_pr(*, local_ctx: dict, proposal_id,
                                tool_name: str, tool_args: dict,
                                path: str, commit_message):
    """Commit `tool_args` onto a fresh ora-dot/* branch, then open a
    PR against the base branch. Returns the action result dict. The
    branch name derives from the proposal_id (unique per proposal),
    so a retry never collides with an earlier branch."""
    import uuid

    from services.github_api_writer import create_branch, create_pull_request
    from services.ora_chat_v2 import repo_scope

    bc = local_ctx["bin_ctx"]
    owner, repo, base_branch, token = (
        bc.repo_owner, bc.repo_name, bc.branch, bc.pat)
    pr_branch = f"ora-dot/{(proposal_id or uuid.uuid4().hex[:12])[:12]}"
    try:
        await create_branch(owner, repo, pr_branch, base_branch, token)
    except Exception as e:  # noqa: BLE001
        logger.warning("ora_chat_v2 create_branch(%s) failed: %r", pr_branch, e)
        return {"ok": False, "error": "branch_create_failed",
                "detail": f"could not create branch {pr_branch}: "
                          f"{type(e).__name__}: {str(e)[:160]}"}
    # The write goes through invoke_local_tool on the PR branch so
    # the scope gate + write guard + Vanguard + syntax gate all run
    # exactly as they do on the direct-to-branch path.
    branch_ctx = repo_scope.with_branch(local_ctx, pr_branch)
    res = await _call_local_tool(tool_name, tool_args, branch_ctx)
    if res is None or not res.get("ok"):
        return {"ok": False,
                "error": (res or {}).get("error") or "commit_failed",
                "detail": (res or {}).get("detail") or (res or {}).get("error"),
                "branch": pr_branch}
    title = (commit_message or f"ORA Dot: edit {path}").strip()[:200]
    body = (
        "Opened by ORA Dot (ora_chat_v2) from an approved founder action.\n\n"
        f"Proposal: {proposal_id}\nAction: {tool_name}\nPath: {path}\n"
        f"Base: {base_branch}\n\nReview the diff, then merge when ready."
    )
    try:
        pr = await create_pull_request(owner, repo, head=pr_branch,
                                       base=base_branch, title=title,
                                       body=body, token=token)
    except Exception as e:  # noqa: BLE001
        logger.warning("ora_chat_v2 create_pull_request(%s) failed: %r", pr_branch, e)
        return {"ok": False, "error": "pr_create_failed",
                "detail": f"commit landed on {pr_branch} but the PR "
                          f"could not be opened: {type(e).__name__}: {str(e)[:160]}",
                "branch": pr_branch, "sha": res.get("sha")}
    return {"ok": True, "result": {
        "pr_number": pr.get("number"), "pr_url": pr.get("html_url"),
        "branch": pr_branch, "base": base_branch,
        "sha": res.get("sha"), "path": path}}


async def _github_write_file(db, params: dict, admin_id,
                             project_id, proposal_id) -> dict:
    path = (params.get("path") or "").strip()
    content = params.get("content")
    commit_message = (params.get("commit_message") or "").strip() or None
    if not path:
        return {"ok": False, "error": "missing_param", "detail": "path"}
    if not isinstance(content, str):
        return {"ok": False, "error": "missing_param",
                "detail": "content must be a string (full file body)"}
    local_ctx, err = await _resolve_approve_ctx(db, admin_id, project_id)
    if local_ctx is None:
        return {"ok": False, "error": err or "no_project_selected",
                "detail": "No project resolved for this proposal — "
                          "pin a project to the session and propose again."}
    # The path itself is named in the approve-time prompt, so the
    # scope gate also accepts it for a brand-new file (see
    # _check_write_scope's explicit-path rule).
    local_ctx["user_prompt"] = path
    ok, seed_err = await _github_reseed_scope(local_ctx, path,
                                              allow_missing=True)
    if not ok:
        return seed_err
    return await _github_commit_via_pr(
        local_ctx=local_ctx, proposal_id=proposal_id,
        tool_name="write_repo_file",
        tool_args={"path": path, "content": content,
                   **({"commit_message": commit_message} if commit_message else {})},
        path=path, commit_message=commit_message)


async def _github_patch_file(db, params: dict, admin_id,
                             project_id, proposal_id) -> dict:
    path = (params.get("path") or "").strip()
    old_value = params.get("old_value")
    new_value = params.get("new_value")
    commit_message = (params.get("commit_message") or "").strip() or None
    if not path:
        return {"ok": False, "error": "missing_param", "detail": "path"}
    if not isinstance(old_value, str) or not old_value:
        return {"ok": False, "error": "missing_param",
                "detail": "old_value must be a non-empty string"}
    if not isinstance(new_value, str):
        return {"ok": False, "error": "missing_param",
                "detail": "new_value must be a string"}
    local_ctx, err = await _resolve_approve_ctx(db, admin_id, project_id)
    if local_ctx is None:
        return {"ok": False, "error": err or "no_project_selected",
                "detail": "No project resolved for this proposal — "
                          "pin a project to the session and propose again."}
    local_ctx["user_prompt"] = path
    ok, seed_err = await _github_reseed_scope(local_ctx, path,
                                              allow_missing=False)
    if not ok:
        return seed_err
    return await _github_commit_via_pr(
        local_ctx=local_ctx, proposal_id=proposal_id,
        tool_name="patch_repo_file",
        tool_args={"path": path, "old_value": old_value,
                   "new_value": new_value,
                   **({"commit_message": commit_message} if commit_message else {})},
        path=path, commit_message=commit_message)


async def _github_save_finding(db, params: dict, admin_id,
                               project_id, proposal_id) -> dict:
    """Backlog-only write (Mongo, never git) — no branch, no PR.
    Still re-resolves the repo from the stored proposal so the
    finding lands on the right project's backlog."""
    title = (params.get("title") or "").strip()
    severity = (params.get("severity") or "").strip().lower()
    if not title:
        return {"ok": False, "error": "missing_param", "detail": "title"}
    if severity not in ("critical", "high", "medium", "low"):
        return {"ok": False, "error": "missing_param",
                "detail": "severity must be one of: critical, high, medium, low"}
    local_ctx, err = await _resolve_approve_ctx(db, admin_id, project_id)
    if local_ctx is None:
        return {"ok": False, "error": err or "no_project_selected",
                "detail": "No project resolved for this proposal — "
                          "pin a project to the session and propose again."}
    args = {"title": title, "severity": severity}
    for key in ("file", "line", "description", "fix_hint"):
        if params.get(key) is not None:
            args[key] = params.get(key)
    res = await _call_local_tool("save_finding", args, local_ctx)
    if res is None or not res.get("ok"):
        return {"ok": False,
                "error": (res or {}).get("error") or "save_failed",
                "detail": (res or {}).get("detail")}
    return {"ok": True, "result": res}
