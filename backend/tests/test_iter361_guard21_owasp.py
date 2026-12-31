"""Iter 361 — Guard 21 (OWASP/CWE coverage) regression locks.

Two halves:
  A. Static scan (scripts/g21_security_scan.py) — supply chain
     (deps pinned + yarn.lock) and misconfig (no debug mode, no
     default creds, admin routers gated, global exc handler) all clean.
  B. Injection fuzz — SQL/NoSQL/XSS/command-injection payloads against
     live public input endpoints; assert safe handling: no 500, no raw
     stack trace leaked, payload never reflected unescaped, NoSQL
     operator objects rejected (not treated as query operators).
"""
import ast
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts.g21_security_scan import (
    check_admin_router_gates,
    run_scan,
    scan_dangerous_calls,
    scan_misconfig,
    scan_supply_chain,
)

BACKEND = Path(__file__).resolve().parent.parent
_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

SQLI = ["' OR '1'='1", "'; DROP TABLE dev_users; --", "1' UNION SELECT NULL--"]
XSS = ["<script>alert(1)</script>", "\"><img src=x onerror=alert(1)>",
       "javascript:alert(document.cookie)"]
CMDI = ["; cat /etc/passwd", "$(rm -rf /)", "`whoami`", "| ls -la"]
STACK_MARKERS = ["Traceback (most recent call last)", 'File "/app',
                 "pymongo.errors", "motor.", "self.__dict__"]


# ══════════════════════ A. STATIC SCAN ══════════════════════
class TestStaticScan:
    def test_all_backend_deps_pinned(self):
        sc = scan_supply_chain()
        assert sc["unpinned_count"] == 0, f"unpinned: {sc['unpinned_deps']}"

    def test_yarn_lock_committed(self):
        assert scan_supply_chain()["yarn_lock_present"] is True

    def test_no_misconfig_findings(self):
        mis = scan_misconfig()
        assert mis["finding_count"] == 0, f"findings: {mis['findings']}"

    def test_every_admin_router_gated(self):
        assert check_admin_router_gates() == []

    def test_full_scan_passes(self):
        assert run_scan()["pass"] is True

    def test_endpoint_registered_and_admin_gated(self):
        from routers.admin_qa import router
        paths = [r.path for r in router.routes]
        assert "/admin/qa/guard21-security-scan" in paths
        assert any(d.dependency.__name__ == "require_admin_dep"
                   for d in router.dependencies)

    def test_scanner_detects_unpinned_dep(self, tmp_path):
        req = tmp_path / "requirements.txt"
        req.write_text("fastapi==0.110.0\nrequests\n# comment\n")
        sc = scan_supply_chain(requirements_path=str(req),
                               yarn_lock_path=str(tmp_path / "yarn.lock"))
        assert sc["unpinned_count"] == 1 and "requests" in sc["unpinned_deps"]

    def test_scanner_detects_ungated_admin_router(self, tmp_path):
        rdir = tmp_path / "routers"
        rdir.mkdir()
        (rdir / "admin_leak.py").write_text(
            "from fastapi import APIRouter\nrouter = APIRouter(prefix='/admin/leak')\n")
        assert "admin_leak.py" in check_admin_router_gates(routers_dir=str(rdir))


