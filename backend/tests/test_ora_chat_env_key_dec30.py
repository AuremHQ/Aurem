import asyncio, os, sys, types
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
# stub llm_config DB active config with stale key
svc = types.ModuleType("services"); svc.__path__ = []
cfg = types.ModuleType("services.llm_config")
async def get_active_config(db, role):
    return {"base_url": "https://openrouter.ai/api/v1", "api_key": "stale-db-key",
            "model": "openai/gpt-6-luna", "label": "ora chat assistent", "params": {}}
cfg.get_active_config = get_active_config
sys.modules["services"] = svc; sys.modules["services.llm_config"] = cfg
os.environ["OPENROUTER_API_KEY"] = "env-key-from-deploy"
import importlib.util
_spec = importlib.util.spec_from_file_location(
    "llm_client", os.path.join(os.path.dirname(__file__), "..", "services", "ora_chat_v2", "llm_client.py"))
llm_client = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(llm_client)

def test_env_key_wins_over_db():
    r = asyncio.run(llm_client._resolve(object(), "chat"))
    assert r["api_key"] == "env-key-from-deploy", r
    assert r["model"] == "openai/gpt-6-luna"

def test_db_fallback_without_env():
    del os.environ["OPENROUTER_API_KEY"]
    try:
        r = asyncio.run(llm_client._resolve(object(), "chat"))
        assert r["api_key"] == "stale-db-key"
    finally:
        os.environ["OPENROUTER_API_KEY"] = "env-key-from-deploy"
