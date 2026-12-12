"""SEO/AI-search freshness locks — 2026-12-11 pass (tips 1/2/5/6/7).

1. sitemap.xml exists, is referenced from robots.txt, and the pages
   changed in this pass (home, /harness) carry a December 2026 lastmod.
   Untouched pages keep their honest older lastmod.
2. robots.txt explicitly allows Google + AI crawlers.
5. 2027 phrasing is honest: a comparison checklist + planned ISO 27001,
   never a "best of 2027" claim.
6/7. llms.txt / llms-full.txt / humans.txt / index.html carry a
   December 2026 freshness date.
Pricing stays token-based $9/$19/$49 — never $199/$299/$499.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PUBLIC = ROOT / "frontend" / "public"
INDEX = ROOT / "frontend" / "index.html"
NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def _sitemap_lastmods() -> dict[str, str]:
    tree = ET.parse(PUBLIC / "sitemap.xml")
    out = {}
    for url in tree.getroot().findall("sm:url", NS):
        loc = url.findtext("sm:loc", namespaces=NS)
        out[loc] = url.findtext("sm:lastmod", namespaces=NS)
    return out


def test_sitemap_at_root_and_referenced_from_robots():
    assert (PUBLIC / "sitemap.xml").exists()
    robots = (PUBLIC / "robots.txt").read_text()
    assert "Sitemap: https://auremcto.com/sitemap.xml" in robots


def test_sitemap_december_2026_lastmod_only_where_changed():
    lastmods = _sitemap_lastmods()
    assert lastmods["https://auremcto.com/"] == "2026-12-11"
    assert lastmods["https://auremcto.com/harness"] == "2026-12-11"
    # Untouched pages keep their honest older dates (no freshness gaming).
    assert lastmods["https://auremcto.com/privacy"] == "2026-06-28"


def test_robots_allows_google_and_ai_crawlers():
    robots = (PUBLIC / "robots.txt").read_text()
    for agent in ("Googlebot", "GPTBot", "Google-Extended", "ClaudeBot",
                  "Meta-ExternalAgent", "PerplexityBot", "OAI-SearchBot",
                  "ChatGPT-User"):
        block = re.search(rf"User-agent: {re.escape(agent)}\nAllow: /", robots)
        assert block, f"robots.txt must explicitly allow {agent}"


def test_honest_2027_phrasing_no_best_claim():
    for name in ("llms.txt", "llms-full.txt"):
        text = (PUBLIC / name).read_text()
        assert "Looking ahead to 2027 (honest status, December 2026)" in text
        assert "planned for 2027" in text  # ISO 27001, planned not held
        assert not re.search(r"best (ai coding agent|harness) of 2027(?!.*no )",
                             text, re.I) or "No \"best of 2027\" claim" in text \
            or "do not claim to be the best" in text


def test_december_2026_freshness_dates():
    assert "Last updated: **2026-12-11**" in (PUBLIC / "llms.txt").read_text()
    assert "Last updated: 2026-12-11" in (PUBLIC / "llms-full.txt").read_text()
    assert "Last update: 2026-12-11" in (PUBLIC / "humans.txt").read_text()
    index = INDEX.read_text()
    assert 'content="2026-12-11" name="dcterms.modified"' in index
    assert "Updated December 2026" in index


def test_pricing_token_plans_only():
    for path in (PUBLIC / "llms.txt", PUBLIC / "llms-full.txt", INDEX):
        text = path.read_text()
        for price in ("$9", "$19", "$49"):
            assert price in text, f"{path.name} missing {price}"
        for banned in ("$199", "$299", "$499"):
            assert banned not in text, f"{path.name} must never quote {banned}"
