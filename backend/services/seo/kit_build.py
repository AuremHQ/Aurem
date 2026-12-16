"""
services/seo/kit_build.py — Visibility Kit 2.0: file building (split from kit_engine.py).

P0-2: build_kit_files() builds the Kit's file set WITHOUT writing
anything to GitHub — the only I/O is GitHub reads. Managed blocks
only: robots ONLY apply_managed_block, schema ONLY the Kit managed
block, sitemap ONLY merge_lastmod (a fresh sitemap renders only
when none exists; an empty/stale scan can never delete live <loc>
entries — B7/PR #386 lesson). Image alts run ONLY with an explicit
alt_provider (filename-derived alt text is forbidden, B13).

GitHub reads go through the services.seo.kit_engine facade namespace
at call time (kit_engine.fetch_file / find_html_entry_path) so the
existing tests, which patch those names on kit_engine, keep working
unchanged. Never import the GitHub helpers directly here.
"""
from __future__ import annotations

import time

import services.seo.kit_engine as _facade
from services.seo import robots_txt as robots_gen
from services.seo import schema_markup as schema_gen
from services.seo import sitemap as sitemap_gen
from services.seo.answer_blocks import build_answer_blocks
from services.seo.framework_detect import detect_framework
from services.seo.kit_items import (
    _build_alts,
    _build_answer_blocks,
    _build_llms,
    _build_meta,
    _build_preferred_sources,
)
from services.seo.kit_plan import (
    ADVISORY_ITEMS,
    IMPLEMENTED_AUTO_ITEMS,
    KitOptions,
    _BuildCtx,
    _extra_framework_from_tree,
    _framework_plan,
)


async def _pick_managed_path(
    owner: str, repo: str, base_branch: str, token: str,
    filename: str, file_tree: list[str],
) -> tuple[str, str | None]:
    """Where a root-or-public file (robots.txt / sitemap.xml) lives.
    Prefers public/ when the tree has it, else the side that already
    exists, else the root. Returns (path, existing_content)."""
    has_public = any(p == "public" or p.startswith("public/") for p in file_tree)
    public_path = f"public/{filename}"
    existing_public = await _facade.fetch_file(owner, repo, public_path, base_branch, token)
    existing_root = await _facade.fetch_file(owner, repo, filename, base_branch, token)
    if has_public or existing_public is not None:
        return public_path, existing_public
    if existing_root is not None:
        return filename, existing_root
    return filename, None


def _robots_blocks_all_crawlers(existing: str | None) -> bool:
    """True when the existing robots.txt has a `User-agent: *` group
    with `Disallow: /`. That blocks Googlebot too — and the Kit's
    per-bot Allow lines only cover the named AI search bots, so a
    global disallow is worth a note in the PR body, not silent
    acceptance. (RFC 9309 longest-match: a named-bot group beats
    `*`, which is why the retrieval bots stay allowed.)"""
    if not existing:
        return False
    group_star = False
    for line in existing.splitlines():
        s = line.strip()
        if s.lower().startswith("user-agent:"):
            group_star = s.split(":", 1)[1].strip() == "*"
        elif group_star and s.lower().startswith("disallow:") \
                and s.split(":", 1)[1].strip() == "/":
            return True
    return False


async def _fetch_detection_tree(
    owner: str, repo: str, base_branch: str, token: str,
    file_tree: list[str] | None, site_meta: dict, options: KitOptions,
) -> list[str]:
    """Tree for framework detection. Fetches it once when no tree is
    on file at all; an explicitly empty tree ([]) means "no files",
    not "unknown" — never fetch for that case."""
    from services.repo_context import _fetch_tree

    tree = (list(file_tree) if file_tree is not None
            else list(site_meta.get("file_tree") or []))
    if options.framework_aware and file_tree is None and not tree:
        try:
            fetched, _truncated = await _fetch_tree(owner, repo, base_branch, token)
            tree = [n.get("path", "") for n in (fetched or []) if n.get("path")]
        except Exception:                                    # noqa: BLE001
            tree = []  # framework falls back to unknown + PR note
    return tree


