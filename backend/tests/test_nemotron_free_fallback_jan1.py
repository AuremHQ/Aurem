"""2027-01-01 — free Nemotron is Ora's first fallback.

Guards: Nemotron first in the default chain and even when a stale
OPENROUTER_FREE_MODELS env list exists; a paid NEMOTRON_FREE_MODEL
slug is rejected; an empty primary reply walks to Nemotron instead
of returning "" (the longcat-empty incident). No network.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys


def _load():
    backend = str(pathlib.Path(__file__).resolve().parent.parent)
    if backend not in sys.path:
        sys.path.insert(0, backend)
    import services.llm as pkg
    from services.llm import openrouter_client as client
    return pkg, client


def test_nemotron_free_is_first_fallback(monkeypatch):
    _, client = _load()
    monkeypatch.delenv("OPENROUTER_FREE_MODELS", raising=False)
    monkeypatch.delenv("NEMOTRON_FREE_MODEL", raising=False)
    chain = client._free_fallback_models()
    assert chain[0] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert client._DEFAULT_FREE_MODELS[0] == chain[0]
    assert all(s.endswith(":free") for s in chain)


def test_stale_env_cannot_remove_nemotron(monkeypatch):
    _, client = _load()
    monkeypatch.setenv("OPENROUTER_FREE_MODELS", "a/b:free,nvidia/nemotron-3-ultra-550b-a55b:free")
    chain = client._free_fallback_models()
    assert chain[0] == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert chain.count(chain[0]) == 1


def test_paid_nemotron_slug_rejected(monkeypatch):
    _, client = _load()
    monkeypatch.setenv("NEMOTRON_FREE_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
    assert client._nemotron_free_model().endswith(":free")


def test_empty_primary_walks_to_nemotron(monkeypatch):
    pkg, client = _load()
    monkeypatch.delenv("OPENROUTER_FREE_MODELS", raising=False)
    monkeypatch.setattr(pkg, "_openrouter_key", lambda: "test-key")
    monkeypatch.setattr(pkg, "_deepseek_direct_key", lambda: "")
    monkeypatch.setattr(pkg, "_groq_key", lambda: "")
    seen = []

    class _Resp:
        def __init__(self, content):
            self._content = content
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"content": self._content},
                                  "finish_reason": "stop"}], "usage": {}}

    class _Client:
        async def post(self, url, headers=None, json=None, **kw):
            seen.append(json["model"])
            return _Resp("" if len(seen) == 1 else "nemotron answered")

    monkeypatch.setattr(client, "get_shared_client", lambda timeout: _Client())
    out = asyncio.run(client.call_openrouter_model(
        "meituan/longcat-2.0", "sys", "hi"))
    assert out == "nemotron answered"
    assert seen == ["meituan/longcat-2.0",
                    "nvidia/nemotron-3-ultra-550b-a55b:free"]
