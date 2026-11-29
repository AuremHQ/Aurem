"""
services/seo/kit_ship.py — Visibility Kit 2.0: the ship primitive (split from kit_engine.py).

P0-2: ship_files_via_pr() is THE only ship path for Kit +
orchestrator fixes: throwaway branch -> commit -> draft PR -> label.
Never commits to the project's base branch; callers pass only file
contents, never a branch name to write to. Label attach is
best-effort (a label failure never blocks a ship that already landed
a commit + PR) — but it is attempted on both new AND reused PRs, so
pre-2.0 PRs gain the label on re-apply.

GitHub writes go through the services.seo.kit_engine facade
namespace at call time so the existing tests, which patch those
names on kit_engine, keep working unchanged.
"""
from __future__ import annotations

import difflib
import logging
import time

import services.seo.kit_engine as _facade
from services.seo.kit_plan import KIT_PR_LABEL

logger = logging.getLogger(__name__)


def _unified_diff(path: str, before: str | None, after: str) -> str:
    """Unified diff for a dry_run patch (before None = new file)."""
    before_lines = (before or "").splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    return "".join(difflib.unified_diff(
        before_lines, after_lines,
        fromfile=f"a/{path}" if before is not None else "/dev/null",
        tofile=f"b/{path}",
    ))


def _render_pr_body(
    applied: list[str], advisory: list[str], paths: list[str], branch: str,
    *, framework_notes: list[str] | None = None, pr_body_extra: str = "",
    csr_warning: str | None = None, label: str = KIT_PR_LABEL,
) -> str:
    changes = "\n".join(f"- {p} (managed block)" for p in paths)
    advisory_line = (f"Advisory (not applied): {advisory} → see report"
                     if advisory else "")
    notes = ""
    if framework_notes:
        notes = "\n### Framework notes\n" + "\n".join(f"- {n}" for n in framework_notes) + "\n"
    csr = f"\n### CSR warning\n{csr_warning}\n" if csr_warning else ""
    extra = f"\n{pr_body_extra}\n" if pr_body_extra else ""
    csp_note = (
        "\n### Note\nIf this site sends a Content-Security-Policy header, "
        "add `news.google.com` to `script-src` or the Preferred Sources "
        "button script will be blocked (the deeplink fallback link still "
        "works either way).\n"
        if "preferred_sources" in applied else ""
    )
    return (
        f"## Visibility Kit ({', '.join(applied)}) — by AUREM\n"
        f"Adds: {applied}\n"
        f"{advisory_line}\n"
        f"### Changes\n{changes}\n"
        f"{notes}{csr}{extra}{csp_note}"
        f"### Revert\ngh branch delete {branch}\n"
        f"_Created by AUREM Visibility Kit. No user copy was modified. "
        f"Training-bot choices per settings. Label: `{label}` — removing "
        f"it breaks merge tracking._\n"
    )


async def _open_and_label_pr(
    *, owner: str, repo: str, branch: str, base_branch: str, token: str,
    files: dict[str, str], applied_names: list[str],
    advisory_skipped: list[str], framework_notes: list[str] | None,
    pr_body_extra: str, csr_warning: str | None,
) -> dict:
    """Open (or reuse) the Kit PR and attach the tracking label.
    Returns the PR result dict, or an ok=False dict when no PR URL
    came back. Label failure is best-effort: logged, never fatal."""
    body = _render_pr_body(
        applied_names, advisory_skipped, sorted(files.keys()), branch,
        framework_notes=framework_notes, pr_body_extra=pr_body_extra,
        csr_warning=csr_warning)
    pr_result = await _facade.open_or_reuse_pr(
        owner=owner, repo=repo, head_branch=branch, base_branch=base_branch,
        title=f"Visibility Kit ({', '.join(applied_names)}) — by AUREM",
        body=body, token=token,
        update_comment=(
            f"**AUREM Visibility Kit — updated.** New commit re-applies "
            f"{', '.join(applied_names)}.\n\n"
            f"_Reusing this PR instead of opening a duplicate — same "
            f"project, still open._"))
    pr_url = pr_result.get("pr_url")
    if not pr_url:
        return {"ok": False, "error": f"pr_open_failed_{pr_result.get('error')}",
                "branch": branch}
    pr_number = pr_result.get("pr_number")
    # P0-4: label at creation (and on reuse) so the webhook's kit
    # branch can route the PR. Best-effort by design.
    label_ok, label_err = await _facade.add_pr_label(
        owner=owner, repo=repo, pr_number=pr_number, label=KIT_PR_LABEL, token=token)
    if not label_ok:
        logger.warning(
            "kit ship: label %s failed on %s/%s#%s: %s (merge tracking "
            "will miss this PR until the label is added manually)",
            KIT_PR_LABEL, owner, repo, pr_number, label_err)
    return {"ok": True, "pr_url": pr_url, "pr_number": pr_number,
            "reused": bool(pr_result.get("reused")), "label_ok": bool(label_ok),
            "label_error": label_err}


