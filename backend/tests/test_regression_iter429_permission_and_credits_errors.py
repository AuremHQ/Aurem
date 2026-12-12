"""Iter 429 — two misleading task errors reported live 2026-12-12.

1. "Save to GitHub" -> task failed with "Your session isn't valid or has
   expired. Please sign in again." even right after a fresh sign-in. The
   real error was `[Errno 13] Permission denied: '/tmp/aurem-dev-projects/
   t_...'`. Root cause A: services/error_classifier.py filed Python's
   `PermissionError` (a filesystem error) under "auth". Root cause B: the
   task workspace root was created without checking that the running user
   can write to it.

2. When the user's credits run out the task just "errored". The wallet
   raises HTTPException(402, tokens_exhausted) / InsufficientTokens, which
   the classifier did not know, so it answered "An internal error occurred".
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from fastapi import HTTPException

from services.error_classifier import classify_error


# ── 1A. PermissionError is not an auth problem ───────────────────────

def test_filesystem_permission_error_is_not_reported_as_session_expired():
    exc = PermissionError(13, "Permission denied", "/tmp/aurem-dev-projects/t_x")
    out = classify_error(exc)
    assert out["category"] == "internal"
    assert "sign in" not in out["user_message"].lower()
    assert "session" not in out["user_message"].lower()
    assert "/tmp" not in out["user_message"]  # no path leak to the user


def test_subclass_of_oserror_is_also_not_auth():
    out = classify_error(OSError(13, "Permission denied"))
    assert out["category"] != "auth"


def test_real_auth_failures_still_say_sign_in():
    class JWTError(Exception):
        pass

    assert classify_error(JWTError("bad token"))["category"] == "auth"
    exc = HTTPException(401, detail="nope")
    assert classify_error(exc)["category"] == "auth"


# ── 2. exhausted credits get a clear message ─────────────────────────

def test_wallet_402_is_reported_as_out_of_credits():
    exc = HTTPException(402, detail={"code": "tokens_exhausted", "balance": 0})
    out = classify_error(exc)
    assert out["category"] == "credits"
    assert out["http_status"] == 402
    msg = out["user_message"].lower()
    assert "credit" in msg and "recharge" in msg


def test_insufficient_tokens_exception_is_out_of_credits():
    from services.wallet import InsufficientTokens

    out = classify_error(InsufficientTokens(user_id="u1", needed=500, balance=3))
    assert out["category"] == "credits"
    assert "u1" not in out["user_message"]  # internal ids never shown


def test_provider_side_402_is_not_blamed_on_the_user():
    import httpx

    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    resp = httpx.Response(402, request=req)
    exc = httpx.HTTPStatusError("402", request=req, response=resp)
    out = classify_error(exc)
    assert out["category"] != "credits"


def test_rate_limit_still_quota_not_credits():
    exc = HTTPException(429, detail="slow down")
    assert classify_error(exc)["category"] == "quota"


# ── 1B. workspace root must be writable by the running user ─────────

def test_workspace_falls_back_when_preferred_dir_is_not_writable(tmp_path, monkeypatch):
    from services import workspace_dir

    preferred = tmp_path / "locked"
    preferred.mkdir()
    real_access = os.access
    monkeypatch.setattr(
        workspace_dir.os, "access",
        lambda p, mode: False if str(p) == str(preferred) else real_access(p, mode),
    )
    monkeypatch.setattr(workspace_dir.tempfile, "gettempdir", lambda: str(tmp_path))
    got = workspace_dir.resolve_workspace(preferred)
    assert got != preferred
    assert got.is_dir() and os.access(got, os.W_OK | os.X_OK)
    (got / "t_1").mkdir()  # a task dir can really be created there


def test_workspace_keeps_preferred_dir_when_writable(tmp_path):
    from services import workspace_dir

    preferred = tmp_path / "ok"
    assert workspace_dir.resolve_workspace(preferred) == preferred
    assert preferred.is_dir()


def test_workspace_creates_missing_preferred_dir(tmp_path):
    from services import workspace_dir

    preferred = tmp_path / "a" / "b" / "c"
    assert workspace_dir.resolve_workspace(preferred) == preferred


def test_cto_projects_uses_the_resolver():
    import routers.cto_projects as pkg
    from services import workspace_dir

    assert pkg.WORKSPACE.is_dir()
    assert os.access(pkg.WORKSPACE, os.W_OK | os.X_OK)
    assert workspace_dir.resolve_workspace(pkg.WORKSPACE) == pkg.WORKSPACE
