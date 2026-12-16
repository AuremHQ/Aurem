"""
tests/test_kit_seo_aeo_completion_dec12.py — Visibility Kit next batch.

Item 2 (SEO content fix): scan_urls derived from the repo tree when
the project scan is empty, per-URL sitemap lastmod preserved (no
dishonest freshness stamp on untouched pages), schema populated
from site_meta facts (description/logo/sameAs) instead of hollow
name+url only.
Item 3 (AEO completion): HowTo JSON-LD from supplied steps only,
Speakable pointing at the visible #ai-answers section, and
People-Also-Ask style question mining backed only by supplied
facts (description / pricing / how-to steps) — never invented.
"""
import json
import re
from unittest.mock import AsyncMock, patch

import pytest

from services.seo import schema_markup as schema_gen
from services.seo import sitemap as sitemap_gen
from services.seo.answer_blocks import build_answer_blocks, mine_paa_questions
from services.seo.kit_engine import KitOptions, build_kit_files

PROJECT = {
    "project_id": "p1", "user_id": "u1",
    "github_owner": "o", "github_repo": "r", "branch": "main",
    "name": "Acme", "preview_url": "https://acme.test",
}
GOOD_ANSWER = (
    "Acme sells handmade leather wallets in 12 colours, ships to 40 "
    "countries within 5 business days, and offers free returns for 30 "
    "days after delivery, with each wallet carrying a 2 year warranty "
    "against stitching faults and hardware defects, starting today."
)
HOWTO_STEPS = [
    "Pick 1 of the 12 wallet colours on the product page",
    "Add the wallet to your cart and check out in 3 steps",
    "Your order ships within 5 business days to 40 countries",
    "Track delivery and use the 30 day free return window if needed",
]


def _json_ld_blocks(html):
    return [json.loads(m) for m in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]


# --- Item 2a: per-URL lastmod preserved ----------------------------

def test_sitemap_merge_preserves_existing_per_url_lastmod():
    existing = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        '  <url><loc>https://acme.test/old</loc>'
        '<lastmod>2026-08-01</lastmod></url>\n'
        '  <url><loc>https://acme.test/no-date</loc></url>\n'
        "</urlset>\n"
    )
    out = sitemap_gen.merge_lastmod(
        existing, [{"loc": "https://acme.test/new"}], "2026-12-12")
    entries = dict(re.findall(
        r"<loc>(.*?)</loc>\s*<lastmod>(.*?)</lastmod>", out))
    # Untouched page keeps its real date — no fake freshness.
    assert entries["https://acme.test/old"] == "2026-08-01"
    # Newly scanned URL and previously dateless URL get scan date.
    assert entries["https://acme.test/new"] == "2026-12-12"
    assert entries["https://acme.test/no-date"] == "2026-12-12"


# --- Item 2b: scan_urls derived from repo tree ---------------------

@pytest.mark.asyncio
async def test_scan_urls_derived_from_tree_when_scan_empty():
    async def _fetch(owner, repo, path, ref, token):
        return None
    with patch("services.seo.kit_engine.fetch_file",
               new=AsyncMock(side_effect=_fetch)):
        built = await build_kit_files(
            project=PROJECT, requested_items=["sitemap_auto", "llms_txt"],
            token="tok", scan_urls=[], site_meta={}, bot_policy={},
            options=KitOptions(),
            file_tree=["index.html", "pricing.html", "blog/post.html"])
    sitemap = built["files"]["sitemap.xml"]
    assert "<loc>https://acme.test</loc>" in sitemap
    assert "<loc>https://acme.test/pricing</loc>" in sitemap
    assert "<loc>https://acme.test/blog/post</loc>" in sitemap
    assert "https://acme.test/pricing" in built["files"]["llms.txt"]
    assert "sitemap_auto" in built["applied"]


# --- Item 2c + 3: schema populated, HowTo, Speakable ---------------

