"""Admins adding accounts: who may grant which role, and the invitation."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.models.user import User, UserRole
from app.services import auth_service
from app.services.auth_service import RESET_PREFIX, create_access_token

URL = "/api/v1/admin/users"


@pytest.fixture(autouse=True)
def invited(monkeypatch):
    """Capture invitation emails instead of queueing them."""
    from app.tasks import notification_tasks

    calls = []
    monkeypatch.setattr(
        notification_tasks.send_account_invitation_email, "delay",
        lambda *a, **kw: calls.append(a),
    )
    for task in ("send_password_reset_email", "send_password_changed_email"):
        monkeypatch.setattr(
            getattr(notification_tasks, task), "delay", lambda *a, **kw: None
        )
    return calls


async def _make_user(db, role=UserRole.user, email=None):
    user = User(
        id=uuid.uuid4(),
        email=email or f"{uuid.uuid4().hex}@kidamail.com",
        full_name="Existing",
        role=role,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


async def _add(client, actor, **overrides):
    body = {"full_name": "Ada Lovelace", "email": "ada@kidamail.com", **overrides}
    return await client.post(URL, json=body, headers=_headers(actor))


@pytest.mark.asyncio
async def test_admin_adds_a_user_who_is_invited(client, db_session, invited):
    admin = await _make_user(db_session, UserRole.admin)

    resp = await _add(client, admin, full_name="  Ada Lovelace ")

    assert resp.status_code == 201
    data = resp.json()["data"]
    assert data["email"] == "ada@kidamail.com"
    assert data["full_name"] == "Ada Lovelace"
    assert data["role"] == "user"
    assert data["is_verified"] is False
    user = await db_session.get(User, uuid.UUID(data["id"]))
    assert user.password_hash is None
    assert invited == [(data["id"],)]


@pytest.mark.asyncio
@pytest.mark.parametrize("actor, role, expected", [
    (UserRole.admin, "producer", 201),
    (UserRole.admin, "admin", 403),
    (UserRole.admin, "super_admin", 403),
    (UserRole.super_admin, "admin", 201),
    (UserRole.super_admin, "super_admin", 403),
    (UserRole.producer, "user", 403),
    (UserRole.user, "user", 403),
])
async def test_roles_follow_rank(client, db_session, invited, actor, role, expected):
    caller = await _make_user(db_session, actor)

    resp = await _add(client, caller, role=role)

    assert resp.status_code == expected
    created = await db_session.scalar(
        select(User).where(User.email == "ada@kidamail.com")
    )
    if expected == 201:
        assert created.role.value == role
    else:
        assert created is None
        assert invited == []


@pytest.mark.asyncio
async def test_existing_email_conflicts_whatever_its_case(client, db_session, invited):
    admin = await _make_user(db_session, UserRole.admin)
    await _make_user(db_session, email="Ada@kidamail.com")

    resp = await _add(client, admin, email="aDA@kidamail.com")

    assert resp.status_code == 409
    assert resp.json()["message"] == "Email already registered"
    assert invited == []
    assert await db_session.scalar(select(func.count()).select_from(User)) == 2


@pytest.mark.asyncio
async def test_email_is_stored_lowercase(client, db_session):
    admin = await _make_user(db_session, UserRole.admin)

    resp = await _add(client, admin, email="Ada.L@KidaMail.com")

    assert resp.json()["data"]["email"] == "ada.l@kidamail.com"


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"email": "not-an-email"},
    {"email": "ada@example.com"},
    {"full_name": "   "},
    {"full_name": "x" * 256},
    {"role": "owner"},
])
async def test_bad_input_is_rejected(client, db_session, overrides):
    admin = await _make_user(db_session, UserRole.admin)

    assert (await _add(client, admin, **overrides)).status_code == 422


@pytest.mark.asyncio
async def test_failed_invitation_still_adds_the_user_and_says_so(
    client, db_session, monkeypatch
):
    from app.tasks import notification_tasks

    def _down(*a, **kw):
        raise ConnectionError("broker down")

    monkeypatch.setattr(
        notification_tasks.send_account_invitation_email, "delay", _down
    )
    admin = await _make_user(db_session, UserRole.admin)

    resp = await _add(client, admin)

    assert resp.status_code == 201
    assert "could not be sent" in resp.json()["message"]


@pytest.mark.asyncio
async def test_invited_user_sets_a_password_and_logs_in(client, db_session, fake_redis):
    admin = await _make_user(db_session, UserRole.admin)
    email = "ada@kidamail.com"
    uid = (await _add(client, admin)).json()["data"]["id"]

    login = {"email": email, "password": "newpass123"}
    assert (await client.post("/api/v1/auth/login", json=login)).status_code == 401

    await client.post("/api/v1/auth/forgot-password", json={"email": email})
    reset = await client.post("/api/v1/auth/reset-password", json={
        "email": email, "code": fake_redis.store[f"{RESET_PREFIX}{uid}"],
        "new_password": "newpass123",
    })
    assert reset.status_code == 200
    assert (await client.post("/api/v1/auth/login", json=login)).status_code == 200


@pytest.mark.asyncio
async def test_unverified_sweep_leaves_invited_users(client, db_session):
    admin = await _make_user(db_session, UserRole.admin)
    uid = (await _add(client, admin)).json()["data"]["id"]

    result = await auth_service.purge_unverified_accounts(
        db_session, timedelta(hours=72), now=datetime.now(timezone.utc) + timedelta(days=30)
    )

    assert result["deleted"] == 0
    assert await db_session.get(User, uuid.UUID(uid)) is not None


def test_invitation_email_explains_the_first_sign_in_and_escapes_the_name():
    from app.services.email_service import (
        account_invitation_html, account_invitation_text,
    )

    html = account_invitation_html("<b>Ada</b>", "ada@kidamail.com")
    text = account_invitation_text("Ada", "ada@kidamail.com")

    assert "<b>Ada</b>" not in html
    for body in (html, text):
        assert "Forgot password" in body
        assert "ada@kidamail.com" in body
