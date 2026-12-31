"""2026-12-31 live root: OpenRouter workspace daily budget ($5) exhausted
-> every OR model 403, DeepSeek-direct 401, Groq default model
llama-3.3-70b-versatile 404 model_not_found on this account. Plan
generation showed only a generic unavailable/empty error.

Capability contract (all users / all keys):
1. Groq default is an account-available model; model_not_found rotates
   to the next available Groq model; Groq requests carry a User-Agent
   (Cloudflare 1010 without one).
2. OR budget/auth 403 (limit_source/reset in body) skips the remaining
   OR candidates and goes straight to direct providers.
3. Total chain failure records a clear user-facing reason (budget +
   reset time), never a secret, never generic-only.
4. DeepSeek-direct 401 walks forward to Groq.
"""
from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest


def _stub_ledger(monkeypatch):
    """loop_token_ledger is imported lazily inside the transports; stub
    it so these unit tests never touch a DB/ledger."""
    mod = types.ModuleType("services.loop_token_ledger")
    mod.current_ambient_user_id = lambda: None

    async def _noop(*a, **k):
        return None

    mod.log_llm_usage = _noop
    mod.log_real_usage = _noop
    monkeypatch.setitem(sys.modules, "services.loop_token_ledger", mod)


def _or_403_budget() -> httpx.Response:
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    return httpx.Response(403, request=req, json={"error": {
        "message": "Workspace daily budget exceeded",
        "code": 403,
        "metadata": {
            "limit_source": "workspace_daily_budget",
            "reset_at": "2027-01-01T00:00:00Z",
        },
    }})


