"""
backend/tests/conftest.py

Loads /app/backend/.env into the test process before any test imports.

Why this exists: tests that talk to Mongo / Redis / external services
read connection strings from `os.environ`. The backend server (run by
supervisor) gets these via the supervisor environment; pytest does
not. Without this file, tests like `test_token_enforcement.py` fail
with `KeyError: 'MONGO_URL'` even though the backend itself works
fine.

Placed at the `tests/` directory level so it applies to every test
file but does not affect runtime imports of the app.
"""

import os
from pathlib import Path
import sys

# Tier 3 (2026-11-18): make backend/ importable no matter which directory pytest is run from. CI runs pytest with working-directory: backend, which puts backend/ on sys.path; running from the repo root (/app) does not, so import cto_services in the autouse fixture below failed with ModuleNotFoundError and errored every test at setup.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# Load /app/backend/.env into the current process. We do this manually
# (no dotenv dep needed) so it works even on a stripped CI image.
_env_file = Path(__file__).resolve().parents[1] / ".env"
if _env_file.is_file():
    for line in _env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        # Don't override anything already set (CI / supervisor wins).
        if k and k not in os.environ:
            # Strip surrounding quotes if any
            if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
                v = v[1:-1]
            os.environ[k] = v


# ── Guardrail-job env gap (2026-12-06) ──
# cto_services/auth.py fail-fasts at import when JWT_SECRET is unset
# (Part VII fix 1(a) — deliberate). Every other CI job sets the CI dummy
# in its workflow env, but quality-gate.yml's guardrails job does not,
# so tests/guardrails/test_admin_endpoints_require_admin.py errored at
# collection with `RuntimeError: JWT_SECRET must be set` and failed the
# whole job. Provide the same CI dummy value here (never overrides a
# real value from the environment or backend/.env above) — the same
# module-level setdefault pattern test files already use
# (e.g. test_iter120_admin_users_n_plus_1.py). This only enables
# import/collection; it does not change any assertion or auth behavior.
os.environ.setdefault("JWT_SECRET", "ci-test-secret-32-chars-minimum!!")

# The CI test identity is configured through the same allow-list consumed by
# production code; this is test-only configuration, not a runtime fallback.
os.environ.setdefault("FOUNDER_EMAILS", "teji.ss1986@gmail.com")


# ── 2026-08-28 · P0-4/P2-A fix — export REACT_APP_BACKEND_URL for tests ──
# Backend .env doesn't have this key (it's a frontend-only var), but
# ~20 test files do `os.environ.get("REACT_APP_BACKEND_URL", "")`
# expecting it to be set to the running preview's own URL, to hit the
# live server for e2e checks. Without it, standalone/CI runs of these
# files hit `MissingSchema`/`KeyError` — NOT a real bug in the feature
# under test (root-caused via test_p2a_notification_bell.py: all 4
# tests pass once this is set — confirmed the bell itself is correct,
# only the test harness's env was incomplete).
if "REACT_APP_BACKEND_URL" not in os.environ:
    _frontend_env = Path("/app/frontend/.env")
    if _frontend_env.is_file():
        for _line in _frontend_env.read_text().splitlines():
            _line = _line.strip()
            if _line.startswith("REACT_APP_BACKEND_URL="):
                os.environ["REACT_APP_BACKEND_URL"] = _line.split("=", 1)[1].strip()
                break


# ── Iter 345 — legacy quarantine (founder ruling 2026-07-29) ─────────
# The pre-existing failures across iter36–iter267-era files are
# DEFERRED, not fixed and not deleted. Exact nodeids live in three
# reviewable text files (Batch-4g/4h split — Feb 2026):
#
#   • legacy_quarantine.txt        — contract-drift still up for refresh
#   • legacy_removed_features.txt  — asserted surface deleted from runtime
#                                    (kept for recoverability, one-line
#                                    reason per entry).
#   • legacy_deferred_db_fixtures  — the DB-fixture batch, reserved for
#     .txt                           a dedicated task-quota-refactor
#                                    session.
#
# All three are unioned into the same @pytest.mark.legacy set so CI
# stays green while remediation continues.
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _x1_mock_llm_boot_deterministic(monkeypatch):
    """X1 hardening (2026-08-30, overnight-loop-2 P0) — services/llm/_meta.py
    (the orchestrator/loop/Council gateway) and ora_chat_v2's llm_client now
    both honour MOCK_LLM, and llm_client reads it ONCE at process import
    (immutable per-process by design — see REPORT-x1-crossproject.md §X1).
    That import-order sensitivity made hundreds of pre-existing tests that
    never anticipated a mock gate on this path flaky/order-dependent
    (whichever test imports llm_client FIRST in the whole pytest session
    "wins" the cached value for everyone after it). This autouse fixture
    forces the cached value to `False` before EVERY test, deterministically,
    restoring the pre-X1 baseline assumption ("MOCK_LLM has no effect
    unless a test explicitly asks for it") suite-wide. Tests that want to
    exercise the mock branch itself call
    `monkeypatch.setattr(llm_client, "_MOCK_LLM_AT_BOOT", True)` in their
    own body — that happens strictly AFTER this fixture runs and wins, and
    monkeypatch's teardown unwinds both cleanly regardless of order."""
    try:
        from services.ora_chat_v2 import llm_client
        monkeypatch.setattr(llm_client, "_MOCK_LLM_AT_BOOT", False, raising=False)
    except Exception:
        pass
    yield