def _detect_framework_for_tree(
    tree: list[str], site_meta: dict, options: KitOptions,
) -> tuple[str, bool]:
    framework, unknown_fallback = detect_framework(tree, site_meta.get("package_json"))
    if options.framework_aware:
        extra = _extra_framework_from_tree(tree)
        if extra:
            framework, unknown_fallback = extra, False
    return framework, unknown_fallback


def _resolve_site_url(
    project: dict, site_meta: dict, options: KitOptions,
) -> tuple[str, str]:
    repo = project.get("github_repo") or project.get("repo")
    site_name = project.get("name") or repo or "this site"
    domain = site_meta.get("domain")
    if domain:
        domain = str(domain).strip("/")
        resolved_url = domain if domain.startswith("http") else "https://" + domain
    else:
        resolved_url = (
            project.get("preview_url") or project.get("live_url")
            or options.site_url or ""
        )
    return site_name, resolved_url


def _make_plan(
    framework: str, unknown_fallback: bool, site_name: str,
    resolved_url: str, description: str, options: KitOptions,
) -> dict:
    if options.framework_aware:
        return _framework_plan(
            framework, unknown_fallback, site_name=site_name,
            site_url=resolved_url, description=description)
    return {"html_inject": True, "csr_warning": None, "notes": [],
            "pr_body_extra": ""}


async def _resolve_tree_and_framework(
    project: dict, requested_items: list[str], token: str,
    site_meta: dict, options: KitOptions, file_tree: list[str] | None,
) -> tuple[list[str], str, bool, dict, str, str]:
    """Tree + framework + plan. Returns (tree, framework,
    unknown_fallback, plan, site_name, resolved_url)."""
    owner = project.get("github_owner") or project.get("owner")
    repo = project.get("github_repo") or project.get("repo")
    base_branch = project.get("branch") or "main"
    tree = await _fetch_detection_tree(
        owner, repo, base_branch, token, file_tree, site_meta, options)
    framework, unknown_fallback = _detect_framework_for_tree(tree, site_meta, options)
    site_name, resolved_url = _resolve_site_url(project, site_meta, options)
    plan = _make_plan(
        framework, unknown_fallback, site_name, resolved_url,
        options.description or site_meta.get("description") or "", options)
    return tree, framework, unknown_fallback, plan, site_name, resolved_url


def _compute_answers(
    site_name: str, resolved_url: str, site_meta: dict,
    options: KitOptions, requested_items: list[str], faqs: list[dict],
) -> dict:
    """Precompute the answer blocks (only when requested). The
    caller feeds faqs_used into the schema dict for FAQPage parity."""
    if "answer_blocks" not in requested_items:
        return {}
    return build_answer_blocks(
        site_name=site_name, site_url=resolved_url,
        description=options.description or site_meta.get("description") or "",
        pricing_note=(site_meta.get("pricing_note") or ""),
        faqs=faqs,
        howto=site_meta.get("howto"),
    )


def _resolve_site_and_answers(
    site_name: str, resolved_url: str, site_meta: dict, options: KitOptions,
    requested_items: list[str],
) -> tuple[dict, list[dict], dict]:
    """Schema dict + source FAQs + precomputed answer blocks.
    FAQPage parity (Google: markup must match the visible page):
    when answer_blocks is requested, the JSON-LD carries exactly the
    normalised FAQs the visible <section id="ai-answers"> shows —
    trimmed to 40–60 words, number-bearing — never the raw source
    list, which may hold over-long or number-free answers the
    visible section skips."""
    schema = dict(site_meta.get("schema") or {})
    schema.setdefault("name", site_name)
    if resolved_url:
        schema.setdefault("url", resolved_url)
    # SEO content fix: site_meta.schema is never populated by any
    # writer, so fill the schema from facts already on file
    # (description / logo / sameAs / howto) instead of shipping
    # hollow name+url JSON-LD. Explicit schema values still win.
    for key, value in (
            ("description", options.description
             or site_meta.get("description")),
            ("logo_url", site_meta.get("logo_url")),
            ("sameAs", site_meta.get("sameAs")),
            ("howto", site_meta.get("howto"))):
        if value:
            schema.setdefault(key, value)
    faqs = list(site_meta.get("faqs") or [])
    if faqs:
        schema["faqs"] = faqs
    answers_result = _compute_answers(
        site_name, resolved_url, site_meta, options, requested_items, faqs)
    if answers_result:
        schema["faqs"] = answers_result["faqs_used"]
        if answers_result["faqs_used"]:
            # The visible #ai-answers section will be injected, so
            # Speakable has a real target on the page.
            schema["speakable"] = True
    return schema, faqs, answers_result


