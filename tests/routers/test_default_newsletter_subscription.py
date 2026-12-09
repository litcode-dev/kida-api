"""Registered users are subscribed to the newsletter by default once verified."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from app.models.newsletter import NewsletterSubscriber
from app.models.user import User, UserRole
from app.schemas.broadcast import BroadcastAudience
from app.services import auth_service, broadcast_service
from app.services.auth_service import RESET_PREFIX, VERIFY_PREFIX


async def _register(client, email="new@test.com", password="password123", full_name="New User"):
    return await client.post("/api/v1/auth/register", json={
        "email": email,
        "password": password,
        "full_name": full_name,
    })


@pytest.mark.asyncio
async def test_unverified_registration_does_not_subscribe_yet(client, db_session):
    resp = await _register(client, email="pending@test.com")
    assert resp.status_code == 200

    row = await db_session.scalar(
        select(NewsletterSubscriber).where(NewsletterSubscriber.email == "pending@test.com")
    )
    assert row is None


@pytest.mark.asyncio
async def test_verify_email_subscribes_user_by_default(client, db_session, fake_redis):
    reg = await _register(client, email="Alice@Test.com")
    user_id = reg.json()["data"]["id"]
    code = fake_redis.store[f"{VERIFY_PREFIX}{user_id}"]

    verify = await client.post("/api/v1/auth/verify-email", json={
        "email": "Alice@Test.com", "code": code,
    })
    assert verify.status_code == 200
    assert verify.json()["data"]["subscribed_to_newsletter"] is True

    row = await db_session.scalar(
        select(NewsletterSubscriber).where(NewsletterSubscriber.email == "alice@test.com")
    )
    assert row is not None and row.is_active is True

    # Appears in the subscribers broadcast audience immediately.
    recipients = await broadcast_service.resolve_recipients(
        db_session, BroadcastAudience.subscribers
    )
    assert recipients == ["alice@test.com"]

    login = await client.post("/api/v1/auth/login", json={
        "email": "Alice@Test.com", "password": "password123",
    })
    assert login.status_code == 200
    assert login.json()["data"]["subscribed_to_newsletter"] is True


@pytest.mark.asyncio
async def test_verify_email_respects_prior_unsubscribe(client, db_session, fake_redis):
    db_session.add(NewsletterSubscriber(
        email="optedout@test.com",
        is_active=False,
        unsubscribed_at=datetime.now(timezone.utc),
    ))
    await db_session.commit()

    reg = await _register(client, email="optedout@test.com")
    user_id = reg.json()["data"]["id"]
    code = fake_redis.store[f"{VERIFY_PREFIX}{user_id}"]

    verify = await client.post("/api/v1/auth/verify-email", json={
        "email": "optedout@test.com", "code": code,
    })
    assert verify.status_code == 200
    assert verify.json()["data"]["subscribed_to_newsletter"] is False

    row = await db_session.scalar(
        select(NewsletterSubscriber).where(NewsletterSubscriber.email == "optedout@test.com")
    )
    assert row is not None and row.is_active is False


@pytest.mark.asyncio
async def test_oauth_signup_subscribes_user_by_default(client, db_session):
    user_info = {"email": "oauth@test.com", "name": "OAuth User", "sub": "g-sub-1"}
    with patch("app.services.oauth_service.get_google_user_info", new=AsyncMock(return_value=user_info)):
        resp = await client.post("/api/v1/auth/oauth/google/token", json={"access_token": "tok"})

    assert resp.status_code == 200
    assert resp.json()["data"]["subscribed_to_newsletter"] is True

    row = await db_session.scalar(
        select(NewsletterSubscriber).where(NewsletterSubscriber.email == "oauth@test.com")
    )
    assert row is not None and row.is_active is True


@pytest.mark.asyncio
async def test_oauth_signup_respects_prior_unsubscribe(client, db_session):
    db_session.add(NewsletterSubscriber(
        email="oauth-optout@test.com",
        is_active=False,
        unsubscribed_at=datetime.now(timezone.utc),
    ))
    await db_session.commit()

    user_info = {"email": "oauth-optout@test.com", "name": "OAuth User", "sub": "g-sub-2"}
    with patch("app.services.oauth_service.get_google_user_info", new=AsyncMock(return_value=user_info)):
        resp = await client.post("/api/v1/auth/oauth/google/token", json={"access_token": "tok"})

    assert resp.status_code == 200
    assert resp.json()["data"]["subscribed_to_newsletter"] is False


@pytest.mark.asyncio
async def test_oauth_linking_unverified_account_subscribes_user(client, db_session):
    await _register(client, email="linkme@test.com")
    user_info = {"email": "linkme@test.com", "name": "Link Me", "sub": "g-sub-3"}
    with patch("app.services.oauth_service.get_google_user_info", new=AsyncMock(return_value=user_info)):
        resp = await client.post("/api/v1/auth/oauth/google/token", json={"access_token": "tok"})

    assert resp.status_code == 200
    assert resp.json()["data"]["subscribed_to_newsletter"] is True


@pytest.mark.asyncio
async def test_password_reset_verifying_account_subscribes_user(
    client, db_session, fake_redis, monkeypatch
):
    from app.tasks import notification_tasks

    monkeypatch.setattr(notification_tasks.send_password_reset_email, "delay", lambda *a, **kw: None)
    monkeypatch.setattr(notification_tasks.send_password_changed_email, "delay", lambda *a, **kw: None)

    reg = await _register(client, email="resetverify@test.com")
    user_id = reg.json()["data"]["id"]

    await client.post("/api/v1/auth/forgot-password", json={"email": "resetverify@test.com"})
    code = fake_redis.store[f"{RESET_PREFIX}{user_id}"]
    reset = await client.post("/api/v1/auth/reset-password", json={
        "email": "resetverify@test.com", "code": code, "new_password": "newpassword123",
    })
    assert reset.status_code == 200

    row = await db_session.scalar(
        select(NewsletterSubscriber).where(NewsletterSubscriber.email == "resetverify@test.com")
    )
    assert row is not None and row.is_active is True


@pytest.mark.asyncio
async def test_user_can_unsubscribe_after_default_subscription(client, db_session, fake_redis):
    reg = await _register(client, email="leave@test.com")
    user_id = reg.json()["data"]["id"]
    code = fake_redis.store[f"{VERIFY_PREFIX}{user_id}"]
    await client.post("/api/v1/auth/verify-email", json={"email": "leave@test.com", "code": code})

    with patch("app.routers.newsletter.send_email", new=AsyncMock()):
        unsub = await client.post("/api/v1/newsletter/unsubscribe", json={"email": "leave@test.com"})
    assert unsub.status_code == 200

    login = await client.post("/api/v1/auth/login", json={
        "email": "leave@test.com", "password": "password123",
    })
    assert login.status_code == 200
    assert login.json()["data"]["subscribed_to_newsletter"] is False
    assert await broadcast_service.resolve_recipients(db_session, BroadcastAudience.all) == []


@pytest.mark.asyncio
async def test_backfill_sql_subscribes_only_existing_verified_users(db_session):
    """Verify the data migration query handles verified, unverified, active, and opted-out users."""
    db_session.add_all([
        User(email="Verified@Test.com", full_name="V", password_hash="x", role=UserRole.user, is_verified=True),
        User(email="unverified@test.com", full_name="U", password_hash="x", role=UserRole.user, is_verified=False),
        User(email="already@test.com", full_name="A", password_hash="x", role=UserRole.user, is_verified=True),
        User(email="optout@test.com", full_name="O", password_hash="x", role=UserRole.user, is_verified=True),
    ])
    db_session.add_all([
        NewsletterSubscriber(email="already@test.com", is_active=True),
        NewsletterSubscriber(email="optout@test.com", is_active=False, unsubscribed_at=datetime.now(timezone.utc)),
    ])
    await db_session.commit()

    await db_session.execute(
        text(
            """
            INSERT INTO newsletter_subscribers (id, email, is_active, subscribed_at)
            SELECT DISTINCT ON (lower(trim(u.email)))
                gen_random_uuid(),
                lower(trim(u.email)),
                true,
                COALESCE(u.created_at, now())
            FROM users AS u
            WHERE u.is_verified IS TRUE
              AND NOT EXISTS (
                  SELECT 1
                  FROM newsletter_subscribers AS ns
                  WHERE lower(ns.email) = lower(trim(u.email))
              )
            ORDER BY lower(trim(u.email)), u.created_at ASC
            ON CONFLICT (email) DO NOTHING
            """
        )
    )
    await db_session.commit()

    rows = {
        r.email: r.is_active
        for r in (await db_session.scalars(select(NewsletterSubscriber))).all()
    }
    assert rows == {
        "verified@test.com": True,
        "already@test.com": True,
        "optout@test.com": False,
    }
