import asyncio
import importlib.util
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


@pytest.fixture
def llm_client(monkeypatch):
    """Load llm_client against a stubbed llm_config DB active config (stale key).

    The stubs are installed through monkeypatch so they are undone after each test.
    Doing this at import time replaced the real `services` package for every test
    module collected afterwards (main went red after #471).
    """
    svc = types.ModuleType("services"); svc.__path__ = []
    cfg = types.ModuleType("services.llm_config")

    async def get_active_config(db, role):
        return {"base_url": "https://openrouter.ai/api/v1", "api_key": "stale-db-key",
                "model": "openai/gpt-6-luna", "label": "ora chat assistent", "params": {}}

    cfg.get_active_config = get_active_config
    monkeypatch.setitem(sys.modules, "services", svc)
    monkeypatch.setitem(sys.modules, "services.llm_config", cfg)
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-key-from-deploy")
    spec = importlib.util.spec_from_file_location(
        "llm_client", os.path.join(os.path.dirname(__file__), "..", "services", "ora_chat_v2", "llm_client.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_env_key_wins_over_db(llm_client):
    r = asyncio.run(llm_client._resolve(object(), "chat"))
    assert r["api_key"] == "env-key-from-deploy", r
    assert r["model"] == "openai/gpt-6-luna"


def test_db_fallback_without_env(llm_client, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    r = asyncio.run(llm_client._resolve(object(), "chat"))
    assert r["api_key"] == "stale-db-key"
