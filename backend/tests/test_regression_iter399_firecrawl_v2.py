"""
tests/test_regression_iter399_firecrawl_v2.py — Firecrawl v1 → v2 migration
(2026-12-10): Firecrawl shuts down the v1 API; ORA must call /v2.

Locks in, with mocked transport (same FakeClient/FakeBreaker pattern as
test_part89_web_skills.py):
  • FIRECRAWL_BASE is the v2 base URL
  • firecrawl_scrape POSTs /v2/scrape with maxAge == 0 (v2 serves up to
    2-day-old cached pages by default; v1 always fetched fresh)
  • firecrawl_crawl_site kickoff POSTs /v2/crawl with scrapeOptions
    {formats: ["markdown"], maxAge: 0} and polls GET /v2/crawl/{id};
    "scraping" keeps polling, "completed" returns pages
  • a 410 from v2 returns a clean {ok: False, error} (post-cutoff world)
  • the integration-health probe POSTs /v2/scrape with maxAge == 0

Offline only — no live Firecrawl call. Run from backend/:
    ~/workspace/tmp/aurem-ci-fix/venv/bin/python -m pytest tests/test_regression_iter399_firecrawl_v2.py -q
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

_SERVICES_DIR = _BACKEND_DIR / "services"


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, json_raises=False, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self._json_raises = json_raises
        self.text = text
        self.headers = {}

    def json(self):
        if self._json_raises:
            raise json.JSONDecodeError("Expecting value", "<body>", 0)
        return self._json_data


class FakeClient:
    """Routes post/get to per-test handlers: {(method, url_substr): fn}."""

    def __init__(self, handlers):
        self.handlers = handlers
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        for (method, substr), fn in self.handlers.items():
            if method == "POST" and substr in url:
                return await fn(url, kwargs)
        raise AssertionError(f"unexpected POST {url}")

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        for (method, substr), fn in self.handlers.items():
            if method == "GET" and substr in url:
                return await fn(url, kwargs)
        raise AssertionError(f"unexpected GET {url}")


class FakeBreaker:
    def __init__(self):
        self.open = False
        self.failures = []
        self.successes = 0

    def allow(self):
        return not self.open

    def retry_after_s(self):
        return 5.0

    def record_failure(self, reason=""):
        self.failures.append(reason)

    def record_success(self):
        self.successes += 1


@pytest.fixture()
def ws(monkeypatch):
    """Load the REAL web_skills.py with fake transport + breakers."""
    monkeypatch.setenv("TAVILY_API_KEY", "test-tavily-key")
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-firecrawl-key")
    if "services" not in sys.modules:
        pkg = types.ModuleType("services")
        pkg.__path__ = [str(_SERVICES_DIR)]
        sys.modules["services"] = pkg

    handlers: dict = {}
    clients: list[FakeClient] = []

    @asynccontextmanager
    async def _ext_client(dep, timeout=None):
        client = FakeClient(handlers)
        clients.append(client)
        yield client

    http_mod = types.ModuleType("services.http")
    http_mod.ext_client = _ext_client
    monkeypatch.setitem(sys.modules, "services.http", http_mod)

    breakers: dict[str, FakeBreaker] = {}

    def _get_breaker(dep):
        return breakers.setdefault(dep, FakeBreaker())

    guard_mod = types.ModuleType("services.retry_guard")
    guard_mod.get_breaker = _get_breaker
    monkeypatch.setitem(sys.modules, "services.retry_guard", guard_mod)

    spec = importlib.util.spec_from_file_location(
        "services.web_skills", _SERVICES_DIR / "web_skills.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["services.web_skills"] = mod
    spec.loader.exec_module(mod)
    # SSRF guard: allow the test URLs (guard itself not under test).
    monkeypatch.setattr(mod, "is_safe_public_http_url", lambda u: True)
    mod._handlers = handlers  # type: ignore[attr-defined]
    mod._breakers = breakers  # type: ignore[attr-defined]
    mod._clients = clients  # type: ignore[attr-defined]
    return mod


# ── v2 base URL ──────────────────────────────────────────────────────


def test_firecrawl_base_is_v2(ws):
    assert ws.FIRECRAWL_BASE == "https://api.firecrawl.dev/v2", (
        f"FIRECRAWL_BASE must point at the v2 API, got {ws.FIRECRAWL_BASE!r}"
    )


# ── scrape: /v2/scrape + maxAge == 0 ────────────────────────────────


@pytest.mark.asyncio
async def test_scrape_posts_to_v2_with_max_age_zero(ws):
    seen: dict = {}

    async def _scrape(url, kwargs):
        seen["url"] = url
        seen["json"] = kwargs.get("json") or {}
        return FakeResponse(
            200,
            {
                "success": True,
                "data": {
                    "markdown": "# Hello",
                    "metadata": {"title": "Hello"},
                    "links": ["https://example.com/a"],
                },
            },
        )

    ws._handlers[("POST", "v2/scrape")] = _scrape
    res = await ws.firecrawl_scrape({}, {"url": "https://example.com"})
    assert res["ok"] is True
    assert res["markdown"] == "# Hello"
    assert "/v2/scrape" in seen["url"], (
        f"scrape must hit /v2/scrape, hit {seen['url']!r}"
    )
    # v2 caches up to 2 days by default; v1 always fetched fresh.
    assert seen["json"].get("maxAge") == 0, (
        f"scrape payload must send maxAge 0 (fresh fetch), got {seen['json']!r}"
    )


# ── crawl: /v2/crawl kickoff + poll ──────────────────────────────────


@pytest.mark.asyncio
async def test_crawl_kickoff_and_poll_use_v2_with_max_age_zero(ws, monkeypatch):
    seen: dict = {}
    polls = {"n": 0}

    async def _kickoff(url, kwargs):
        seen["url"] = url
        seen["json"] = kwargs.get("json") or {}
        return FakeResponse(200, {"success": True, "id": "job-1"})

    async def _poll(url, kwargs):
        seen.setdefault("poll_urls", []).append(url)
        polls["n"] += 1
        if polls["n"] == 1:
            return FakeResponse(200, {"status": "scraping"})
        return FakeResponse(
            200,
            {
                "status": "completed",
                "data": [
                    {
                        "markdown": "# Page 1",
                        "metadata": {
                            "sourceURL": "https://example.com/1",
                            "title": "Page 1",
                        },
                    }
                ],
            },
        )

    ws._handlers[("POST", "v2/crawl")] = _kickoff
    ws._handlers[("GET", "v2/crawl")] = _poll

    async def _no_sleep(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    res = await ws.firecrawl_crawl_site({}, {"url": "https://example.com"})
    assert res["ok"] is True
    assert res["count"] == 1
    assert res["pages"][0]["title"] == "Page 1"
    assert "/v2/crawl" in seen["url"], (
        f"crawl must kick off at /v2/crawl, hit {seen['url']!r}"
    )
    opts = (seen["json"] or {}).get("scrapeOptions") or {}
    assert opts.get("formats") == ["markdown"]
    assert opts.get("maxAge") == 0, (
        f"crawl scrapeOptions must send maxAge 0 (fresh fetch), got {opts!r}"
    )
    assert polls["n"] == 2, "poll must keep going while status is 'scraping'"
    assert any("/v2/crawl/job-1" in u for u in seen["poll_urls"]), (
        f"poll must GET /v2/crawl/{{id}}, polled {seen['poll_urls']!r}"
    )


# ── 410: clean error, no crash ───────────────────────────────────────


@pytest.mark.asyncio
async def test_scrape_410_returns_clean_error(ws):
    async def _gone(url, kwargs):
        return FakeResponse(410, None, text="Gone")

    # Registered on both versions: on v1 code this locks in the >=400
    # handling; after the migration it proves the post-cutoff 410 path.
    ws._handlers[("POST", "v1/scrape")] = _gone
    ws._handlers[("POST", "v2/scrape")] = _gone
    res = await ws.firecrawl_scrape({}, {"url": "https://example.com"})
    assert res["ok"] is False
    assert "410" in res["error"], f"410 must surface in the error, got {res!r}"


# ── probe: /v2/scrape + maxAge == 0 ──────────────────────────────────


@pytest.mark.asyncio
async def test_probe_posts_to_v2_with_max_age_zero(monkeypatch):
    """The integration-health probe must hit /v2/scrape (fresh, not
    cached) so it tests the live path, not a 2-day-old cache entry."""
    from services import integration_health as ih

    seen: dict = {}

    class _FakeResp:
        status_code = 200
        text = '{"success":true,"data":{"markdown":"# Example"}}'

        def json(self):
            return {"success": True, "data": {"markdown": "# Example"}}

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a, **kw):
            return False

        async def post(self, url, **kwargs):
            seen["url"] = url
            seen["json"] = kwargs.get("json") or {}
            return _FakeResp()

    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-iter399ProbeSecretDoNotLog")
    with patch("httpx.AsyncClient", _FakeClient):
        result = await ih._probe_firecrawl()
    assert result["status"] == "ok", (
        f"probe must report ok on 200 success, got {result!r}"
    )
    assert "/v2/scrape" in seen["url"], (
        f"probe must hit /v2/scrape, hit {seen.get('url')!r}"
    )
    assert seen["json"].get("maxAge") == 0, (
        f"probe payload must send maxAge 0 (fresh fetch), got {seen['json']!r}"
    )
    assert "fc-iter399ProbeSecretDoNotLog" not in repr(result), (
        "probe result must never contain the full API key"
    )
