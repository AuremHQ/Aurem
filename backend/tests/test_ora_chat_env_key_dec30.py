"""ORA chat: the deploy's OPENROUTER_API_KEY env var wins over a stale DB key.

Test-isolation fix (2026-12-30): this file used to replace
sys.modules["services"] with an empty stub and set OPENROUTER_API_KEY at
IMPORT time and never undid it. Because pytest imports every test module
before running any test, that broke `import services.*` for the whole run
(conftest's autouse fixtures failed with "No module named 'services.retry_guard'").
The stubs now live in a fixture and are restored by monkeypatch. The
assertions are unchanged.
"""
import asyncio
import importlib.util
import os
import sys
import types

import pytest

_HERE = os.path.dirname(__file__)
_LLM_CLIENT = os.path.join(_HERE, "..", "services", "ora_chat_v2", "llm_client.py")


async def _stale_db_config(db, role):
    return {"base_url": "https://openrouter.ai/api/v1", "api_key": "stale-db-key",
            "model": "openai/gpt-6-luna", "label": "ora chat assistent", "params": {}}


@pytest.fixture
def llm_client(monkeypatch):
    svc = types.ModuleType("services")
    svc.__path__ = []
    cfg = types.ModuleType("services.llm_config")
    cfg.get_active_config = _stale_db_config
    monkeypatch.setitem(sys.modules, "services", svc)
    monkeypatch.setitem(sys.modules, "services.llm_config", cfg)
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-key-from-deploy")
    spec = importlib.util.spec_from_file_location("llm_client_under_test", _LLM_CLIENT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_env_key_wins_over_db(llm_client):
    r = asyncio.run(llm_client._resolve(object(), "chat"))
    assert r["api_key"] == "env-key-from-deploy", r
    assert r["model"] == "openai/gpt-6-luna"


def test_db_fallback_without_env(llm_client, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    r = asyncio.run(llm_client._resolve(object(), "chat"))
    assert r["api_key"] == "stale-db-key"


def test_stubs_do_not_leak_after_the_test():
    """Regression: the real services package must be importable here."""
    import services.retry_guard  # noqa: F401  (raised ModuleNotFoundError when polluted)
    assert getattr(sys.modules["services"], "__path__", None)
