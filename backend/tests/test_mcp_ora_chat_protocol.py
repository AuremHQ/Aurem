"""Unit tests for the ORA Chat MCP wire protocol (routers/mcp_ora_chat.py).

Regression coverage for the 2026-12-11 connector break: Claude's custom
connector could not connect because
  1. `initialize` answered 200 without auth, so the client never started
     the OAuth flow (MCP authorization spec: unauthenticated requests
     MUST get HTTP 401 + WWW-Authenticate with resource_metadata), and
  2. `notifications/initialized` got a JSON-RPC error response instead
     of HTTP 202 Accepted (notifications MUST NOT get a response body),
  3. `ping` was an unknown method.

Heavy service deps are stubbed in sys.modules before import so this runs
without Mongo/LLM config. Auth is stubbed: "Bearer good-key" is a valid
admin credential, anything else is not.
"""
import asyncio
import sys
import types
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


_STUBS: dict = {}


def _stub(name, **attrs):
    # Collected here and installed into sys.modules ONLY while the router is
    # imported (see below). Writing them straight into sys.modules at import
    # time leaked fake `services`/`routers` packages into every other test
    # in the run (iter428).
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    _STUBS[name] = mod
    return mod


async def _verify_key(raw, scope=None):
    if raw == "good-key":
        return {"key_id": "k1", "created_by_user_id": "admin1",
                "rate_limit_per_min": 1000}
    return None


async def _check_spend_cap(key_doc):
    return True, 0.0


async def _verify_oauth(raw, resource):
    return None


async def _prm():
    return {"resource": "https://auremcto.com/api/aurem-dev/mcp/ora-chat"}


async def _rate_ok(key, limit):
    return True


async def _impl(**kw):
    return {"ok": True}


_stub("services")
_stub("services.admin_gateway_keys", verify_key=_verify_key,
      check_spend_cap=_check_spend_cap, DEFAULT_RATE_LIMIT_PER_MIN=60)
_stub("services.mcp_ora_chat_tools", ask_ora_chat_impl=_impl,
      get_ora_conversation_impl=_impl, list_ora_conversations_impl=_impl)
_stub("services.rate_limiter", check_rate_limit_async=_rate_ok)
_stub("routers")
_stub("routers.oauth", MCP_ORA_CHAT_RESOURCE_PATH="/api/aurem-dev/mcp/ora-chat",
      oauth_protected_resource=_prm,
      verify_oauth_token_for_resource=_verify_oauth)

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "mcp_ora_chat_under_test", BACKEND / "routers" / "mcp_ora_chat.py")
mcp = importlib.util.module_from_spec(_spec)
_MISSING = object()
_saved = {k: sys.modules.get(k, _MISSING) for k in _STUBS}
sys.modules.update(_STUBS)
try:
    # The router imports everything at module top, so the stubs are only
    # needed while it loads. Restore ONLY the stubbed keys afterwards
    # (a wholesale sys.modules restore would also drop fastapi/starlette
    # submodules first imported by the router and split class identity).
    _spec.loader.exec_module(mcp)
finally:
    for _k, _v in _saved.items():
        if _v is _MISSING:
            sys.modules.pop(_k, None)
        else:
            sys.modules[_k] = _v

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

app = FastAPI()
app.include_router(mcp.router, prefix="/api/aurem-dev")
client = TestClient(app, raise_server_exceptions=False)
URL = "/api/aurem-dev/mcp/ora-chat"
AUTH = {"Authorization": "Bearer good-key"}


def _post(payload, headers=None):
    return client.post(URL, json=payload, headers=headers or {})


def test_initialize_without_auth_is_401_with_www_authenticate():
    r = _post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18"}})
    assert r.status_code == 401
    wa = r.headers.get("www-authenticate", "")
    assert "resource_metadata=" in wa
    assert "/.well-known/oauth-protected-resource" in wa


def test_initialize_with_auth_negotiates_protocol_version():
    r = _post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18"}}, AUTH)
    assert r.status_code == 200
    assert r.json()["result"]["protocolVersion"] == "2025-06-18"


def test_notifications_initialized_gets_202_no_body():
    r = _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, AUTH)
    assert r.status_code == 202
    assert r.content == b""


def test_ping_answers_empty_result():
    r = _post({"jsonrpc": "2.0", "id": 3, "method": "ping"}, AUTH)
    assert r.status_code == 200
    assert r.json()["result"] == {}


def test_tools_list_still_requires_auth():
    r = _post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert r.status_code == 401


def test_tools_list_with_auth_still_works():
    r = _post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, AUTH)
    assert r.status_code == 200
    assert len(r.json()["result"]["tools"]) == 3
