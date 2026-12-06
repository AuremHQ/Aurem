"""Read-only live smoke check against the REAL Aurem Deploy API.

Runs only where AUREM_DEPLOY_API_KEY is set (the VPS or a shell with the key) and the
deployer answers /health. It calls GET /health and GET /projects, nothing else: no project is
created and no deploy is started. The key is read from the environment and never printed.
"""
from __future__ import annotations

import os

import pytest

from services import aurem_deploy_client as client

pytestmark = pytest.mark.skipif(
    not os.environ.get("AUREM_DEPLOY_API_KEY", "").strip(),
    reason="AUREM_DEPLOY_API_KEY is not set: no live deployer to check",
)


async def test_live_deployer_health_is_ok():
    if not await client.health():
        pytest.skip("deployer not reachable from this machine")
    assert await client.health() is True


async def test_live_deployer_lists_projects_read_only():
    if not await client.health():
        pytest.skip("deployer not reachable from this machine")
    rows = await client.list_projects()
    assert isinstance(rows, list)
    for row in rows:
        assert isinstance(row.get("id"), str) and row["id"]
