"""
services/seo/kit_run.py — Visibility Kit 2.0: the run entry point (split from kit_engine.py).

P0-2: run_visibility_kit() runs the Kit for one project. Builds
files via build_kit_files(), then either returns patches + unified
diffs (dry_run — zero GitHub writes) or ships them via
ship_files_via_pr(). Never raises for an empty request — an empty
build returns ok=False with the reason, same as the old apply.
"""
from __future__ import annotations

from services.seo.kit_build import build_kit_files
from services.seo.kit_plan import KitOptions
from services.seo.kit_ship import _unified_diff, ship_files_via_pr


async def run_visibility_kit(
    db,
    *,
    project: dict,
    requested_items: list[str],
    token: str,
    options: KitOptions | None = None,
    scan_urls: list[dict] | None = None,
    site_meta: dict | None = None,
    bot_policy: dict | None = None,
    file_tree: list[str] | None = None,
) -> dict:
    """P0-2: run the Visibility Kit for one project. Builds files via
    build_kit_files(), then either returns patches + unified diffs
    (dry_run — zero GitHub writes) or ships them via
    ship_files_via_pr(). Never raises for an empty request — an empty
    build returns ok=False with the reason, same as the old apply."""
    opts = options or KitOptions()
    site_meta = site_meta or {}
    built = await build_kit_files(
        project=project, requested_items=requested_items, token=token,
        scan_urls=scan_urls or [], site_meta=site_meta,
        bot_policy=bot_policy or {}, options=opts, file_tree=file_tree)
    files = built["files"]
    if not files:
        return {"ok": False, "error": "all_conflicted",
                "conflicts": list(built["conflicts"].values()),
                "advisory_skipped": built["advisory_skipped"],
                "not_implemented": [],
                "detected_framework": built["framework"],
                "unknown_framework_fallback": built["unknown_fallback"]}

    if opts.dry_run:
        patches = []
        diffs: dict[str, str] = {}
        for path, after in sorted(files.items()):
            patches.append({"path": path, "action": "modify",
                            "reason": "kit dry_run preview",
                            "before_len": None, "after_len": len(after)})
            diffs[path] = _unified_diff(path, None, after)
        return {
            "ok": True, "dry_run": True, "committed": False,
            "patches": patches, "diffs": diffs,
            "items_covered": built["applied"],
            "advisory_skipped": built["advisory_skipped"],
            "not_implemented": [],
            "conflicts": list(built["conflicts"].values()),
            "detected_framework": built["framework"],
            "unknown_framework_fallback": built["unknown_fallback"],
            "framework_notes": built["framework_notes"],
            "csr_warning": built["csr_warning"],
        }

    shipped = await ship_files_via_pr(
        db, project=project, token=token, files=files,
        applied_names=built["applied"],
        advisory_skipped=built["advisory_skipped"],
        framework=built["framework"],
        unknown_fallback=built["unknown_fallback"],
        framework_notes=built["framework_notes"],
        pr_body_extra=built["pr_body_extra"],
        csr_warning=built["csr_warning"],
        commit_message=opts.commit_message)
    if not shipped.get("ok"):
        shipped.setdefault("advisory_skipped", built["advisory_skipped"])
        shipped.setdefault("not_implemented", [])
        shipped.setdefault("conflicts", list(built["conflicts"].values()))
        shipped.setdefault("detected_framework", built["framework"])
        shipped.setdefault(
            "unknown_framework_fallback", built["unknown_fallback"])
        return shipped
    return {
        **shipped,
        "items_covered": built["applied"],
        "advisory_skipped": built["advisory_skipped"],
        "not_implemented": [],
        "conflicts": list(built["conflicts"].values()),
        "detected_framework": built["framework"],
        "unknown_framework_fallback": built["unknown_fallback"],
        "framework_notes": built["framework_notes"],
        "csr_warning": built["csr_warning"],
    }
