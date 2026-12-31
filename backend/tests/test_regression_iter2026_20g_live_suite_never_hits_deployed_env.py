"""Regression: the live-server quota suite must never touch the deployed backend by default.

Root cause of the red source_of_truth trip-wire lane (main, 2026-12-30): at
IMPORT time test_iter212m190_scan_fix_quota.py read REACT_APP_BACKEND_URL
(frontend/.env = the deployed backend) and POSTed a signup there. The 404
aborted collection, so the 15 founder-directed source_of_truth contract
tests never ran in CI at all.
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
TARGET = BACKEND / "tests" / "test_iter212m190_scan_fix_quota.py"
PROD = "https://prod.invalid"
STAGING = "https://staging.invalid"


def _import_fresh(name="_m190_probe"):
    spec = importlib.util.spec_from_file_location(name, TARGET)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    status_code = 200
    text = "{}"

    def json(self):
        return {"token": "t", "user": {"user_id": "u"}}


def _net_spy(monkeypatch):
    import pymongo
    import requests
    calls = []

    def _rec(*a, **k):
        calls.append((a[0] if a else k.get("url", ""), k))
        return _Resp()

    for verb in ("post", "get", "put", "delete", "request"):
        monkeypatch.setattr(requests, verb, _rec)
    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: _FakeMongo())
    return calls


class _FakeMongo:
    def __getitem__(self, _):
        return self

    def __getattr__(self, _):
        return self

    def delete_many(self, *a, **k):
        return None

    delete_one = delete_many


def test_default_import_skips_and_sends_zero_requests_even_if_prod_url_is_set(monkeypatch):
    monkeypatch.delenv("ORA_LIVE_TEST_URL", raising=False)
    monkeypatch.setenv("REACT_APP_BACKEND_URL", PROD)  # the old trigger
    calls = _net_spy(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        _import_fresh()
    assert calls == []  # nothing was sent anywhere, least of all to the deployed env


def test_opt_in_targets_only_the_named_url(monkeypatch):
    monkeypatch.setenv("ORA_LIVE_TEST_URL", STAGING + "/")
    monkeypatch.setenv("REACT_APP_BACKEND_URL", PROD)
    calls = _net_spy(monkeypatch)
    mod = _import_fresh("_m190_probe_optin")
    assert mod.API == f"{STAGING}/api/aurem-dev"
    assert calls and all(str(c[0]).startswith(STAGING) for c in calls)
    assert not any(PROD in str(c[0]) for c in calls)


def test_blank_opt_in_is_not_an_opt_in(monkeypatch):
    monkeypatch.setenv("ORA_LIVE_TEST_URL", "   ")
    calls = _net_spy(monkeypatch)
    with pytest.raises(pytest.skip.Exception):
        _import_fresh("_m190_probe_blank")
    assert calls == []


def test_collecting_the_suite_does_not_abort_the_source_of_truth_lane():
    """Real pytest collection: no ERROR for the quota suite and the marked trip-wires are collected."""
    env = {k: v for k, v in __import__("os").environ.items() if k != "ORA_LIVE_TEST_URL"}
    env["REACT_APP_BACKEND_URL"] = PROD
    marked = sorted(p.name for p in (BACKEND / "tests").glob("*.py")
                    if "pytest.mark.source_of_truth" in p.read_text(errors="ignore"))
    assert marked, "no source_of_truth tests found - the lane would be empty"
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "-m", "source_of_truth or not source_of_truth", "tests/test_iter212m190_scan_fix_quota.py",
         *[f"tests/{n}" for n in marked]],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=240, check=False)
    text = out.stdout + out.stderr
    assert "ERROR collecting" not in text, text[-800:]
    assert not any(ln.startswith("ERROR") for ln in text.splitlines()), text[-800:]
    assert out.returncode in (0, 5), text[-800:]