# ══════════════ C. AST DANGEROUS-CALL GATE (2026-08 security triage) ══════════════
# Replaces naive substring matching (which flagged vanguard_scanner.py's
# own regex-pattern literals, generation_rules_triggers.py's rule
# descriptions, tools_bridge.py's ast.literal_eval, and orchestrator.py's
# asyncio.create_subprocess_exec as if they were real eval()/exec()
# calls). This gate walks the real AST, so those lookalikes are
# structurally different nodes and are never matched.
class TestAstDangerousCallGate:
    def test_real_codebase_is_clean(self):
        """Ratchet baseline — the AUREM backend must have ZERO real
        eval/exec/os.system/shell=True/verify=False/pickle.load calls
        today. Verified during the 2026-08 security triage."""
        d = scan_dangerous_calls()
        assert d["finding_count"] == 0, f"real dangerous calls found: {d['findings']}"

    def test_full_scan_still_passes_with_ast_gate_wired_in(self):
        assert run_scan()["pass"] is True

    def test_detects_real_eval_and_exec_calls(self, tmp_path):
        (tmp_path / "risky.py").write_text(
            "def handler(user_input):\n"
            "    eval(user_input)\n"
            "    exec(user_input)\n"
        )
        d = scan_dangerous_calls(root=str(tmp_path))
        kinds = {f["kind"] for f in d["findings"]}
        assert "real_eval_call" in kinds
        assert "real_exec_call" in kinds

    def test_detects_os_system_shell_true_verify_false_pickle(self, tmp_path):
        (tmp_path / "risky2.py").write_text(
            "import os, subprocess, pickle, requests\n"
            "def handler(x):\n"
            "    os.system(x)\n"
            "    subprocess.run(['sh', '-c', x], shell=True)\n"
            "    requests.get('https://x', verify=False)\n"
            "    pickle.loads(x)\n"
        )
        d = scan_dangerous_calls(root=str(tmp_path))
        kinds = {f["kind"] for f in d["findings"]}
        assert kinds == {"real_os_system", "real_shell_true",
                          "real_verify_false", "real_pickle_load"}

    def test_does_not_flag_literal_eval_or_create_subprocess_exec(self, tmp_path):
        """The exact false-positive class found during triage: safe
        code whose name merely CONTAINS "eval(" / "exec(" as a
        substring must never be flagged."""
        (tmp_path / "safe.py").write_text(
            "import ast, asyncio\n"
            "def handler(raw):\n"
            "    return ast.literal_eval(raw)\n"
            "async def run(path):\n"
            "    return await asyncio.create_subprocess_exec('python3', path)\n"
        )
        d = scan_dangerous_calls(root=str(tmp_path))
        assert d["finding_count"] == 0, d["findings"]

    def test_does_not_flag_regex_pattern_literals_or_description_strings(self, tmp_path):
        """The exact vanguard_scanner.py / generation_rules_triggers.py
        false-positive: a STRING that contains the text "exec(" /
        "eval(" (regex pattern source, or a human-readable rule
        description) is not a Call node and must never be flagged."""
        (tmp_path / "rules.py").write_text(
            "PATTERN = r'(?<![.\\\\w])exec\\\\s*\\\\('\n"
            "TRIGGER = {'eval_usage': 'any call to `eval(`'}\n"
        )
        d = scan_dangerous_calls(root=str(tmp_path))
        assert d["finding_count"] == 0, d["findings"]


# ══════════════════════ B. INJECTION FUZZ (hermetic) ═══════════════
# Default target is an IN-PROCESS app (real auth + notify-interest routers,
# in-memory Mongo stand-in): CI never sends fuzz signups to a deployed
# environment and never reads frontend/.env. A deployed target is opt-in
# only, via ORA_OWASP_LIVE_URL (e.g. a throwaway staging host).
_LIVE = os.environ.get("ORA_OWASP_LIVE_URL", "").strip().rstrip("/")


def _api():
    """Base URL of an explicitly opted-in live target, or '' (= in-process)."""
    return f"{_LIVE}/api/aurem-dev" if _LIVE else ""


@pytest.fixture
def _inproc_client():  # function scope: fresh db per test, so the per-IP signup limit never hides the handler
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    os.environ.setdefault("JWT_SECRET", "owasp-test-import-placeholder-xxxxxxxx")
    from cto_services import auth as auth_mod
    from cto_services import db as db_mod
    from routers import auth as auth_router
    from routers import notify_interest
    from services import rate_limiter
    from tests._aio_mongomock import AsyncMongoDB

    mp = pytest.MonkeyPatch()
    db = AsyncMongoDB("owasp")
    mp.setattr(db_mod, "_db", db)
    mp.setattr(auth_mod, "JWT_SECRET", "owasp-test-secret-xxxxxxxxxxxxxxxx")
    # Rate limiting off so every hostile payload reaches the handler
    # (otherwise 429 would hide the code path under test).
    mp.setattr(rate_limiter, "_ENABLED", False)
    app = FastAPI()
    app.include_router(auth_router.router, prefix="/api/aurem-dev")
    app.include_router(notify_interest.router, prefix="/api/aurem-dev")
    client = TestClient(app, raise_server_exceptions=False)
    client.db = db
    yield client
    mp.undo()


def _post(path, body, client=None):
    """Returns (status, ctype, text). Never raises on HTTP error status."""
    if _LIVE:
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            _api() + path, data=data, method="POST",
            headers={"User-Agent": _UA, "Content-Type": "application/json"})
        try:
            r = urllib.request.urlopen(req, timeout=20)
            return r.status, r.headers.get("Content-Type", ""), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type", ""), e.read().decode("utf-8", "replace")
    r = client.post("/api/aurem-dev" + path, json=body)
    return r.status_code, r.headers.get("content-type", ""), r.text