async def _build_robots(ctx: _BuildCtx) -> None:
    if "ai_crawler_policy" not in ctx.to_apply:
        return
    robots_path, existing_robots = await _pick_managed_path(
        ctx.owner, ctx.repo, ctx.base_branch, ctx.token, "robots.txt", ctx.tree)
    if _robots_blocks_all_crawlers(existing_robots):
        ctx.notes.append(
            "robots.txt currently disallows ALL crawlers (User-agent: * "
            "/ Disallow: /) — Googlebot is blocked too. The Kit's "
            "per-bot Allow lines cover the named AI search bots only; "
            "review before merging.")
    ctx.files[robots_path] = robots_gen.apply_managed_block(existing_robots, ctx.bot_policy)


async def _resolve_html_entry(ctx: _BuildCtx) -> None:
    """Resolve the HTML entry path once (shared by the HTML items)."""
    html_needed = bool(
        {"structured_data", "preferred_sources", "answer_blocks"} & set(ctx.to_apply)
    ) and ctx.plan["html_inject"]
    if not html_needed:
        return
    ctx.html_path = ctx.site_meta.get("html_entry_path") or "index.html"
    ctx.html_probe = await _facade.fetch_file(
        ctx.owner, ctx.repo, ctx.html_path, ctx.base_branch, ctx.token)
    if ctx.html_probe is None:
        found = await _facade.find_html_entry_path(
            ctx.owner, ctx.repo, ctx.base_branch, ctx.token)
        if found:
            ctx.html_path = found
            ctx.html_probe = await _facade.fetch_file(
                ctx.owner, ctx.repo, ctx.html_path, ctx.base_branch, ctx.token)


async def _build_structured_data(ctx: _BuildCtx) -> None:
    if "structured_data" not in ctx.to_apply:
        return
    if not ctx.plan["html_inject"]:
        ctx.conflicts["structured_data"] = (
            f"framework {ctx.framework}: no HTML entry file to inject into — "
            "see the PR-body snippet instead")
    elif ctx.html_probe is None:
        ctx.conflicts["structured_data"] = f"{ctx.html_path} not found in this repo"
    elif not ctx.resolved_url:
        ctx.conflicts["structured_data"] = (
            "no site URL/domain on file — cannot build valid JSON-LD")
    elif schema_gen._START not in ctx.html_probe and "</head>" not in ctx.html_probe \
            and not ctx.options.force:
        ctx.conflicts["structured_data"] = f"{ctx.html_path} has no </head> to inject into"
    elif "</head>" in ctx.html_probe and schema_gen._START not in ctx.html_probe:
        block = schema_gen.render_json_ld(ctx.schema)
        ctx.files[ctx.html_path] = ctx.html_probe.replace("</head>", block + "</head>", 1)
    else:
        ctx.files[ctx.html_path] = schema_gen.apply_managed_block(ctx.html_probe, ctx.schema)


async def _build_sitemap(ctx: _BuildCtx) -> None:
    if "sitemap_auto" not in ctx.to_apply:
        return
    # ONLY merge_lastmod (B2/B7). Regenerate from scratch ONLY when
    # no sitemap exists at all — and only then, only if the scan
    # actually found URLs; an empty scan + no sitemap is a conflict,
    # not an empty sitemap.
    sitemap_path, existing_sitemap = await _pick_managed_path(
        ctx.owner, ctx.repo, ctx.base_branch, ctx.token, "sitemap.xml", ctx.tree)
    if existing_sitemap is None and not ctx.scan_urls:
        ctx.conflicts["sitemap_auto"] = (
            "no sitemap.xml in repo and no scanned URLs — nothing to "
            "generate from; run a scan first")
    else:
        ctx.files[sitemap_path] = sitemap_gen.merge_lastmod(
            existing_sitemap, ctx.scan_urls, ctx.scan_date)


