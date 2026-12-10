"""
test_iter212b_verify_pat_endpoint.py

Contract for POST /api/aurem-dev/cto/projects/verify-pat after the
2026-06 PAT removal (rewritten, not deleted — the endpoint is kept as an
honest rejection for stale callers):
  • PAT validation is permanently retired: every body → HTTP-200-shaped
    {"ok": False, "error": "pat_not_supported"} pointing at the GitHub App.
  • Auth is still required (current_dev runs first; its HTTPException
    propagates).
  • It must NEVER contact GitHub and NEVER echo the submitted token.
  • Any legacy body shape (repo / github_url / pat, or none) is accepted
    so a stale caller sees the rejection, not a 422.
The old per-status mapping (bad_format, invalid_token, missing_scope,
repo_not_found, network_error) no longer exists and is asserted ABSENT.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

_PAT = "ghp_abc12345678901234567890"
_LEGACY_BODIES = [
    {"repo": "badformat", "pat": "ghp_abc12345"},
    {"repo": "octocat/Hello-World", "pat": "not_a_token"},
    {"repo": "octocat/Hello-World", "pat": _PAT},
    {"github_url": "https://github.com/octocat/Hello-World", "pat": _PAT},
    {"repo": "", "pat": ""},
    {"repo": "octocat/Hellö-Wörld-日本", "pat": _PAT},
    {"pat": "x" * 5000},
    {},
]
_RETIRED_ERRORS = {"bad_repo", "bad_format", "invalid_token",
                   "missing_scope", "repo_not_found", "network_error"}


class _NoNetwork:
    """httpx.AsyncClient stand-in that fails the test if GitHub is called."""
    def __init__(self, *a, **k):
        raise AssertionError("verify-pat must not open an HTTP client")


async def _call(body: dict, user=None):
    from routers.cto_projects import VerifyPatBody, verify_pat
    with patch("routers.cto_projects.current_dev",
               new=AsyncMock(return_value=user or {"user_id": "u1"})), \
         patch("httpx.AsyncClient", _NoNetwork):
        return await verify_pat(VerifyPatBody(**body), authorization="Bearer x")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", _LEGACY_BODIES)
async def test_verify_pat_rejects_every_legacy_body_as_not_supported(body):
    out = await _call(body)
    assert out["ok"] is False
    assert out["error"] == "pat_not_supported"
    assert "GitHub App" in out["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", _LEGACY_BODIES)
async def test_verify_pat_never_returns_a_retired_error_code(body):
    out = await _call(body)
    assert out["error"] not in _RETIRED_ERRORS


@pytest.mark.asyncio
async def test_verify_pat_never_echoes_the_submitted_token():
    out = await _call({"repo": "octocat/Hello-World", "pat": _PAT})
    assert _PAT not in json.dumps(out)
    assert "ghp_" not in json.dumps(out)


@pytest.mark.asyncio
async def test_verify_pat_requires_auth_and_propagates_401():
    from fastapi import HTTPException

    from routers.cto_projects import VerifyPatBody, verify_pat
    with patch("routers.cto_projects.current_dev",
               new=AsyncMock(side_effect=HTTPException(401, "no auth"))), \
            pytest.raises(HTTPException) as ei:
        await verify_pat(VerifyPatBody(pat=_PAT), authorization=None)
    assert ei.value.status_code == 401


@pytest.mark.asyncio
async def test_verify_pat_checks_auth_before_anything_else():
    from routers.cto_projects import VerifyPatBody, verify_pat
    auth = AsyncMock(return_value={"user_id": "u1"})
    with patch("routers.cto_projects.current_dev", new=auth):
        await verify_pat(VerifyPatBody(), authorization="Bearer x")
    auth.assert_awaited_once_with("Bearer x")


@pytest.mark.asyncio
async def test_verify_pat_is_stateless_no_db_access():
    # Rejection must not touch Mongo: patch require_db to explode.
    with patch("routers.cto_projects.require_db",
               side_effect=AssertionError("db touched"), create=True):
        out = await _call({"repo": "octocat/Hello-World", "pat": _PAT})
    assert out["error"] == "pat_not_supported"


@pytest.mark.asyncio
async def test_verify_pat_mongo_operator_in_fields_is_inert():
    from pydantic import ValidationError

    from routers.cto_projects import VerifyPatBody
    with pytest.raises(ValidationError):
        VerifyPatBody(repo={"$ne": None}, pat={"$gt": ""})


# ── Frontend wiring lock-in ───────────────────────────────────────

PROJECTS_JSX = Path("/app/frontend/src/pages/Projects.jsx").read_text(encoding="utf-8")


def test_frontend_has_debounced_verification_effect():
    """useEffect debounces by 800ms and POSTs to /cto/projects/verify-pat."""
    assert "setTimeout" in PROJECTS_JSX
    assert "800" in PROJECTS_JSX
    assert "/cto/projects/verify-pat" in PROJECTS_JSX


def test_frontend_renders_three_status_pills():
    """Loading / OK / Error pills, each with a dedicated data-testid."""
    for tid in (
        "proj-pat-verify-loading",
        "proj-pat-verify-ok",
        "proj-pat-verify-error",
    ):
        assert f'data-testid="{tid}"' in PROJECTS_JSX, f"missing pill {tid}"


def test_connect_button_gated_on_verified_pat():
    """The Connect button must be disabled until patCheck.status === 'ok'.

    Iter 212d note: the gate now uses `effectiveRepo` (manual text
    input OR OAuth picker) instead of `selectedRepo` alone."""
    assert 'patCheck.status !== "ok"' in PROJECTS_JSX
    assert "disabled={!effectiveRepo || patCheck.status !== \"ok\" || busy}" in PROJECTS_JSX


def test_robot_guide_stagec_only_after_verification():
    """Stage-C copy ('Token verified ✓') must be gated on patCheck.status === 'ok'."""
    assert 'patCheck.status === "ok"' in PROJECTS_JSX
    assert "Token verified" in PROJECTS_JSX


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
