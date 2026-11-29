"""
services/seo/kit_plan.py — Visibility Kit 2.0: planning (split from kit_engine.py).

Holds the plan-time pieces: the PR label, the auto/advisory item sets,
the CSR/framework snippets, framework detection, the framework plan,
and KitOptions. No GitHub I/O here — pure planning, unit-testable
without a network call. Imported by kit_build.py and re-exported by
the services.seo.kit_engine facade (tests + callers keep importing
these names from kit_engine).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# The webhook branch in loop_safety.dispatch_pull_request_webhook
# matches labels starting "auremcto/visibility-kit-" (trailing dash
# is part of the prefix). A label without that prefix is invisible to
# it — that is exactly how Kit PRs used to fall through to the
# log-only path (B5). Keep this value in sync with that prefix.
KIT_PR_LABEL = "auremcto/visibility-kit-apply"

# Items the Kit can apply itself (auto) vs checklist-only (advisory).
# Single source of truth; build_kit_files and the visibility_apply
# compatibility delegate re-export these names.
IMPLEMENTED_AUTO_ITEMS = {
    "ai_crawler_policy", "structured_data", "sitemap_auto",
    "preferred_sources", "llms_txt", "answer_blocks",
}
ADVISORY_ITEMS = {
    "image_quick_wins", "google_business_profile",
    "search_console_gbp_check", "google_platforms_connected",
}

# CSR warning copy — shown in the PR body + result for React/Vite
# CSR sites. B8 nuance: the JSON-LD/badge ARE readable by a non-JS
# fetcher because they sit in the static index.html file itself, so
# this is a warning, not a refusal — the hard failure is only where
# no index.html exists at all (Next.js App Router / WordPress /
# Shopify), which the framework plan below handles by skipping the
# HTML inject instead.
CSR_WARNING = (
    "This site renders client-side (React/Vite): the Kit injects into "
    "the static index.html. Google renders it, but a fetcher that "
    "does not run JavaScript (including some ChatGPT fetches) may not "
    "see content that only exists after JavaScript runs."
)

NEXT_METADATA_SNIPPET = """\
Add to app/layout.tsx `metadata` (copy-paste — the Kit does not edit
source files for Next.js App Router sites, there is no index.html to
inject into):

  export const metadata = {{
    title: "{name}",
    description: "{description}",
  }};
"""

WORDPRESS_MU_PLUGIN_SNIPPET = """\
WordPress site — the Kit does not edit theme files. Add this as a
must-use plugin (wp-content/mu-plugins/aurem-visibility.php) or paste
the JSON-LD into your SEO plugin's custom-schema field:

  <?php
  // AUREM Visibility Kit — JSON-LD for {name}
  add_action('wp_head', function () {{
    echo '<script type="application/ld+json">{{"@context": \
"https://schema.org", "@type": "Organization", "name": "{name}", \
"url": "{url}"}}</script>';
  }});
"""

SHOPIFY_LIQUID_SNIPPET = """\
Shopify site — the Kit does not edit theme files. Paste this into
theme.liquid before </head> (Online Store > Themes > Edit code):

  <script type="application/ld+json">
  {{"@context": "https://schema.org", "@type": "Organization",
    "name": "{name}", "url": "{url}"}}
  </script>