async def _record_ship_state(
    db, *, project_id: str, branch: str,
    pr_url: str, pr_number: int, applied_names: list[str], framework: str,
) -> None:
    """Write the pr_created state rows + application record."""
    now = time.time()
    for item_key in applied_names:
        await db.visibility_state.update_one(
            {"project_id": project_id, "item_id": item_key},
            {"$set": {
                "status": "pr_created", "detected_framework": framework,
                "detail": {"pr_url": pr_url, "branch": branch},
                "updated_at": now}},
            upsert=True)
    await db.visibility_applications.insert_one({
        "project_id": project_id, "branch": branch, "pr_number": pr_number,
        "pr_url": pr_url, "items": applied_names, "status": "open",
        "label": KIT_PR_LABEL, "created_at": now})


async def ship_files_via_pr(
    db,
    *,
    project: dict,
    token: str,
    files: dict[str, str],
    applied_names: list[str],
    advisory_skipped: list[str] | None = None,
    framework: str = "static",
    unknown_fallback: bool = False,
    framework_notes: list[str] | None = None,
    pr_body_extra: str = "",
    csr_warning: str | None = None,
    commit_message: str | None = None,
) -> dict:
    """Ship an already-built file set as a draft PR. THE only ship
    path for Kit + orchestrator fixes: throwaway branch -> commit ->
    draft PR -> label. Never commits to the project's base branch;
    callers pass only file contents, never a branch name to write to.
    Returns the same shape visibility_apply.apply_visibility_kit
    returned, plus label_ok / reused."""
    owner = project.get("github_owner") or project.get("owner")
    repo = project.get("github_repo") or project.get("repo")
    base_branch = project.get("branch") or "main"
    project_id = project["project_id"]
    user_id = project["user_id"]
    advisory_skipped = advisory_skipped or []

    branch = _facade.ship_branch_name(f"visibility-kit-{project_id}")
    ok, err = await _facade.create_or_reuse_branch(
        owner=owner, repo=repo, base_branch=base_branch, new_branch=branch, token=token)
    if not ok:
        return {"ok": False, "error": f"branch_create_failed_{err}"}

    author_name, author_email = await _facade.resolve_git_identity(db, user_id)
    msg = commit_message or f"Visibility Kit ({', '.join(applied_names)}) — by AUREM"
    commit = await _facade.commit_files(
        owner, repo, branch, token, files, msg,
        author_name=author_name, author_email=author_email)

    opened = await _open_and_label_pr(
        owner=owner, repo=repo, branch=branch, base_branch=base_branch,
        token=token, files=files, applied_names=applied_names,
        advisory_skipped=advisory_skipped, framework_notes=framework_notes,
        pr_body_extra=pr_body_extra, csr_warning=csr_warning)
    if not opened.get("ok"):
        return opened
    await _record_ship_state(
        db, project_id=project_id, branch=branch,
        pr_url=opened["pr_url"], pr_number=opened["pr_number"],
        applied_names=applied_names, framework=framework)
    return {
        "ok": True, "branch": branch, "pr_url": opened["pr_url"],
        "pr_number": opened["pr_number"],
        "reused": opened["reused"], "label_ok": opened["label_ok"],
        "label_error": opened["label_error"], "items_covered": applied_names,
        # The branch commit SHA — orchestrator callers (E-4b) keep
        # reporting a commit SHA, now the throwaway-branch one.
        "commit_sha": (commit or {}).get("sha"),
        "commit_url": (commit or {}).get("html_url"),
    }