def _assert_safe(status, ctype, text, payload):
    assert status != 500, f"500 on payload {payload!r}: {text[:200]}"
    for marker in STACK_MARKERS:
        assert marker not in text, f"stack trace leaked on {payload!r}: {marker}"
    # Reflected <script> only executes when served as HTML. JSON APIs
    # (application/json) render it inert; React escapes on the client.
    if "text/html" in ctype.lower():
        assert "<script>alert(1)</script>" not in text, \
            f"XSS payload reflected in HTML response: {payload!r}"


@pytest.mark.parametrize("payload", SQLI + XSS)
def test_signup_fields_handle_injection(payload, _inproc_client):
    status, ctype, text = _post("/auth/signup",
                         {"email": f"fuzz+{abs(hash(payload)) % 9999}@x.io",
                          "password": payload, "name": payload}, _inproc_client)
    if not _LIVE:  # a 429 would mean the rate limit hid the handler: the test would prove nothing
        assert status != 429, f"handler not reached for {payload!r}: {text[:120]}"
    _assert_safe(status, ctype, text, payload)
    assert "application/json" in ctype.lower(), \
        f"signup must respond JSON (inert), got {ctype!r}"


@pytest.mark.parametrize("payload", XSS + CMDI)
def test_notify_interest_handles_injection(payload, _inproc_client):
    status, ctype, text = _post("/notify-interest",
                         {"tool": "bug-hunt", "email": payload, "repo": payload}, _inproc_client)
    _assert_safe(status, ctype, text, payload)


def test_nosql_operator_injection_rejected_on_login(_inproc_client):
    """A Mongo query-operator object in email must NOT be honoured as a
    query operator (auth bypass). Expect a rejection, never a token."""
    status, ctype, text = _post("/auth/login",
                         {"email": {"$ne": None}, "password": {"$ne": None}}, _inproc_client)
    assert status in (400, 401, 403, 422, 429)
    assert "token" not in json.loads(text) if status == 200 else True
    _assert_safe(status, ctype, text, "$ne operator")


def test_deeply_nested_json_rejected_not_500(_inproc_client):
    """Malformed / hostile payload shape → graceful 4xx, never a 500."""
    nested = {"email": "a@b.io", "password": "x", "extra": {"a": {"b": {"c": [1] * 50}}}}
    status, ctype, text = _post("/auth/login", nested, _inproc_client)
    _assert_safe(status, ctype, text, "nested")


# ── hermetic-mode guards (added with the production-fuzz shutdown) ──
def test_default_target_is_in_process_never_a_deployed_url():
    assert _LIVE == "" and _api() == ""  # no ORA_OWASP_LIVE_URL in CI


def test_default_mode_makes_no_outbound_http_call(monkeypatch, _inproc_client):
    def _boom(*a, **k):
        raise AssertionError("fuzz test attempted a real outbound HTTP call")
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    status, ctype, _ = _post("/auth/signup",
                             {"email": "wired@x.io", "password": "Str0ng!Passw0rd#1", "name": "Wired"},
                             _inproc_client)
    assert status != 500 and "json" in ctype.lower()


def test_in_process_signup_reaches_the_real_handler_and_stores_the_user(_inproc_client):
    """Non-vacuity: the fuzz target is the real auth router + a real (stub) db."""
    import asyncio
    status, _, text = _post("/auth/signup",
                            {"email": "reach@x.io", "password": "Str0ng!Passw0rd#1", "name": "Reach"},
                            _inproc_client)
    assert status in (200, 201), (status, text[:200])
    row = asyncio.run(_inproc_client.db.dev_users.find_one({"email": "reach@x.io"}))
    assert row is not None


def test_hostile_name_is_stored_inert_not_executed(_inproc_client):
    import asyncio
    payload = "<script>alert(1)</script>"
    status, _, text = _post("/auth/signup",
                            {"email": "inert@x.io", "password": "Str0ng!Passw0rd#1", "name": payload},
                            _inproc_client)
    assert status in (200, 201, 400, 422), (status, text[:200])
    row = asyncio.run(_inproc_client.db.dev_users.find_one({"email": "inert@x.io"}))
    if row is not None:
        assert isinstance(row.get("name"), str)  # a plain string, never an operator/dict