"""


def _extra_framework_from_tree(file_tree: list[str]) -> str | None:
    """Detect the frameworks detect_framework() misses (B9): WordPress
    and Shopify have no package.json deps to key on, but their trees
    are unmistakable. Returns the framework or None."""
    paths = file_tree or []
    if any(p.startswith("wp-content/") or p.startswith("wp-includes/")
           or p in ("wp-config.php", "wp-admin/index.php") for p in paths):
        return "wordpress"
    if any(p.endswith(".liquid") or p == "config/settings_schema.json"
           for p in paths):
        return "shopify"
    return None


def _framework_plan(
    framework: str, unknown_fallback: bool, *, site_name: str,
    site_url: str, description: str,
) -> dict:
    """What the framework means for the HTML inject. Returns:
    html_inject (bool), csr_warning (str|None), notes (list[str]),
    pr_body_extra (str). The hard rule: where no index.html exists
    (Next App Router / WordPress / Shopify) we NEVER invent an HTML
    file to inject into — we ship the file items (robots/sitemap/
    llms/answers.md) and put a copy-paste snippet in the PR body."""
    notes: list[str] = []
    extra = ""
    if framework == "next":
        notes.append(
            "Next.js App Router: no index.html to inject into — JSON-LD "
            "and the Preferred Sources badge are NOT auto-applied. "
            "Copy the metadata snippet from the PR body into "
            "app/layout.tsx instead.")
        extra = NEXT_METADATA_SNIPPET.format(
            name=site_name, description=description or site_name)
        return {"html_inject": False, "csr_warning": None, "notes": notes,
                "pr_body_extra": extra}
    if framework == "wordpress":
        notes.append(
            "WordPress: theme files are not edited — JSON-LD and the "
            "badge are NOT auto-applied. Use the mu-plugin snippet in "
            "the PR body.")
        extra = WORDPRESS_MU_PLUGIN_SNIPPET.format(name=site_name, url=site_url or "")
        return {"html_inject": False, "csr_warning": None, "notes": notes,
                "pr_body_extra": extra}
    if framework == "shopify":
        notes.append(
            "Shopify: theme files are not edited — JSON-LD is NOT "
            "auto-applied. Paste the Liquid snippet from the PR body "
            "into theme.liquid.")
        extra = SHOPIFY_LIQUID_SNIPPET.format(name=site_name, url=site_url or "")
        return {"html_inject": False, "csr_warning": None, "notes": notes,
                "pr_body_extra": extra}
    if framework == "react":
        return {"html_inject": True, "csr_warning": CSR_WARNING,
                "notes": [CSR_WARNING], "pr_body_extra": ""}
    if unknown_fallback:
        notes.append(
            "Framework unknown — treated as static injection into the "
            "found HTML entry file; check the PR diff before merging.")
    return {"html_inject": True, "csr_warning": None, "notes": notes,
            "pr_body_extra": extra}


def _domain_from_url(url: str | None) -> str | None:
    if not url:
        return None
    from urllib.parse import urlparse
    return urlparse(url).netloc or None


@dataclass
class _BuildCtx:
    """Shared build state, threaded through the item builders."""
    project: dict
    requested_items: list[str]
    token: str
    scan_urls: list[dict]
    site_meta: dict
    bot_policy: dict
    options: KitOptions
    tree: list[str]
    to_apply: list[str]
    advisory_skipped: list[str]
    framework: str
    unknown_fallback: bool
    plan: dict
    site_name: str
    resolved_url: str
    schema: dict
    faqs: list[dict]
    answers_result: dict
    scan_date: str
    files: dict = field(default_factory=dict)
    conflicts: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    html_path: str = "index.html"
    html_probe: Optional[str] = None

    @property
    def owner(self) -> str:
        return self.project.get("github_owner") or self.project.get("owner")

    @property
    def repo(self) -> str:
        return self.project.get("github_repo") or self.project.get("repo")

    @property
    def base_branch(self) -> str:
        return self.project.get("branch") or "main"



@dataclass
class KitOptions:
    """Per-run knobs for run_visibility_kit()."""
    dry_run: bool = False
    # Framework-aware handling (P0-2). Turning this off restores the
    # old static-inject behaviour for every framework — only useful
    # for a test that wants to isolate the generators.
    framework_aware: bool = True
    # Optional orchestrator extras, off by default on the Kit path.
    # include_meta needs title/description to do anything.
    # include_alts needs an explicit alt_provider (see module
    # docstring: with no provider the LLM-fallback would write the
    # filename-derived alt the Kit forbids, so alts stay skipped).
    include_meta: bool = False
    include_alts: bool = False
    alt_provider: Optional[object] = field(default=None, repr=False)
    site_url: str = ""
    title: str = ""
    description: str = ""
    og_image: str = ""
    author: str = ""
    commit_message: str = "Visibility Kit — by AUREM"
    force: bool = False
