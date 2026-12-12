"""Iter 430 — the streaming OpenRouter client must record why the
stream ended, like the buffered client does (iter 427), so a reply cut
at the output-token cap is detectable on the streaming path too."""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

import services.llm.openrouter_client as _orc
from services.llm._state import _set_finish_reason, get_last_provider


def _sse(chunks):
    out = []
    for c in chunks:
        out.append("data: " + json.dumps(c) + "\n\n")
    out.append("data: [DONE]\n\n")
    return "".join(out).encode()


def _run(monkeypatch, chunks):
    import services.loop_token_ledger as ltl

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(ltl, "log_llm_usage", _noop)
    monkeypatch.setattr(ltl, "log_real_usage", _noop)
    monkeypatch.setattr(ltl, "current_ambient_user_id", lambda: None)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=_sse(chunks),
                                 headers={"Content-Type": "text/event-stream"})))
    monkeypatch.setattr(_orc, "get_shared_client", lambda t: client)

    async def _go():
        try:
            _set_finish_reason("stop")  # stale value from an earlier call
            out = [d async for d in _orc.stream_openrouter_model("m", "s", "u")]
            return out, get_last_provider().get("finish_reason")
        finally:
            await client.aclose()

    return asyncio.run(_go())


def test_stream_cut_at_cap_records_length(monkeypatch):
    out, fr = _run(monkeypatch, [
        {"choices": [{"delta": {"content": "Hello "}}]},
        {"choices": [{"delta": {"content": "wor"}, "finish_reason": "length"}]},
    ])
    assert "".join(out) == "Hello wor"
    assert fr == "length"


def test_stream_normal_end_records_stop(monkeypatch):
    _, fr = _run(monkeypatch, [
        {"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]},
    ])
    assert fr == "stop"


def test_stream_without_finish_reason_clears_stale_value(monkeypatch):
    _, fr = _run(monkeypatch, [{"choices": [{"delta": {"content": "Hi"}}]}])
    assert fr is None


def test_stream_junk_finish_reason_is_ignored(monkeypatch):
    _, fr = _run(monkeypatch, [
        {"choices": [{"delta": {"content": "Hi"}, "finish_reason": {"x": 1}}]},
    ])
    assert fr is None