@pytest.mark.asyncio
async def test_schema_populated_from_site_meta_and_aeo_blocks():
    html = "<html><head><title>Acme</title></head><body><p>x</p></body></html>"

    async def _fetch(owner, repo, path, ref, token):
        return html if path == "index.html" else None

    site_meta = {
        "domain": "acme.test",
        "description": GOOD_ANSWER,
        "logo_url": "https://acme.test/logo.png",
        "sameAs": ["https://www.linkedin.com/company/acme"],
        "faqs": [{"question": "What does Acme sell?", "answer": GOOD_ANSWER}],
        "howto": {"name": "How to order an Acme wallet", "steps": HOWTO_STEPS},
    }
    with patch("services.seo.kit_engine.fetch_file",
               new=AsyncMock(side_effect=_fetch)):
        built = await build_kit_files(
            project=PROJECT,
            requested_items=["structured_data", "answer_blocks"],
            token="tok", scan_urls=[{"loc": "https://acme.test/"}],
            site_meta=site_meta, bot_policy={}, options=KitOptions(),
            file_tree=["index.html"])
    blocks = _json_ld_blocks(built["files"]["index.html"])
    by_type = {b["@type"]: b for b in blocks}
    assert by_type["Organization"]["description"] == GOOD_ANSWER
    assert by_type["Organization"]["logo"] == "https://acme.test/logo.png"
    assert by_type["Organization"]["sameAs"] == [
        "https://www.linkedin.com/company/acme"]
    howto = by_type["HowTo"]
    assert howto["name"] == "How to order an Acme wallet"
    assert [s["position"] for s in howto["step"]] == [1, 2, 3, 4]
    assert howto["step"][0]["text"] == HOWTO_STEPS[0]
    webpage = by_type["WebPage"]
    assert webpage["speakable"]["@type"] == "SpeakableSpecification"
    assert webpage["speakable"]["cssSelector"] == ["#ai-answers"]
    # Speakable target really exists in the visible page.
    assert '<section id="ai-answers">' in built["files"]["index.html"]


def test_howto_omitted_without_supplied_steps():
    out = schema_gen.render_json_ld({"name": "X", "url": "https://x.com"})
    assert "HowTo" not in out
    assert "SpeakableSpecification" not in out
    out2 = schema_gen.render_json_ld({
        "name": "X", "url": "https://x.com",
        "howto": {"name": "Empty", "steps": ["", "  "]},
    })
    assert "HowTo" not in out2


# --- Item 3: PAA mining from supplied facts only -------------------

def test_paa_mining_only_fact_backed_questions():
    mined = mine_paa_questions(
        "Acme", description=GOOD_ANSWER,
        pricing_note="Wallets start at 49 dollars with 30 day returns "
                     "and a 2 year warranty on every one of the 12 colours, "
                     "shipping to 40 countries in 5 business days flat.",
        howto={"steps": HOWTO_STEPS})
    questions = [m["question"] for m in mined]
    assert questions == [
        "What is Acme?", "How much does Acme cost?",
        "How does Acme work?"]
    # No facts -> no mined questions, nothing invented.
    assert mine_paa_questions("Acme") == []


def test_answer_blocks_mines_missing_paa_beside_source_faqs():
    result = build_answer_blocks(
        site_name="Acme", site_url="https://acme.test",
        description=GOOD_ANSWER,
        faqs=[{"question": "What does Acme sell?", "answer": GOOD_ANSWER}])
    questions = [f["question"] for f in result["faqs_used"]]
    assert "What does Acme sell?" in questions
    assert "What is Acme?" in questions  # mined, fact-backed
    # Dedupe: a source FAQ that already asks the mined question
    # is not duplicated.
    result2 = build_answer_blocks(
        site_name="Acme", description=GOOD_ANSWER,
        faqs=[{"question": "What is Acme?", "answer": GOOD_ANSWER}])
    assert [f["question"] for f in result2["faqs_used"]] == ["What is Acme?"]
