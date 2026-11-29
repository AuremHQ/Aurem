"""
services/ora_chat_v2/repo_scope.py — ORA Dot P0 GitHub wiring
(2026-11-29).

Resolves WHICH repo an ORA Dot turn acts on. The admin session is
pinned to one project (stored on the session doc as `project_id`,
set via POST /sessions/{id}/project); every turn builds a fresh
`BINContext` for it and a fresh per-turn `local_ctx` for
`services.local_tools.invoke_local_tool`.

Rules (from the wiring plan §A.2, all fail-closed):
- No project pinned → local_ctx is None; the github_* tools refuse
  with the same "no project selected" shape local_tools uses. Never
  guess a repo.
- No silent auto-infer — a project that cannot be resolved (wrong
  user, App uninstalled, no credential) is surfaced as a plain error
  in the state block; the turn still runs, but GitHub tools refuse.
- `scope_files` is fresh per turn and never persisted on the session
  — a file discovered last week must not stay writable forever.
- The repo identity NEVER comes from model output: helpers that
  execute writes re-resolve from the session's project_id, never
  from `params`.
"""
from __future__ import annotations

import logging
from dataclasses import replace as _dc_replace

from fastapi import HTTPException

from services.bin_context import BINContext, build_bin_context

logger = logging.getLogger(__name__)


def build_local_ctx(bin_ctx: BINContext, admin_id: str,
                    project_id: str, user_prompt: str = "") -> dict:
    """Fresh per-turn ctx for invoke_local_tool. `scope_files` starts
    empty and accumulates within the turn only."""
    return {
        "bin_ctx": bin_ctx,
        "user_id": admin_id,
        "project_id": project_id,
        "user_prompt": user_prompt,
        "scope_files": set(),
    }


def with_branch(local_ctx: dict, branch: str) -> dict:
    """Shallow copy of a turn ctx whose bin_ctx targets `branch`
    (BINContext is frozen — dataclasses.replace). Used by the PR-first
    write path: the approved change commits onto a fresh `ora-dot/*`
    branch, never onto the project's base branch. The scope_files set
    is shared with the original ctx on purpose — the approve-time
    re-read already seeded it."""
    bc = local_ctx.get("bin_ctx")
    if bc is None:
        return dict(local_ctx)
    out = dict(local_ctx)
    out["bin_ctx"] = _dc_replace(bc, branch=branch)
    return out


async def resolve_turn_ctx(db, *, admin_id: str,
                           session: dict) -> tuple[dict | None, str | None]:
    """Resolve the turn's repo scope from the session's pinned
    project. Returns (local_ctx | None, repo_status_line).

    - No project pinned → (None, "no project selected" line).
    - Resolved → (local_ctx, "owner/repo@branch" line).
    - Resolution failed (wrong user / App uninstalled / no
      credential) → (None, line naming the failure). The turn still
      runs; GitHub tools refuse with the no-project error.
    """
    project_id = ((session or {}).get("project_id") or "").strip()
    if not project_id or project_id == "home":
        return None, (
            "connected_repo: none (no project pinned to this session — "
            "GitHub tools need a project first)"
        )
    try:
        bc = await build_bin_context(admin_id, project_id, db,
                                     is_founder=True)
    except HTTPException as e:
        logger.warning(
            "ora_chat_v2 repo_scope: project %s unresolvable for %s: %s",
            project_id, admin_id, e.detail)
        return None, (
            f"connected_repo: none (pinned project {project_id} "
            f"unavailable: {e.detail})"
        )
    except Exception as e:  # noqa: BLE001 — never break a turn on scope plumbing
        logger.warning(
            "ora_chat_v2 repo_scope: unexpected failure for %s: %r",
            project_id, e)
        return None, (
            f"connected_repo: none (pinned project {project_id} "
            "unavailable: unexpected error)"
        )
    local_ctx = build_local_ctx(bc, admin_id, project_id)
    line = (f"connected_repo: {bc.repo_owner}/{bc.repo_name}@{bc.branch} "
            f"(project {project_id})")
    return local_ctx, line


async def resolve_approve_ctx(db, *, admin_id: str,
                              project_id: str | None) -> tuple[dict | None, str | None]:
    """Re-resolve the repo scope at APPROVE time from the stored
    proposal's project_id — never from model params. Returns
    (local_ctx | None, error | None). A failure here means the action
    must not execute (project re-pointed, App uninstalled, ...)."""
    project_id = (project_id or "").strip()
    if not project_id or project_id == "home":
        return None, "no_project_selected"
    try:
        bc = await build_bin_context(admin_id, project_id, db,
                                     is_founder=True)
    except HTTPException as e:
        logger.warning(
            "ora_chat_v2 repo_scope: approve-time resolve failed for %s: %s",
            project_id, e.detail)
        return None, "project_unavailable"
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "ora_chat_v2 repo_scope: approve-time unexpected failure for %s: %r",
            project_id, e)
        return None, "project_unavailable"
    return build_local_ctx(bc, admin_id, project_id), None
