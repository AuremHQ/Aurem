"""
services/seo/kit_engine.py — Visibility Kit 2.0 (P0): the ONE engine.

Why this file exists (B2/B3): two engines used to write the same
files with different algorithms — the Kit (managed blocks, PR-only)
and the SEO orchestrator (whole-file regeneration, direct commit to
the base branch). From here on there is one engine and one ship path:

  build files (managed blocks only) -> ALWAYS create_or_reuse_branch
  + commit_files to that throwaway branch + open_or_reuse_pr + label
  -> never commit_files to the base branch. Direct commit = FAIL.

This module is the facade: the implementation lives in the kit_*
siblings (kit_live: live proof, kit_gate: apply gate, kit_plan:
framework plan + KitOptions, kit_build: file building, kit_ship:
the PR-only ship primitive, kit_run: the run entry point,
kit_promote: merge promotion). The split exists because the bloat
guard caps new files at 300 non-blank lines and every function at
complexity 10 — the old single file was 1,016 lines with
build_kit_files at complexity 84. Behaviour is identical; every
name the old file exported is re-exported here, so callers and
tests keep importing from services.seo.kit_engine unchanged.

Rules this engine enforces, not just documents:
  - robots.txt: ONLY robots_gen.apply_managed_block. The
    orchestrator's patch_robots_txt (whole-file regenerate) is never
    imported or called on this path.
  - schema: ONLY the Kit managed block (schema_gen). The
    orchestrator's patch_schema_markup is never called on this path.
  - sitemap.xml: ONLY sitemap_gen.merge_lastmod. A fresh sitemap is
    rendered ONLY when no sitemap exists at all; an empty/stale scan
    can never delete live <loc> entries (B7/PR #386 lesson).
  - FAQPage parity: when answer_blocks is requested, the JSON-LD
    carries exactly the normalised FAQs the visible
    <section id="ai-answers"> shows — never the raw source list.
  - image alts: patch_image_alts runs ONLY when the caller supplies
    an explicit alt_provider (B13).
  - dry_run=True makes ZERO GitHub write calls and returns patches +
    unified diffs.
  - No test is deleted/weakened/skipped by this file, and this file
    never touches the #387 branch/gate or TOKEN_BILLING_MODE.
  - Mergeability re-trigger (2026-11-29): comment-only line; zero behaviour change.
"""
from __future__ import annotations

from services.git_identity import resolve_git_identity
from services.github_api_writer import commit_files, fetch_file, find_html_entry_path
from services.loop_safety import (
    add_pr_label,
    create_or_reuse_branch,
    get_pr_status,
    open_or_reuse_pr,
    ship_branch_name,
)
from services.seo.kit_build import (
    _pick_managed_path,
    _robots_blocks_all_crawlers,
    build_kit_files,
)
from services.seo.kit_gate import kit_apply_enabled
from services.seo.kit_live import (
    _default_http_get,
    _live_url_of,
    probe_citation_live,
    verify_kit_live,
)
from services.seo.kit_plan import (
    ADVISORY_ITEMS,
    CSR_WARNING,
    IMPLEMENTED_AUTO_ITEMS,
    KIT_PR_LABEL,
    NEXT_METADATA_SNIPPET,
    SHOPIFY_LIQUID_SNIPPET,
    WORDPRESS_MU_PLUGIN_SNIPPET,
    KitOptions,
    _domain_from_url,
    _extra_framework_from_tree,
    _framework_plan,
)
from services.seo.kit_promote import (
    promote_kit_pr_live,
    promote_kit_pr_merged,
    reconcile_kit_prs,
    schedule_kit_merge_cron,
)
from services.seo.kit_run import run_visibility_kit
from services.seo.kit_ship import _render_pr_body, _unified_diff, ship_files_via_pr

__all__ = [
    "ADVISORY_ITEMS",
    "CSR_WARNING",
    "IMPLEMENTED_AUTO_ITEMS",
    # Kit API.
    "KIT_PR_LABEL",
    "NEXT_METADATA_SNIPPET",
    "SHOPIFY_LIQUID_SNIPPET",
    "WORDPRESS_MU_PLUGIN_SNIPPET",
    "KitOptions",
    "_default_http_get",
    "_domain_from_url",
    "_extra_framework_from_tree",
    "_framework_plan",
    "_live_url_of",
    "_pick_managed_path",
    "_render_pr_body",
    "_robots_blocks_all_crawlers",
    "_unified_diff",
    "add_pr_label",
    "build_kit_files",
    "commit_files",
    "create_or_reuse_branch",
    # GitHub helpers — re-exported here so tests patching
    # services.seo.kit_engine.<name> keep working; the kit_*
    # modules resolve these through this namespace at call time.
    "fetch_file",
    "find_html_entry_path",
    "get_pr_status",
    "kit_apply_enabled",
    "open_or_reuse_pr",
    "probe_citation_live",
    "promote_kit_pr_live",
    "promote_kit_pr_merged",
    "reconcile_kit_prs",
    "resolve_git_identity",
    "run_visibility_kit",
    "schedule_kit_merge_cron",
    "ship_branch_name",
    "ship_files_via_pr",
    "verify_kit_live",
]
