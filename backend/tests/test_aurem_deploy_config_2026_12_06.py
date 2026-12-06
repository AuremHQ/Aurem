"""Admin-managed Aurem Deploy settings (services/aurem_deploy_config.py).

The admin can store the deployer API URL + key and switch Deploy on/off for users.
Env stays the stronger source; the key is encrypted at rest; nothing here returns the key.
"""
from __future__ import annotations

import json
import os

import httpx
import pytest

os.environ.setdefault("JWT_SECRET", "config-test-import-placeholder-xxxxxxxx")

from services import aurem_deploy_client as client
from services import aurem_deploy_config as cfg
from tests._aio_mongomock import AsyncMongoDB

KEY = "adk_ADMIN_STORED_KEY_0123456789abcdef"
ENV_KEY = "adk_ENV_KEY_ffffffffffffffffffffffff"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("AUREM_DEPLOY_API_KEY", raising=False)
    monkeypatch.delenv("AUREM_DEPLOY_API_URL", raising=False)
    monkeypatch.delenv("AUREM_DEPLOY_CONFIG_KEY", raising=False)
    monkeypatch.setenv("JWT_SECRET", "config-test-secret-aaaaaaaaaaaaaaaaaaaa")
    client.clear_runtime_config()
    cfg.invalidate()
    yield
    client.clear_runtime_config()
    cfg.invalidate()


@pytest.fixture
def db():
    return AsyncMongoDB("cfg")


# ── validators ───────────────────────────────────────────────────────
@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:8900", "http://127.0.0.1:8900"),
    ("http://100.126.216.73", "http://100.126.216.73"),
    ("http://100.126.216.73/", "http://100.126.216.73"),
    ("https://www.deploy.auremcto.com/api", "https://www.deploy.auremcto.com/api"),
    ("  https://deploy.example.com  ", "https://deploy.example.com"),
])
def test_validate_api_url_accepts(url, expected):
    assert cfg.validate_api_url(url) == expected


@pytest.mark.parametrize("url", [
    "", "   ", None, 5, [], "ftp://deploy.example.com", "javascript:alert(1)", "file:///etc/passwd", "//deploy.example.com",
    "http://", "not a url", "http://user:pw@deploy.example.com", "http://deploy.example.com?x=1",
    "http://deploy.example.com#f", "http://dep loy.example.com", "http://deploy.example.com\\@evil.io",
    "http://deploy.example.com/\n", "https://" + "a" * 250 + ".com",
    # server-side-request-forgery targets
    "http://169.254.169.254", "http://169.254.169.254:80/latest/meta-data", "http://[fe80::1]/", "http://0.0.0.0:8900",
    "http://224.0.0.1", "http://metadata.google.internal", "http://metadata", "http://[::]/", "http://[ff02::1]/",
    # numeric-host encodings of the metadata address
    "http://2852039166", "http://0xA9FEA9FE", "http://0251.0376.0251.0376", "http://169.254.43518",
])
def test_validate_api_url_rejects(url):
    with pytest.raises(ValueError):
        cfg.validate_api_url(url)


@pytest.mark.parametrize("key", ["adk_" + "a" * 32, "x" * 8, "A1_-.~" * 20, "k" * 512])
def test_validate_api_key_accepts(key):
    assert cfg.validate_api_key(key) == key


@pytest.mark.parametrize("key", [
    "", None, 5, "short", "k" * 513, "has space", "Bearer abc12345", "line\nbreak12345", "tab\there1234",
    "nul\x00byte1234", "ünïcode-key-1234", "key\r\nX-Evil: 1", "quote\"key12345",
])
def test_validate_api_key_rejects(key):
    with pytest.raises(ValueError):
        cfg.validate_api_key(key)


# ── encryption at rest ───────────────────────────────────────────────
def test_encrypt_roundtrip_and_hides_plaintext():
    tok = cfg.encrypt_key(KEY)
    assert KEY not in tok and tok != cfg.encrypt_key(KEY)  # random IV each time
    assert cfg.decrypt_key(tok) == KEY


def test_decrypt_with_another_secret_or_garbage_is_none(monkeypatch):
    tok = cfg.encrypt_key(KEY)
    monkeypatch.setenv("JWT_SECRET", "a-completely-different-secret-bbbbbbbbbb")
    assert cfg.decrypt_key(tok) is None
    for junk in ("", "not-a-token", None, 5, "gAAAA" + "x" * 40):
        assert cfg.decrypt_key(junk) is None


