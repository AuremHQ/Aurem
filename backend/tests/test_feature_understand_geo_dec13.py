"""Feature-understand workflow + GEO llms-full completion (2026-12-13).

Feature-understand: understand a feature from evidence (what it does,
how it works, proof), then build OUR OWN version — never copy. The
analyzer is deterministic (0 LLM tokens): every claim it returns is
backed by a short capped quote + source ref, and with no evidence it
says so instead of inventing.

GEO: llms-full.txt must carry real page content (title / description /
excerpt supplied by the scan or site facts), not a bare URL list.
"""
from services.feature_understand import analyze_feature
from services.seo.llms_txt import apply_llms_files, render_llms_full_txt

SOURCES = [
    {
        "kind": "docs",
        "title": "Acme Export docs",
        "url": "https://acme.test/docs/export",
        "content": (
            "Acme Export lets a user download a full project backup as "
            "one zip file. The user clicks Export, the server collects "
            "every file, compresses the bundle, and emails a download "
            "link that expires in 24 hours. Exports finish in under "
            "30 seconds for projects up to 500 MB. "
            "The export API requires an admin role and returns HTTP 403 "
            "for other roles."
        ),
    },
    {
        "kind": "changelog",
        "title": "Acme changelog",
        "url": "https://acme.test/changelog",
        "content": (
            "Version 2.1 added scheduled weekly exports. "
            "The code is proprietary and all rights reserved."
        ),
    },
]


def test_what_how_proof_from_evidence():
    r = analyze_feature("Project export", SOURCES)
    assert r["status"] == "ok"
    assert r["what_it_does"], "expected evidence-backed what-it-does claims"
    assert r["how_it_works"], "expected evidence-backed how-it-works claims"
    for claim in r["what_it_does"] + r["how_it_works"]:
        assert claim["evidence"]["source_url"].startswith("https://acme.test/")
        assert claim["evidence"]["quote"]
        # Never copy: quotes are capped short excerpts.
        assert len(claim["evidence"]["quote"].split()) <= 25
    # Numbers in evidence surface as proof points.
    proof_text = " ".join(p["quote"] for p in r["proof"])
    assert "24 hours" in proof_text or "30 seconds" in proof_text


def test_no_evidence_no_invention():
    r = analyze_feature("Mystery feature", [])
    assert r["status"] == "insufficient_evidence"
    assert r["what_it_does"] == []
    assert r["how_it_works"] == []
    assert r["unknowns"], "must name what is unknown, not guess"


def test_own_version_plan_is_clean_room():
    r = analyze_feature("Project export", SOURCES)
    plan = " ".join(r["own_version_plan"]).lower()
    assert "own" in plan
    assert "test" in plan
    # Proprietary source must be flagged do-not-copy.
    assert any("proprietary" in d.lower() or "do not copy" in d.lower()
               for d in r["do_not_copy"])
    # Markdown brief is usable as a build task prompt.
    assert "Project export" in r["brief_markdown"]
    assert "What it does" in r["brief_markdown"]
    assert "How it works" in r["brief_markdown"]


def test_long_source_quote_is_capped_not_copied():
    long_sentence = " ".join(["word"] * 200) + " lets users export data."
    r = analyze_feature("X", [{"kind": "docs", "title": "t",
                               "url": "https://x.test",
                               "content": long_sentence}])
    for claim in r["what_it_does"] + r["how_it_works"]:
        assert len(claim["evidence"]["quote"].split()) <= 25


def test_llms_full_carries_real_page_content():
    urls = [
        {"loc": "https://acme.test/", "title": "Acme home",
         "description": "Handmade leather wallets in 12 colours.",
         "excerpt": "Acme sells handmade leather wallets and ships "
                    "to 40 countries within 5 business days."},
        {"loc": "https://acme.test/pricing"},
    ]
    out = render_llms_full_txt("Acme", "https://acme.test", urls)
    assert "Acme home" in out
    assert "Handmade leather wallets in 12 colours." in out
    assert "ships to 40 countries" in out
    # Page with no supplied content: URL only, nothing invented.
    assert "https://acme.test/pricing" in out


def test_router_analyze_wired_and_authenticated():
    import asyncio
    from unittest.mock import AsyncMock, patch

    from routers.feature_understand import FeatureUnderstandBody, analyze

    body = FeatureUnderstandBody(name="Project export", sources=SOURCES)
    with patch("routers.feature_understand.current_dev",
               new=AsyncMock(return_value={"user_id": "u1"})) as auth:
        out = asyncio.run(analyze(body, authorization="Bearer x"))
    auth.assert_awaited_once()
    assert out["ok"] is True
    assert out["status"] == "ok"
    assert out["brief_markdown"]


def test_apply_llms_files_includes_site_facts_in_full():
    _txt, full, conflict = apply_llms_files(
        None, "Acme", "https://acme.test",
        [{"loc": "https://acme.test/"}],
        site_facts={"description": "Handmade leather wallets.",
                    "pricing": "Wallets from $49."})
    assert conflict is False
    assert "Handmade leather wallets." in full
    assert "Wallets from $49." in full
