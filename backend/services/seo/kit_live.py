"""
services/seo/kit_live.py — Visibility Kit 2.0: live proof (split from kit_engine.py).

P0-1: is a Visibility Kit file actually live on the project's site?
verify_kit_live() fetches the live URL (HTML first, then
/robots.txt, then /llms.txt) and looks for an AUREM marker. 200 +
marker = live. probe_citation_live() is the catalog item
`citation_probe`: same check, honest scope — it verifies the live
site serves Kit content; it does NOT query any AI answer engine and
a pass must never be presented as "an AI cited you".
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

import httpx

from services.seo import llms_txt as llms_gen
from services.seo import preferred_sources as badge_gen
from services.seo import robots_txt as robots_gen
from services.seo import schema_markup as schema_gen

logger = logging.getLogger(__name__)


def _live_url_of(project: dict) -> str | None:
    """Best live URL we know for a project, or None."""
    site_meta = project.get("site_meta") or {}
    domain = site_meta.get("domain")
    if domain and not str(domain).startswith("http"):
        domain = "https://" + str(domain).strip("/")
    return (
        project.get("live_url")
        or project.get("preview_url")
        or domain
        or None
    )


async def _default_http_get(url: str) -> tuple[int | None, str]:
    """Fetch a URL; return (status_code, body text). Never raises —
    a failed fetch is (None, ""), so a down site reads as "not live"
    instead of crashing the gate."""
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            r = await client.get(url, headers={"User-Agent": "aurem-kit-live-check"})
            return r.status_code, r.text or ""
    except Exception as e:                                    # noqa: BLE001
        logger.debug("verify_kit_live fetch failed for %s: %r", url, e)
        return None, ""


async def verify_kit_live(
    project: dict,
    http_get: Optional[Callable[[str], Any]] = None,
) -> dict:
    """P0-1 / B4: is a Visibility Kit file actually live on the site?

    Fetches the live URL (HTML first, then /robots.txt, then
    /llms.txt) and looks for an AUREM marker in each — the schema
    managed-block marker, the Preferred Sources marker, the robots
    managed-block marker, or the llms.txt marker. 200 + marker = live.
    Stops at the first marker hit; a site with no live URL is not
    live by definition (no URL to check).
    """
    get = http_get or _default_http_get
    live_url = _live_url_of(project)
    if not live_url:
        return {"live": False, "marker_found": None, "checked": [],
                "status_code": None, "live_url": None}
    base = str(live_url).rstrip("/")
    checked: list[str] = []
    candidates = [
        (base, (schema_gen._START, badge_gen._START)),
        (base + "/robots.txt", (robots_gen._START,)),
        (base + "/llms.txt", (llms_gen._MARKER,)),
    ]
    for url, markers in candidates:
        checked.append(url)
        status, body = await get(url)
        if status != 200:
            continue
        for marker in markers:
            if marker in (body or ""):
                return {"live": True, "marker_found": marker,
                        "checked": checked, "status_code": status,
                        "live_url": live_url}
    return {"live": False, "marker_found": None, "checked": checked,
            "status_code": None, "live_url": live_url}


async def probe_citation_live(
    project: dict,
    http_get: Optional[Callable[[str], Any]] = None,
) -> dict:
    """Citation probe (catalog item `citation_probe`): is the content
    a citation engine would read actually served live?

    Honest scope: there is no API that reports "an AI cited this
    site". The probe checks the observable precondition — the live
    site serves the Kit's answer section (or any Kit marker) at its
    live URL. Mock the http_get transport in tests; never present a
    probe pass as "an AI cited you".
    """
    proof = await verify_kit_live(project, http_get=http_get)
    return {
        "ok": bool(proof["live"]),
        "live": bool(proof["live"]),
        "marker_found": proof["marker_found"],
        "checked": proof["checked"],
        "live_url": proof["live_url"],
        "note": "Probe checks the live site serves Kit content; it does "
                "not query any AI answer engine.",
    }