_LEGACY_LISTS = (
    Path(__file__).parent / "legacy_quarantine.txt",
    Path(__file__).parent / "legacy_removed_features.txt",
    Path(__file__).parent / "legacy_deferred_db_fixtures.txt",
)


def _load_legacy_nodeids():
    ids = set()
    for lst in _LEGACY_LISTS:
        try:
            text = lst.read_text()
        except FileNotFoundError:
            continue
        for ln in text.splitlines():
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            # Strip inline `# reason` comments used in the
            # removed_features / db_fixtures files.
            nodeid = s.split("#", 1)[0].strip()
            if nodeid:
                ids.add(nodeid)
    return ids


# ── 2026-08-24 Step 3 CI triage — live-URL test lane ─────────────────
# Tests in tests/live_env_quarantine.txt hit the LIVE deployment at
# REACT_APP_BACKEND_URL. In GitHub Actions no server exists (the
# committed frontend/.env URL is a stale preview host → ingress 404 /
# connection refused). Probe {BASE}/api/health once; when unreachable,
# SKIP those tests with an explicit reason instead of failing.
# Locally (server up) they run and block exactly as before.
_LIVE_ENV_LIST = Path(__file__).parent / "live_env_quarantine.txt"


def _load_live_env_entries():
    files, nodes = set(), set()
    try:
        text = _LIVE_ENV_LIST.read_text()
    except FileNotFoundError:
        return files, nodes
    for ln in text.splitlines():
        s = ln.split("#", 1)[0].strip()
        if not s:
            continue
        (nodes if "::" in s else files).add(s)
    return files, nodes


def _resolve_live_base() -> str:
    base = (os.environ.get("REACT_APP_BACKEND_URL") or "").strip()
    if not base:
        envf = Path("/app/frontend/.env")
        if envf.is_file():
            for ln in envf.read_text().splitlines():
                if ln.strip().startswith("REACT_APP_BACKEND_URL="):
                    base = ln.split("=", 1)[1].strip()
                    break
    return base.rstrip("/")


def _live_server_reachable() -> bool:
    base = _resolve_live_base()
    if not base:
        return False
    try:
        import requests
        return requests.get(f"{base}/api/health", timeout=5).status_code == 200
    except Exception:
        return False


def pytest_collection_modifyitems(config, items):
    legacy = _load_legacy_nodeids()
    live_files, live_nodes = _load_live_env_entries()
    live_items = []
    for item in items:
        if item.nodeid in legacy:
            item.add_marker(_pytest.mark.legacy)
        if item.nodeid in live_nodes or item.nodeid.split("::", 1)[0] in live_files:
            item.add_marker(_pytest.mark.live_env)
            live_items.append(item)
    if live_items and not _live_server_reachable():
        base = _resolve_live_base() or "<unset>"
        skip = _pytest.mark.skip(
            reason=f"live_env: {base}/api/health unreachable — no live "
                   "deployment in this environment (see tests/live_env_quarantine.txt)")
        for item in live_items:
            item.add_marker(skip)