def test_dedicated_config_key_wins_over_jwt_secret(monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_CONFIG_KEY", "dedicated-config-secret-cccccccccccccccc")
    tok = cfg.encrypt_key(KEY)
    monkeypatch.delenv("AUREM_DEPLOY_CONFIG_KEY")
    assert cfg.decrypt_key(tok) is None  # needed the dedicated secret
    monkeypatch.setenv("AUREM_DEPLOY_CONFIG_KEY", "dedicated-config-secret-cccccccccccccccc")
    assert cfg.decrypt_key(tok) == KEY


def test_encrypt_without_any_secret_refuses(monkeypatch):
    monkeypatch.delenv("JWT_SECRET")
    with pytest.raises(cfg.NoEncryptionSecret):
        cfg.encrypt_key(KEY)


def test_key_last4():
    assert cfg.key_last4(KEY) == KEY[-4:]


# ── load / save ──────────────────────────────────────────────────────
async def test_nothing_configured(db):
    snap = await cfg.load(db)
    assert snap["configured"] is False and snap["available"] is False and snap["source"] == "none"
    assert client.is_configured() is False


async def test_env_key_makes_it_available_and_reports_env_source(db, monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", ENV_KEY)
    snap = await cfg.load(db)
    assert snap["configured"] and snap["available"] and snap["source"] == "env" and snap["enabled"] is True


async def test_admin_save_stores_encrypted_key_and_switches_the_client_on(db):
    snap = await cfg.save(db, admin_id="adm1", api_url="http://100.126.216.73", api_key=KEY, enabled=True)
    assert snap["source"] == "admin" and snap["available"] is True and snap["key_last4"] == KEY[-4:]
    assert snap["api_url"] == "http://100.126.216.73" and snap["updated_by"] == "adm1"
    raw = await db.aurem_deploy_settings.find_one({"_id": "global"})
    assert KEY not in json.dumps(raw, default=str)
    assert cfg.decrypt_key(raw["api_key_enc"]) == KEY
    assert client.is_configured() is True and client.base_url() == "http://100.126.216.73"


async def test_the_admin_key_is_really_what_gets_sent_to_the_deployer(db):
    await cfg.save(db, admin_id="adm1", api_url="http://deployer.test", api_key=KEY, enabled=True)
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200, json=[])

    client._TRANSPORT = httpx.MockTransport(handler)
    try:
        await client.list_projects()
    finally:
        client._TRANSPORT = None
    assert seen[0].headers["authorization"] == f"Bearer {KEY}" and str(seen[0].url).startswith("http://deployer.test/")


async def test_snapshot_never_contains_the_key_or_ciphertext(db):
    snap = await cfg.save(db, admin_id="a", api_url="http://127.0.0.1:8900", api_key=KEY, enabled=True)
    blob = json.dumps(snap, default=str)
    assert KEY not in blob and "api_key_enc" not in blob and "gAAAA" not in blob
    again = json.dumps(await cfg.load(db, force=True), default=str)
    assert KEY not in again and "gAAAA" not in again


async def test_partial_save_keeps_the_stored_key_and_url(db):
    await cfg.save(db, admin_id="a", api_url="http://127.0.0.1:8900", api_key=KEY, enabled=True)
    snap = await cfg.save(db, admin_id="b", enabled=False)
    assert snap["enabled"] is False and snap["available"] is False and snap["key_last4"] == KEY[-4:]
    assert snap["api_url"] == "http://127.0.0.1:8900" and snap["updated_by"] == "b"
    snap = await cfg.save(db, admin_id="b", enabled=True)
    assert snap["available"] is True
    assert client.is_configured() is True


async def test_switching_off_turns_the_client_off_even_with_an_env_key(db, monkeypatch):
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", ENV_KEY)
    snap = await cfg.save(db, admin_id="a", enabled=False)
    assert snap["source"] == "env" and snap["enabled"] is False and snap["available"] is False
    assert client.is_configured() is False  # admin kill switch beats env


async def test_env_key_and_url_win_over_stored_ones(db, monkeypatch):
    await cfg.save(db, admin_id="a", api_url="http://stored.test", api_key=KEY, enabled=True)
    monkeypatch.setenv("AUREM_DEPLOY_API_KEY", ENV_KEY)
    monkeypatch.setenv("AUREM_DEPLOY_API_URL", "http://env.test")
    snap = await cfg.load(db, force=True)
    assert snap["source"] == "env" and snap["api_url"] == "http://env.test" and snap["url_source"] == "env"
    seen = []
    client._TRANSPORT = httpx.MockTransport(lambda r: (seen.append(r), httpx.Response(200, json=[]))[1])
    try:
        await client.list_projects()
    finally:
        client._TRANSPORT = None
    assert seen[0].headers["authorization"] == f"Bearer {ENV_KEY}" and seen[0].url.host == "env.test"


async def test_clear_key_removes_it_and_turns_deploy_off(db):
    await cfg.save(db, admin_id="a", api_url="http://127.0.0.1:8900", api_key=KEY, enabled=True)
    snap = await cfg.clear_key(db, admin_id="a")
    assert snap["configured"] is False and snap["available"] is False and snap["key_last4"] is None
    raw = await db.aurem_deploy_settings.find_one({"_id": "global"})
    assert "api_key_enc" not in raw and "key_last4" not in raw
    assert client.is_configured() is False


async def test_a_stored_key_that_cannot_be_decrypted_is_reported_not_used(db, monkeypatch):
    await cfg.save(db, admin_id="a", api_url="http://127.0.0.1:8900", api_key=KEY, enabled=True)
    monkeypatch.setenv("JWT_SECRET", "rotated-secret-dddddddddddddddddddd")
    cfg.invalidate()
    snap = await cfg.load(db)
    assert snap["configured"] is False and snap["available"] is False and snap["key_unreadable"] is True
    assert client.is_configured() is False


@pytest.mark.parametrize("bad", [
    {"api_url": "http://169.254.169.254"}, {"api_url": "ftp://x"}, {"api_key": "short"}, {"api_key": "has space in it"},
    {"api_key": "k\r\nX-Evil: 1 aaaaaaaa"}, {"api_url": 5}, {"api_key": 5}, {"enabled": "yes"}, {"enabled": 1},
])
async def test_invalid_input_is_rejected_and_stores_nothing(db, bad):
    with pytest.raises(ValueError):
        await cfg.save(db, admin_id="a", **bad)
    assert await db.aurem_deploy_settings.find_one({"_id": "global"}) is None
    assert client.is_configured() is False


async def test_save_with_nothing_to_change_is_rejected(db):
    with pytest.raises(ValueError):
        await cfg.save(db, admin_id="a")


async def test_operator_injection_in_values_is_just_rejected(db):
    for bad in ({"api_key": {"$ne": ""}}, {"api_url": {"$gt": ""}}, {"enabled": {"$ne": False}}):
        with pytest.raises(ValueError):
            await cfg.save(db, admin_id="a", **bad)
    assert await db.aurem_deploy_settings.find_one({"_id": "global"}) is None


async def test_load_is_cached_and_save_refreshes(db, monkeypatch):
    calls = {"n": 0}
    real = db.aurem_deploy_settings

    class Counting:
        def __getattr__(self, name):
            fn = getattr(real, name)

            async def wrapped(*a, **k):
                if name == "find_one":
                    calls["n"] += 1
                return await fn(*a, **k)

            return wrapped

    class DB:
        def __getattr__(self, name):
            return Counting() if name == "aurem_deploy_settings" else getattr(db, name)

    wrapped_db = DB()
    await cfg.load(wrapped_db)
    await cfg.load(wrapped_db)
    await cfg.load(wrapped_db)
    assert calls["n"] == 1
    await cfg.save(wrapped_db, admin_id="a", api_url="http://127.0.0.1:8900", api_key=KEY, enabled=True)
    assert (await cfg.load(wrapped_db))["available"] is True
    cfg.invalidate()
    await cfg.load(wrapped_db)
    assert calls["n"] >= 2


async def test_cache_expires(db, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(cfg.time, "monotonic", lambda: clock["t"])
    assert (await cfg.load(db))["enabled"] is True
    await db.aurem_deploy_settings.insert_one({"_id": "global", "enabled": False})
    assert (await cfg.load(db))["enabled"] is True        # still served from the cache
    clock["t"] += cfg.CACHE_TTL_S + 1
    assert (await cfg.load(db))["enabled"] is False       # expired: re-read from the database


async def test_is_available_helper(db):
    assert await cfg.is_available(db) is False
    await cfg.save(db, admin_id="a", api_url="http://127.0.0.1:8900", api_key=KEY, enabled=True)
    assert await cfg.is_available(db) is True
    await cfg.save(db, admin_id="a", enabled=False)
    assert await cfg.is_available(db) is False


async def test_a_corrupt_settings_document_does_not_crash_load(db):
    await db.aurem_deploy_settings.insert_one({"_id": "global", "enabled": "maybe", "api_url": 5, "api_key_enc": 7,
                                               "key_last4": {"x": 1}, "updated_by": ["x"]})
    snap = await cfg.load(db)
    assert snap["available"] is False and isinstance(snap["updated_by"], (str, type(None)))


# ── client runtime override (the part the client owns) ───────────────
def test_runtime_config_is_used_only_when_env_is_empty():
    client.set_runtime_config(api_key=KEY, api_url="http://rt.test", enabled=True)
    assert client.is_configured() and client.base_url() == "http://rt.test"
    os.environ["AUREM_DEPLOY_API_KEY"] = ENV_KEY
    try:
        assert client._api_key() == ENV_KEY
    finally:
        del os.environ["AUREM_DEPLOY_API_KEY"]
    assert client._api_key() == KEY


def test_runtime_disabled_makes_the_client_unconfigured_everywhere():
    client.set_runtime_config(api_key=KEY, api_url=None, enabled=False)
    assert client.is_configured() is False
    with pytest.raises(client.AuremDeployNotConfigured):
        client._api_key()


def test_clear_runtime_config_resets():
    client.set_runtime_config(api_key=KEY, api_url="http://rt.test", enabled=False)
    client.clear_runtime_config()
    assert client.is_configured() is False and client.base_url() == client.DEFAULT_BASE_URL
