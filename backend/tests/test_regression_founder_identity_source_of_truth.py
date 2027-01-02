"""All founder-sensitive paths must use services.usage as their sole policy source."""
import pytest
from fastapi import HTTPException

FOUNDER = "teji.ss1986@gmail.com"


@pytest.mark.asyncio
async def test_user_deletion_uses_shared_founder_identity(monkeypatch):
    monkeypatch.setenv("FOUNDER_EMAILS", f"{FOUNDER},secondary@example.com")
    from services.usage import is_founder_email
    from services.user_deletion import is_founder

    assert is_founder_email(FOUNDER) is True
    assert await is_founder(FOUNDER) is True
    assert is_founder_email("SECONDARY@example.com") is True
    assert await is_founder("SECONDARY@example.com") is True
    assert await is_founder("ordinary@example.com") is False


@pytest.mark.asyncio
async def test_feature_window_uses_configured_founder_identity(monkeypatch):
    monkeypatch.setenv("FOUNDER_EMAILS", "secondary@example.com")
    from routers import feature_window

    async def current_dev(_authorization):
        return {"email": FOUNDER}

    monkeypatch.setattr(feature_window, "current_dev", current_dev)
    monkeypatch.setattr(feature_window, "get_db", lambda: None)

    # A configured/default founder passes identity authorization and reaches
    # the DB availability check; the old env-only local list returned 403.
    with pytest.raises(HTTPException) as exc:
        await feature_window.feature_window_status(authorization="Bearer test")
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_admin_delete_protects_configured_founder_with_shared_identity(monkeypatch):
    monkeypatch.setenv("FOUNDER_EMAILS", "secondary@example.com")
    from routers import admin_users
    from services import user_deletion

    class Users:
        async def find_one(self, *_args, **_kwargs):
            return {"email": FOUNDER, "name": "Founder"}

    class DB:
        dev_users = Users()

    async def require_admin(_authorization):
        return {"user_id": "admin-actor"}

    async def should_never_delete(*_args, **_kwargs):
        pytest.fail("founder deletion cascade must not run")

    monkeypatch.setattr(admin_users, "_require_admin", require_admin)
    monkeypatch.setattr(admin_users, "require_db", lambda: DB())
    monkeypatch.setattr(user_deletion, "cascade_delete_user_data", should_never_delete)

    with pytest.raises(HTTPException) as exc:
        await admin_users.admin_delete_user("founder-user", authorization="Bearer test")
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.real_admin_gate
async def test_stale_founder_flags_cannot_grant_another_account_admin_access(monkeypatch):
    """A non-allowlisted account cannot inherit owner access from stale DB flags."""
    from cto_services import auth
    from services import admin_team

    async def no_active_membership(_user_id):
        return None

    monkeypatch.setattr(admin_team, "get_active_member", no_active_membership)
    attacker = {
        "user_id": "attacker-account",
        "email": "attacker@example.com",
        "is_admin": True,
        "is_founder": True,
        "tier": "founder",
        "_row_lookup": "found",
    }
    with pytest.raises(HTTPException) as exc:
        await auth._finish_admin_check(attacker)
    assert exc.value.status_code == 403