# ── Iter 367 · Session 5 Item 4 · Signup rate-limit test isolation ────
#
# 14 of the 22 "deferred CI-lane failures" ALL had the same root cause:
# tests call `POST /auth/signup` repeatedly, the backend enforces
# `SIGNUP_RATE_LIMIT_PER_IP=3 / 24h`, and every test after the first 3
# gets HTTP 429. The tests aren't wrong; the shared state between
# runs pollutes them. Since tests always originate from 127.0.0.1 /
# testclient, we clear the accumulated signup rows for those IPs
# BEFORE the test session starts — production rate-limit stays
# fully intact for real IPs.
#
# Real fix (not "loosen the assertion") — restore per-test clean state.
_TEST_IPS = ("127.0.0.1", "testclient", "localhost", "::1", "")


def _clear_signup_state_for_test_ips(grace_period_s: float = 0) -> None:
    """Sync helper — connects with pymongo, wipes test-IP signup rows.

    2026-09-29 · real bug found diagnosing quality-gate.yml's
    "invariants" job: the FUNCTION-scoped autouse fixture below calls
    this before EVERY test, unconditionally deleting ALL dev_users
    rows with a test-IP signup_ip — including ones a MODULE/session-
    scoped fixture (e.g. test_loop_gate_chat_stream_2026_01.py's
    `pro_token`/`team_token`) had just created moments earlier for a
    live signup that's meant to persist across the whole test file.
    Confirmed live: those fixtures' `_promote()` step (or later
    `/chat/stream` calls) failed with "no dev_users row" / 404 "User
    not found" because the row was deleted between setup and use.
    `grace_period_s` lets the per-test call skip any row younger than
    the given age, so rows an ACTIVE fixture just created in this same
    run survive, while rows from earlier, now-finished tests/files
    still get swept (keeping the original 429-cascade fix intact).
    `pytest_sessionstart`'s one-time call keeps grace_period_s=0 since
    nothing from this session exists yet.

    2026-09-29 · SECOND real bug found running the full selection
    live: the CI-seeded founder (FOUNDER_EMAILS, seeded ONCE at
    backend boot from signup_ip="127.0.0.1" — the local curl seed
    step) is a SESSION-LONG fixture meant to survive the entire
    3+ minute run, but its signup_ip also matches _TEST_IPS, so
    60s into the run this sweep deletes it too — every founder
    login after that point got a generic 401 "Invalid credentials"
    (row simply gone), cascading into dozens of unrelated failures.
    Excluding FOUNDER_EMAILS/ADMIN_EMAIL by email keeps the IP-based
    per-test sweep intact for everything else.
    """
    mongo_url = os.environ.get("MONGO_URL")
    db_name   = os.environ.get("DB_NAME")
    if not (mongo_url and db_name):
        return
    try:
        from pymongo import MongoClient
        client = MongoClient(mongo_url, serverSelectionTimeoutMS=2000)
        db = client[db_name]
        # Wipe dev_users rows created from test IPs — that's what the
        # rate-limit counter reads. Only touches rows with signup_ip
        # in _TEST_IPS so real user rows are untouched. `created_at`
        # is stored as epoch-seconds float (routers/auth.py::signup).
        # Session-long seeded accounts (founder/admin) are excluded by
        # email regardless of age — see docstring above.
        protected_emails = {
            e.strip().lower()
            for e in (
                os.environ.get("FOUNDER_EMAILS", "").split(",")
                + [os.environ.get("ADMIN_EMAIL", "")]
            )
            if e.strip()
        }
        query = {"signup_ip": {"$in": list(_TEST_IPS)}}
        if protected_emails:
            query["email"] = {"$nin": list(protected_emails)}
        if grace_period_s > 0:
            import time as _time
            query["created_at"] = {"$lt": _time.time() - grace_period_s}
        db.dev_users.delete_many(query)
        # Also clear the abuse log for those IPs (cosmetic, no
        # behaviour impact but keeps admin dashboard clean).
        db.signup_abuse_log.delete_many({"ip": {"$in": list(_TEST_IPS)}})
        client.close()
    except Exception:
        # Best-effort — a Mongo hiccup here must never break the test
        # collection phase. Individual tests that need the reset will
        # fail loud on their own if it didn't work.
        pass


def pytest_sessionstart(session):  # noqa: D401
    """Autouse: wipe signup state for the test-IP set once per session."""
    _clear_signup_state_for_test_ips()