class _Scripted:
    def __init__(self, responses):
        self._r = list(responses)
        self.calls = 0
        self.models = []

    async def post(self, url, headers=None, json=None, **kw):
        self.calls += 1
        self.models.append((json or {}).get("model"))
        r = self._r.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _patch_chain(monkeypatch, scripted, *, deepseek, groq):
    _stub_ledger(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or")
    monkeypatch.setenv("OPENROUTER_FREE_MODELS", "free/a:free,free/b:free")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-ds")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    import services.llm as llm
    from services.llm import openrouter_client as oc
    monkeypatch.setattr(oc, "get_shared_client", lambda timeout=25.0: scripted)
    monkeypatch.setattr(llm, "_call_deepseek_direct", deepseek)
    monkeypatch.setattr(llm, "_call_groq", groq)
    return llm, oc


@pytest.mark.asyncio
async def test_or_budget_403_skips_or_candidates_deepseek_401_then_groq(monkeypatch):
    scripted = _Scripted([_or_403_budget()])
    ds_req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    ds_err = httpx.HTTPStatusError(
        "401", request=ds_req,
        response=httpx.Response(401, request=ds_req, json={"error": "invalid key"}))

    async def deepseek(**kw):
        raise ds_err

    groq = AsyncMock(return_value="plan from groq")
    llm, oc = _patch_chain(monkeypatch, scripted, deepseek=deepseek, groq=groq)
    from services.llm._state import reset_last_provider
    reset_last_provider()
    out = await oc.call_openrouter_model("z-ai/glm-5.2", "sys", "make a plan")
    assert out == "plan from groq"
    # Exactly ONE OpenRouter hit: remaining OR candidates skipped.
    assert scripted.calls == 1, scripted.models
    groq.assert_awaited_once()


@pytest.mark.asyncio
async def test_or_budget_403_chain_dead_records_clear_reason(monkeypatch):
    scripted = _Scripted([_or_403_budget()])

    async def deepseek(**kw):
        raise RuntimeError("deepseek 401 invalid key")

    async def groq(**kw):
        raise RuntimeError("groq down")

    llm, oc = _patch_chain(monkeypatch, scripted, deepseek=deepseek, groq=groq)
    from services.llm._state import get_last_llm_failure, reset_last_provider
    reset_last_provider()
    out = await oc.call_openrouter_model("z-ai/glm-5.2", "sys", "make a plan")
    assert out == ""
    assert scripted.calls == 1
    failure = get_last_llm_failure()
    assert failure, "chain failure must record a reason"
    msg = failure["message"]
    assert "budget" in msg.lower()
    assert "2027-01-01" in msg  # reset time reaches the user
    assert "test-or" not in msg and "test-groq" not in msg


def test_parse_or_budget_body_limit_source_and_reset():
    from services.llm.openrouter_client import _parse_openrouter_account_block
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    exc = httpx.HTTPStatusError("403", request=req, response=_or_403_budget())
    block = _parse_openrouter_account_block(exc)
    assert block is not None
    assert block["kind"] == "budget"
    assert "2027-01-01" in (block.get("reset_at") or "")
    # A plain model-level 403 (moderation) is NOT an account block.
    resp = httpx.Response(403, request=req, json={"error": {"message": "content flagged"}})
    exc2 = httpx.HTTPStatusError("403", request=req, response=resp)
    assert _parse_openrouter_account_block(exc2) is None


@pytest.mark.asyncio
async def test_groq_default_available_and_model_not_found_rotates(monkeypatch):
    _stub_ledger(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    from services.llm import groq_client as gc
    assert gc._GROQ_MODEL == "openai/gpt-oss-120b"

    calls = []

    def _completion(text):
        c = MagicMock()
        c.choices = [MagicMock(message=MagicMock(content=text), finish_reason="stop")]
        c.usage = MagicMock(prompt_tokens=1, completion_tokens=1)
        return c

    async def create(**kw):
        calls.append(kw["model"])
        if len(calls) == 1:
            err = Exception("model_not_found: model does not exist")
            err.status_code = 404
            err.code = "model_not_found"
            raise err
        return _completion("groq ok")

    fake = MagicMock()
    fake.chat.completions.create = create
    from services.llm import _http
    monkeypatch.setattr(_http, "get_shared_groq_client",
                        lambda key, timeout=30.0: fake)
    # Env-pinned dead model must still rotate to an available one.
    monkeypatch.setattr(gc, "_GROQ_MODEL", "llama-3.3-70b-versatile")
    out = await gc._call_groq(messages=[{"role": "user", "content": "hi"}])
    assert out == "groq ok"
    assert calls[0] == "llama-3.3-70b-versatile"
    assert calls[1] == "openai/gpt-oss-120b"


def test_groq_client_carries_user_agent(monkeypatch):
    from services.llm import _http
    captured = {}

    class FakeGroq:
        def __init__(self, **kw):
            captured.update(kw)

    fake_mod = types.ModuleType("groq")
    fake_mod.AsyncGroq = FakeGroq
    monkeypatch.setitem(sys.modules, "groq", fake_mod)
    _http._CLIENTS.clear()
    _http.get_shared_groq_client("k-test", timeout=30.0)
    headers = captured.get("default_headers") or {}
    assert headers.get("User-Agent"), captured
    _http._CLIENTS.clear()


@pytest.mark.asyncio
async def test_call_deepseek_budget_403_skips_free_chain_to_groq(monkeypatch):
    """Chat/DeepSeek ladder: same account-block skip, DeepSeek 401
    walks to Groq, OR free candidates never hammered."""
    _stub_ledger(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-or")
    monkeypatch.setenv("OPENROUTER_FREE_MODELS", "free/a:free,free/b:free")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-ds")
    monkeypatch.setenv("GROQ_API_KEY", "test-groq")
    # Deterministic breaker: always allow, never record.
    rg = types.ModuleType("services.retry_guard")
    rg.get_breaker = lambda name: types.SimpleNamespace(
        allow=lambda: True, retry_after_s=lambda: 0,
        record_failure=lambda *a: None, record_success=lambda: None)
    monkeypatch.setitem(sys.modules, "services.retry_guard", rg)
    from services.llm import openrouter_providers as op
    scripted = _Scripted([_or_403_budget()])
    monkeypatch.setattr(op, "get_shared_client", lambda timeout=25.0: scripted)
    ds_req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")

    async def deepseek(**kw):
        raise httpx.HTTPStatusError(
            "401", request=ds_req,
            response=httpx.Response(401, request=ds_req, json={"error": "bad key"}))

    monkeypatch.setattr(op, "_call_deepseek_direct", deepseek)
    # _call_deepseek imports _call_groq from groq_client at call time.
    from services.llm import groq_client as gc
    monkeypatch.setattr(gc, "_call_groq", AsyncMock(return_value="groq chat"))
    from services.llm._state import reset_last_provider
    reset_last_provider()
    out = await op._call_deepseek(messages=[{"role": "user", "content": "hi"}])
    assert out == "groq chat"
    assert scripted.calls == 1, scripted.models


def test_meta_error_prefers_budget_reason(monkeypatch):
    from services.llm._meta import _chain_failure_error
    from services.llm._state import _set_last_llm_failure, reset_last_provider
    reset_last_provider()
    _set_last_llm_failure(
        "OpenRouter daily budget is exhausted. It resets at 2027-01-01T00:00:00Z.",
        kind="budget", reset_at="2027-01-01T00:00:00Z", status=403)
    err = _chain_failure_error("Both glm-5.2 and Claude unavailable: boom")
    assert "budget" in err and "2027-01-01" in err
    reset_last_provider()
    assert _chain_failure_error("generic") == "generic"


@pytest.mark.asyncio
async def test_deadline_flag_on_budget_block_still_reaches_groq(monkeypatch):
    monkeypatch.setenv("LLM_FALLBACK_DEADLINE", "1")
    scripted = _Scripted([_or_403_budget()])

    async def deepseek(**kw):
        raise RuntimeError("401")

    groq = AsyncMock(return_value="groq under deadline")
    llm, oc = _patch_chain(monkeypatch, scripted, deepseek=deepseek, groq=groq)
    from services.llm._state import reset_last_provider
    reset_last_provider()
    out = await oc.call_openrouter_model("z-ai/glm-5.2", "sys", "plan")
    assert out == "groq under deadline"
    assert scripted.calls == 1
