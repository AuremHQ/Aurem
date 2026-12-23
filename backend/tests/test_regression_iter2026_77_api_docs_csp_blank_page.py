"""tests/test_regression_iter2026_77_api_docs_csp_blank_page.py

2026-12-23 — API docs are no longer public (owner decision). Swagger
UI (/api/docs), ReDoc (/api/redoc) and the raw OpenAPI schema
(/api/openapi.json + the static /openapi.json) exposed every internal
route to anyone on the internet. All are disabled/removed, and the
cdn.jsdelivr.net CSP allowance those pages needed is gone with them.

This file previously locked in the opposite (docs reachable + CDN
allowed). It now locks in the closed state so the docs cannot quietly
come back.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]


async def _get(path: str):
    from main import app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.get(path)


class TestApiDocsAreNotPublic:
    async def test_swagger_ui_is_gone(self):
        resp = await _get("/api/docs")
        assert resp.status_code == 404

    async def test_redoc_is_gone(self):
        resp = await _get("/api/redoc")
        assert resp.status_code == 404

    async def test_openapi_schema_is_gone(self):
        resp = await _get("/api/openapi.json")
        assert resp.status_code == 404

    def test_static_openapi_file_is_gone(self):
        assert not (ROOT / "frontend" / "public" / "openapi.json").exists()

    async def test_no_route_allows_the_swagger_cdn_in_csp(self):
        for path in ("/api/docs", "/api/redoc", "/api/openapi.json", "/api/health"):
            resp = await _get(path)
            csp = resp.headers.get("content-security-policy", "")
            assert "cdn.jsdelivr.net" not in csp, path

    async def test_security_headers_still_present(self):
        resp = await _get("/api/docs")
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
