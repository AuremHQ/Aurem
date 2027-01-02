"""Repository security scans must never silently skip GitHub read failures."""

import base64

import httpx
import pytest

from core.errors import (
    BinaryFileError,
    GitHubFileReadError,
    UnsupportedEncodingError,
)
from services.github_repo_fetch import _fetch_file


async def _fetch_response(status, payload=None):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status, json=payload or {"message": "failure"})
    )
    async with httpx.AsyncClient(transport=transport) as client:
        return await _fetch_file(client, "acme", "widgets", "src/app.py", "token")


@pytest.mark.asyncio
async def test_repo_scan_fetch_treats_only_404_as_missing():
    assert await _fetch_response(404) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503])
async def test_repo_scan_fetch_raises_for_api_and_rate_limit_failures(status):
    with pytest.raises(GitHubFileReadError):
        await _fetch_response(status)


@pytest.mark.asyncio
async def test_repo_scan_fetch_rejects_malformed_base64():
    with pytest.raises(GitHubFileReadError):
        await _fetch_response(200, {"encoding": "base64", "content": "%%%not-base64%%%"})


@pytest.mark.asyncio
async def test_repo_scan_fetch_rejects_binary_source_files():
    payload = base64.b64encode(b"print('ok')" + bytes([0]) + b"binary").decode()
    with pytest.raises(BinaryFileError):
        await _fetch_response(200, {"encoding": "base64", "content": payload})


@pytest.mark.asyncio
async def test_repo_scan_fetch_rejects_unsupported_text_encoding():
    payload = base64.b64encode(b"print('" + bytes([255]) + b"')").decode()
    with pytest.raises(UnsupportedEncodingError):
        await _fetch_response(200, {"encoding": "base64", "content": payload})
