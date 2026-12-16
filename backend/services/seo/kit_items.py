"""
services/seo/kit_items.py — Visibility Kit 2.0: item builders (split from kit_engine.py).

The per-item build steps build_kit_files() runs: Preferred Sources,
llms.txt, answer blocks, and the opt-in orchestrator extras (meta
tags, image alts). Each builder checks its own item, writes into
ctx.files or records a ctx.conflicts entry, and never writes to
GitHub. GitHub reads go through the services.seo.kit_engine facade
namespace at call time, as in kit_build.py.
"""
from __future__ import annotations

import services.seo.kit_engine as _facade
from services.seo import llms_txt as llms_gen
from services.seo import preferred_sources as badge_gen
from services.seo.image_alts import patch_image_alts
from services.seo.kit_plan import _BuildCtx, _domain_from_url
from services.seo.meta_tags import patch_meta_tags


async def _build_preferred_sources(ctx: _BuildCtx) -> None:
    if "preferred_sources" not in ctx.to_apply:
        return
    if not ctx.plan["html_inject"]:
        ctx.conflicts["preferred_sources"] = (
            f"framework {ctx.framework}: no HTML entry file to inject into — "
            "see the PR-body snippet instead")
        return
    existing_html_ps = ctx.files.get(ctx.html_path) or ctx.html_probe
    domain = ctx.site_meta.get("domain") or _domain_from_url(ctx.resolved_url)
    if existing_html_ps is None:
        ctx.conflicts["preferred_sources"] = f"{ctx.html_path} not found in this repo"
    elif not domain:
        ctx.conflicts["preferred_sources"] = (
            "no site URL/domain on file — cannot build the deeplink")
    elif badge_gen._START not in existing_html_ps \
            and "</body>" not in existing_html_ps and not ctx.options.force:
        ctx.conflicts["preferred_sources"] = (
            f"{ctx.html_path} has no </body> to inject into")
    else:
        ctx.files[ctx.html_path] = badge_gen.apply_managed_block(
            existing_html_ps, domain, ctx.site_name)


async def _build_llms(ctx: _BuildCtx) -> None:
    if "llms_txt" not in ctx.to_apply:
        return
    existing_llms = await _facade.fetch_file(
        ctx.owner, ctx.repo, "llms.txt", ctx.base_branch, ctx.token)
    # GEO: llms-full carries supplied site facts (real description /
    # pricing note), never invented copy.
    site_facts = {
        "description": ctx.options.description
        or ctx.site_meta.get("description") or "",
        "pricing": ctx.site_meta.get("pricing_note") or "",
    }
    llms_content, llms_full_content, conflict = llms_gen.apply_llms_files(
        existing_llms, ctx.site_name, ctx.resolved_url, ctx.scan_urls,
        site_facts=site_facts)
    if conflict and not ctx.options.force:
        ctx.conflicts["llms_txt"] = "llms.txt already exists without an AUREM marker"
    else:
        ctx.files["llms.txt"] = llms_content
        ctx.files["llms-full.txt"] = llms_full_content


async def _build_answer_blocks(ctx: _BuildCtx) -> None:
    """P0-3: answer_blocks (promoted advisory -> auto). Uses the
    precomputed answers_result so the visible section and the
    JSON-LD FAQPage can never disagree (see _resolve_site_and_answers)."""
    if "answer_blocks" not in ctx.to_apply:
        return
    answers_result = ctx.answers_result
    if answers_result["faqs_used"]:
        ctx.files["visibility/answers.md"] = answers_result["markdown"]
        if ctx.plan["html_inject"] and ctx.html_probe is not None:
            existing_html_ab = ctx.files.get(ctx.html_path) or ctx.html_probe
            from services.seo.answer_blocks import apply_managed_block as _ab_block
            ctx.files[ctx.html_path] = _ab_block(existing_html_ab, answers_result["html"])
        elif ctx.plan["html_inject"]:
            ctx.notes.append(
                "answer_blocks: answers.md shipped standalone — no HTML "
                "entry file found to inject the <section> into.")
        else:
            ctx.notes.append(
                f"answer_blocks: answers.md shipped standalone — framework "
                f"{ctx.framework} has no HTML inject; see the PR body.")
        if answers_result["skipped"]:
            ctx.notes.append(
                "answer_blocks skipped "
                f"{len(answers_result['skipped'])} question(s) with no "
                "real number or source fact — nothing invented.")
    else:
        ctx.conflicts["answer_blocks"] = (
            "no usable FAQs: no source FAQs and nothing in the "
            "description/pricing carries a real number to quote")


async def _build_meta(ctx: _BuildCtx) -> None:
    """Optional orchestrator extra (entry file only, opt-in)."""
    if not (ctx.options.include_meta
            and (ctx.options.title or ctx.options.description)
            and ctx.html_probe is not None and ctx.plan["html_inject"]):
        return
    current = ctx.files.get(ctx.html_path) or ctx.html_probe
    p = patch_meta_tags(
        path=ctx.html_path, html=current, title=ctx.options.title,
        description=ctx.options.description, og_image=ctx.options.og_image,
        url=ctx.resolved_url)
    if p:
        ctx.files[ctx.html_path] = p["after"]


async def _build_alts(ctx: _BuildCtx) -> None:
    """Optional orchestrator extra (entry file only, opt-in). With no
    alt_provider the Kit skips alts and says so, instead of shipping
    the forbidden filename-derived fallback (B13)."""
    if not (ctx.options.include_alts and ctx.html_probe is not None
            and ctx.plan["html_inject"]):
        return
    if ctx.options.alt_provider is None:
        ctx.notes.append(
            "image alt: skipped — no alt_provider supplied, and the "
            "Kit never auto-fills alt text from filenames (the "
            "orchestrator's LLM-failure fallback does exactly that).")
        return
    current = ctx.files.get(ctx.html_path) or ctx.html_probe
    p = await patch_image_alts(
        path=ctx.html_path, html=current,
        page_context=ctx.options.description, alt_provider=ctx.options.alt_provider)
    if p:
        ctx.files[ctx.html_path] = p["after"]