@_pytest.fixture(autouse=True)
def clean_signup_rate_limit():
    """AUTOUSE — clear signup-count state before every test to keep
    the per-IP counter from bleeding across tests.  ~1 ms cost per
    test (single Mongo delete_many with a small indexed set).

    2026-09-29 · grace period raised from 60s to 900s: 60s was still
    too short for a MODULE-scoped fixture's signup to survive an
    entire test file/session — confirmed live in a full invariants
    run (test_iter212m190_scan_fix_quota.py's own module-scoped
    REG_EMAIL fixture got swept ~60s after it signed up, well before
    `TestAuthRegression::test_login_case_insensitive` ran later in
    the same ~4-minute session, producing the same "row deleted
    between setup and use" 401 as the founder-account bug two doors
    up). 900s comfortably covers one full invariants run (~4 min)
    while still sweeping genuinely stale rows left over from an
    earlier, long-finished CI run (hours/days old) — see
    test_regression_iter2_signup_cleanup_grace_period."""
    _clear_signup_state_for_test_ips(grace_period_s=900)
    yield


# ── 2026-08-25 — general in-memory rate-limiter isolation ────────────
#
# Separate root cause from Iter 367 above: services.rate_limiter._buckets
# is a PROCESS-WIDE in-memory dict backing every /auth/login (and other
# decorator-based) rate-limit check across the WHOLE pytest session.
# Live CI evidence (quality-gate.yml "Fitness-function invariants" job,
# commit 4a9cd8ddc321): once ~10 tests in one pytest process had each
# called a rate-limited endpoint, every subsequent test in that process
# started getting real 429s regardless of its own test's intent —
# cascading into unrelated failures/errors. Same fix philosophy as
# above: reset accumulated STATE between tests, keep the real
# production-shaped check (limits, windows, Redis-fallback logic)
# fully intact — do NOT set RATE_LIMIT_DISABLED.
@_pytest.fixture(autouse=True)
def reset_in_memory_rate_limit_buckets():
    """AUTOUSE — clear services.rate_limiter's in-memory sliding-window
    buckets before every test so one test's rate-limited calls can't
    trip a 429 in a completely unrelated test later in the same run."""
    from services.rate_limiter import reset_buckets_for_tests
    reset_buckets_for_tests()
    yield


# ── 2026-09-12 — same fix, for services.retry_guard's breakers ──────
#
# get_installation_token() / get_repo_via_installation() /
# validate_github_token() started routing through call_with_retry()
# (root-cause fix for the "GitHub unreachable" false-positive
# investigation), which means they now touch the SAME process-wide
# `_BREAKERS["github"]` singleton other retry_guard callers already
# used. A test that intentionally simulates repeated GitHub network
# failures can trip that breaker OPEN for its 60s cooldown and
# cascade BreakerOpenError into unrelated tests later in this same
# pytest session — identical failure class to the rate-limiter fix
# directly above.
@_pytest.fixture(autouse=True)
def reset_circuit_breakers():
    """AUTOUSE — reset every services.retry_guard breaker to `closed`
    before every test."""
    from services.retry_guard import reset_breakers_for_tests
    reset_breakers_for_tests()
    yield


# ── Admin Team S2 (AT1b) — legacy admin-gate compat (D15) ────────────
#
# The real gate (cto_services.auth._finish_admin_check) now requires
# EITHER a FOUNDER_EMAILS allow-list email OR an accepted
# admin_team_members row — `is_admin=True` / `tier=="founder"` alone no
# longer grant anything (D1). ~265 pre-existing tests across this suite
# construct a legacy "admin" user that way and call one of
# require_admin's delegates directly (not via a router dependency
# override, which this fixture has no effect on anyway). Rather than
# edit every one of those call sites, this autouse fixture monkeypatches
# the ONE hook `cto_services.auth._legacy_admin_bypass` — which is a
# hardcoded `return False` in shipped code, not a flag/env var (D15) —
# to restore the pre-S2 acceptance for the duration of each test.
#
# The handful of NEW Admin Team lock tests that must exercise the REAL
# strict rule opt out with `@pytest.mark.real_admin_gate`.
def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_admin_gate: run against the real Admin Team gate (no legacy "
        "is_admin/tier=='founder' bypass) — for Admin Team S2 lock tests.",
    )


@_pytest.fixture(autouse=True)
def _admin_team_s2_legacy_gate_compat(request, monkeypatch):
    if request.node.get_closest_marker("real_admin_gate"):
        yield
        return
    import cto_services.auth as _auth_mod

    def _legacy_bypass(user: dict) -> bool:
        return bool(
            user.get("is_admin") or user.get("is_founder")
            or user.get("tier") == "founder"
        )

    monkeypatch.setattr(_auth_mod, "_legacy_admin_bypass", _legacy_bypass)
    yield

