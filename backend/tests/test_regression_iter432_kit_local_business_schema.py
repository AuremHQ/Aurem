"""Iter 432 - Visibility Kit batch 1: LocalBusiness JSON-LD + copy lock.

LocalBusiness is emitted ONLY from facts the site owner supplied (name,
street address, locality, phone). Nothing is invented, and a half-filled
record emits nothing. All owner strings reach the page through the
canonical _json_ld_script escaper (stored-XSS guard).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from services.seo import schema_markup as S

BASE = {"name": "Acme Autobody", "url": "https://acme.example"}
LB = {
    "name": "Acme Autobody",
    "telephone": "+1-555-010-0199",
    "address": {"streetAddress": "1 Main St", "addressLocality": "Toronto",
                "addressRegion": "ON", "postalCode": "M1M 1M1",
                "addressCountry": "CA"},
}


def _blocks(html: str) -> list[dict]:
    out = []
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>',
                         html, re.DOTALL):
        out.append(json.loads(m.group(1)))
    return out


def _types(html):
    return [b["@type"] for b in _blocks(html)]


def test_local_business_emitted_when_owner_supplied_full_record():
    html = S.render_json_ld({**BASE, "local_business": LB})
    assert "LocalBusiness" in _types(html)
    lb = next(b for b in _blocks(html) if b["@type"] == "LocalBusiness")
    assert lb["@id"] == "https://acme.example/#localbusiness"
    assert lb["telephone"] == "+1-555-010-0199"
    assert lb["address"]["@type"] == "PostalAddress"
    assert lb["address"]["addressLocality"] == "Toronto"


def test_no_local_business_without_data():
    assert "LocalBusiness" not in _types(S.render_json_ld(BASE))


@pytest.mark.parametrize("bad", [
    {"name": "X"},                                              # no phone/address
    {**LB, "telephone": ""},                                    # no phone
    {**LB, "address": {"addressLocality": "Toronto"}},          # no street
    {**LB, "address": {"streetAddress": "1 Main St"}},          # no locality
    {**LB, "name": ""},                                         # no name
    "not-a-dict", None, [], 5,
])
def test_half_filled_or_malformed_record_emits_nothing(bad):
    assert "LocalBusiness" not in _types(
        S.render_json_ld({**BASE, "local_business": bad}))


def test_non_string_fields_are_dropped_not_crashing():
    rec = {**LB, "telephone": {"$ne": 1}}
    assert "LocalBusiness" not in _types(
        S.render_json_ld({**BASE, "local_business": rec}))


def test_script_injection_in_owner_strings_cannot_close_the_block():
    evil = {**LB, "name": "</script><script>alert(1)</script>"}
    html = S.render_json_ld({**BASE, "local_business": evil})
    assert "</script><script>alert" not in html
    lb = next(b for b in _blocks(html) if b["@type"] == "LocalBusiness")
    assert lb["name"] == "</script><script>alert(1)</script>"   # decodes intact


def test_oversized_strings_are_capped():
    huge = {**LB, "name": "A" * 5000}
    html = S.render_json_ld({**BASE, "local_business": huge})
    lb = next(b for b in _blocks(html) if b["@type"] == "LocalBusiness")
    assert len(lb["name"]) <= 200


def test_same_as_only_http_urls():
    rec = {**LB, "sameAs": ["https://facebook.com/acme", "javascript:alert(1)", 7]}
    html = S.render_json_ld({**BASE, "local_business": rec})
    lb = next(b for b in _blocks(html) if b["@type"] == "LocalBusiness")
    assert lb["sameAs"] == ["https://facebook.com/acme"]


def test_existing_blocks_unchanged_and_idempotent():
    site = {**BASE, "local_business": LB}
    once = S.apply_managed_block("<head></head>", site)
    twice = S.apply_managed_block(once, site)
    assert once == twice
    assert {"Organization", "WebSite"} <= set(_types(once))


def test_empty_faq_items_are_dropped():
    html = S.render_json_ld({**BASE, "faqs": [
        {"question": "Real?", "answer": "Yes, 40 words."},
        {"question": "", "answer": "orphan"},
        {"question": "No answer", "answer": ""},
    ]})
    faq = next(b for b in _blocks(html) if b["@type"] == "FAQPage")
    assert [q["name"] for q in faq["mainEntity"]] == ["Real?"]


def test_faq_block_omitted_when_every_item_is_empty():
    html = S.render_json_ld({**BASE, "faqs": [{"question": "", "answer": ""}]})
    assert "FAQPage" not in _types(html)


# -- llms.txt copy lock: never claim a Google/ranking benefit ---------------

def test_llms_txt_catalog_copy_says_google_ignores_it():
    src = (Path(__file__).resolve().parents[1]
           / "scripts" / "seed_visibility_items.py").read_text()
    i = src.index('"key": "llms_txt"')
    block = src[i:i + 700]
    assert "Google ignores it" in block
    for banned in ("rank", "boost", "Google Search ranking", "AI Overviews will"):
        assert banned not in block.replace("Google ignores it for Search and AI", "")


# -- re-apply must be byte-idempotent (R6): no newline growth per run ------

def test_schema_reapply_is_byte_idempotent_over_many_runs():
    site = {**BASE, "local_business": LB}
    cur = S.apply_managed_block("<head></head>", site)
    for _ in range(4):
        nxt = S.apply_managed_block(cur, site)
        assert nxt == cur
        cur = nxt


def test_preferred_sources_reapply_is_byte_idempotent():
    from services.seo import preferred_sources as P
    cur = P.apply_managed_block("<html><body>x</body></html>", "a.example", "A")
    for _ in range(4):
        nxt = P.apply_managed_block(cur, "a.example", "A")
        assert nxt == cur
        cur = nxt


def test_answer_blocks_reapply_is_byte_idempotent():
    from services.seo import answer_blocks as A
    section = f"{A._START}\n<section id=\"ai-answers\">x</section>\n{A._END}\n"
    cur = A.apply_managed_block("<html><body>x</body></html>", section)
    for _ in range(4):
        nxt = A.apply_managed_block(cur, section)
        assert nxt == cur
        cur = nxt


def test_reapply_keeps_surrounding_page_content_intact():
    site = {**BASE}
    page = "<head><title>T</title></head>"
    out = S.apply_managed_block(page, site)
    again = S.apply_managed_block(out, site)
    assert "<title>T</title>" in again and again.count("AUREM Visibility Kit") == 2