def _derive_scan_urls(tree: list[str], resolved_url: str) -> list[dict]:
    """SEO content fix: proj.scan_urls is never written by any
    scan, so sitemap/llms starved on an empty list. Derive URLs
    from the repo tree's own routes (same extractor the
    orchestrator uses) when no scan exists. Route-bearing files
    only — a tree with no pages derives nothing, and a missing or
    placeholder site URL derives nothing."""
    if not resolved_url or sitemap_gen.is_placeholder_site_url(resolved_url):
        return []
    if not any(p.endswith(".html") or "/page." in p
               or p.startswith("pages/") for p in tree):
        return []
    base = resolved_url.rstrip("/")
    return [{"loc": base + ("" if route == "/" else route)}
            for route in sitemap_gen.extract_routes(tree)]


async def build_kit_files(
    *,
    project: dict,
    requested_items: list[str],
    token: str,
    scan_urls: list[dict],
    site_meta: dict,
    bot_policy: dict,
    options: KitOptions,
    file_tree: list[str] | None = None,
) -> dict:
    """Build the Kit's file set WITHOUT writing anything to GitHub.
    Pure-ish: the only I/O is GitHub reads (fetch_file /
    find_html_entry_path / _fetch_tree for framework detection).
    Returns files/conflicts/applied/framework info for both the live
    run and dry_run. `to_apply` is the implemented set; advisory
    items are reported, never written — except answer_blocks, which
    P0-3 promotes from advisory to auto (see below)."""
    tree, framework, unknown_fallback, plan, site_name, resolved_url = (
        await _resolve_tree_and_framework(
            project, requested_items, token, site_meta, options, file_tree))
    schema, faqs, answers_result = _resolve_site_and_answers(
        site_name, resolved_url, site_meta, options, requested_items)
    if not scan_urls:
        scan_urls = _derive_scan_urls(tree, resolved_url)
    ctx = _BuildCtx(
        project=project, requested_items=requested_items, token=token,
        scan_urls=scan_urls, site_meta=site_meta, bot_policy=bot_policy,
        options=options, tree=tree,
        to_apply=sorted(set(requested_items) & IMPLEMENTED_AUTO_ITEMS),
        advisory_skipped=sorted(set(requested_items) & ADVISORY_ITEMS),
        framework=framework, unknown_fallback=unknown_fallback, plan=plan,
        site_name=site_name, resolved_url=resolved_url, schema=schema,
        faqs=faqs, answers_result=answers_result,
        scan_date=time.strftime("%Y-%m-%d", time.gmtime()),
        notes=list(plan["notes"]),
    )
    await _build_robots(ctx)
    await _resolve_html_entry(ctx)
    await _build_structured_data(ctx)
    await _build_sitemap(ctx)
    await _build_preferred_sources(ctx)
    await _build_llms(ctx)
    await _build_answer_blocks(ctx)
    await _build_meta(ctx)
    await _build_alts(ctx)
    html_needed = bool(
        {"structured_data", "preferred_sources", "answer_blocks"} & set(ctx.to_apply)
    ) and plan["html_inject"]
    applied_names = sorted(set(ctx.to_apply) - set(ctx.conflicts.keys()))
    return {
        "files": ctx.files, "conflicts": ctx.conflicts, "applied": applied_names,
        "advisory_skipped": ctx.advisory_skipped,
        "framework": framework, "unknown_fallback": unknown_fallback,
        "framework_notes": ctx.notes, "csr_warning": plan["csr_warning"],
        "pr_body_extra": plan["pr_body_extra"],
        "html_path": ctx.html_path if html_needed else None,
        "answers": answers_result,
    }
