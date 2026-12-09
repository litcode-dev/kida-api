import pytest
from sqlalchemy import select

from app.models.user import User
from app.services import auth_service
from app.services.auth_service import (
    RESET_PREFIX, RESET_COOLDOWN_PREFIX, RESET_MAX_ATTEMPTS, REFRESH_PREFIX,
)


@pytest.fixture
def changed(monkeypatch):
    """Capture password-changed notices instead of queueing them."""
    from app.tasks import notification_tasks

    calls = []
    monkeypatch.setattr(
        notification_tasks.send_password_changed_email, "delay",
        lambda *a, **kw: calls.append(a),
    )
    return calls


@pytest.fixture
def sent(monkeypatch, changed):
    """Capture reset emails instead of queueing them."""
    from app.tasks import notification_tasks

    calls = []
    monkeypatch.setattr(
        notification_tasks.send_password_reset_email, "delay",
        lambda *a, **kw: calls.append(a),
    )
    return calls


async def _make_user(db, email="reset@test.com", password="oldpass123", **kw):
    user = User(
        email=email,
        full_name="Reset User",
        password_hash=await auth_service.hash_password(password) if password else None,
        is_verified=kw.pop("is_verified", True),
        **kw,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _forgot(client, email="reset@test.com"):
    return await client.post("/api/v1/auth/forgot-password", json={"email": email})


async def _reset(client, code, new_password="newpass123", email="reset@test.com"):
    return await client.post("/api/v1/auth/reset-password", json={
        "email": email, "code": code, "new_password": new_password,
    })


async def _login(client, password, email="reset@test.com"):
    return await client.post("/api/v1/auth/login", json={"email": email, "password": password})


@pytest.mark.asyncio
async def test_forgot_password_emails_a_code(client, db_session, fake_redis, sent):
    user = await _make_user(db_session)
    resp = await _forgot(client)
    assert resp.status_code == 200
    code = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    assert code.isdigit() and len(code) == 6
    assert sent == [(str(user.id), code, auth_service.RESET_CODE_TTL_MINUTES)]


@pytest.mark.asyncio
async def test_forgot_password_unknown_email_is_generic(client, db_session, sent):
    await _make_user(db_session)
    known = await _forgot(client)
    unknown = await _forgot(client, email="nobody@test.com")
    assert unknown.status_code == known.status_code == 200
    assert unknown.json() == known.json()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_forgot_password_cooldown_is_silent(client, db_session, fake_redis, sent):
    await _make_user(db_session)
    await _forgot(client)
    again = await _forgot(client)
    assert again.status_code == 200
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_forgot_password_skips_suspended_accounts(client, db_session, sent):
    await _make_user(db_session, is_suspended=True)
    resp = await _forgot(client)
    assert resp.status_code == 200
    assert sent == []


@pytest.mark.asyncio
async def test_reset_password_then_login(client, db_session, fake_redis, sent):
    user = await _make_user(db_session)
    await auth_service.store_refresh_token(fake_redis, "old-session", str(user.id))
    await _forgot(client)
    code = fake_redis.store[f"{RESET_PREFIX}{user.id}"]

    resp = await _reset(client, code)
    assert resp.status_code == 200
    # Code is single-use and every old session is gone.
    assert f"{RESET_PREFIX}{user.id}" not in fake_redis.store
    assert f"{REFRESH_PREFIX}old-session" not in fake_redis.store

    assert (await _login(client, "oldpass123")).status_code == 401
    assert (await _login(client, "newpass123")).status_code == 200
    assert (await _reset(client, code)).status_code == 400


@pytest.mark.asyncio
async def test_reset_password_sends_changed_notice(client, db_session, fake_redis, sent, changed):
    user = await _make_user(db_session)
    await _forgot(client)
    code = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    wrong = "000000" if code != "000000" else "111111"
    await _reset(client, wrong)
    assert changed == []
    assert (await _reset(client, code)).status_code == 200
    assert changed == [(str(user.id),)]


@pytest.mark.asyncio
async def test_reset_password_survives_a_dead_broker(client, db_session, fake_redis, sent, monkeypatch):
    from app.tasks import notification_tasks

    def boom(*a, **kw):
        raise ConnectionError("broker down")

    user = await _make_user(db_session)
    await _forgot(client)
    code = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    monkeypatch.setattr(notification_tasks.send_password_changed_email, "delay", boom)
    assert (await _reset(client, code)).status_code == 200
    assert (await _login(client, "newpass123")).status_code == 200


def test_password_changed_email_templates():
    from app.services.email_service import password_changed_html, password_changed_text

    assert "Ada" in password_changed_html("Ada") and "signed out" in password_changed_html("Ada")
    assert password_changed_text("Ada").startswith("Hi Ada,")


@pytest.mark.asyncio
async def test_reset_password_wrong_code(client, db_session, fake_redis, sent):
    user = await _make_user(db_session)
    await _forgot(client)
    real = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    wrong = "000000" if real != "000000" else "111111"
    assert (await _reset(client, wrong)).status_code == 400
    assert (await _login(client, "oldpass123")).status_code == 200


@pytest.mark.asyncio
async def test_reset_code_burned_after_too_many_attempts(client, db_session, fake_redis, sent):
    user = await _make_user(db_session)
    await _forgot(client)
    real = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(RESET_MAX_ATTEMPTS):
        assert (await _reset(client, wrong)).status_code == 400
    # Even the right code no longer works.
    assert (await _reset(client, real)).status_code == 400


@pytest.mark.asyncio
async def test_new_code_resets_attempt_counter(client, db_session, fake_redis, sent):
    user = await _make_user(db_session)
    await _forgot(client)
    real = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(RESET_MAX_ATTEMPTS - 1):
        await _reset(client, wrong)
    fake_redis.store.pop(f"{RESET_COOLDOWN_PREFIX}{user.id}")
    await _forgot(client)
    fresh = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    wrong = "000000" if fresh != "000000" else "111111"
    await _reset(client, wrong)
    assert (await _reset(client, fresh)).status_code == 200


@pytest.mark.asyncio
async def test_reset_password_validates_input(client, db_session, sent):
    await _make_user(db_session)
    assert (await _reset(client, "abc")).status_code == 422
    assert (await _reset(client, "123456", new_password="short")).status_code == 422


@pytest.mark.asyncio
async def test_reset_password_verifies_unverified_account(client, db_session, fake_redis, sent):
    user = await _make_user(db_session, is_verified=False)
    await _forgot(client)
    code = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    assert (await _reset(client, code)).status_code == 200
    assert (await _login(client, "newpass123")).status_code == 200


@pytest.mark.asyncio
async def test_oauth_only_account_can_set_a_password(client, db_session, fake_redis, sent):
    user = await _make_user(
        db_session, password=None, oauth_provider="google", oauth_provider_id="g-1",
    )
    await _forgot(client)
    code = fake_redis.store[f"{RESET_PREFIX}{user.id}"]
    assert (await _reset(client, code)).status_code == 200
    refreshed = await db_session.scalar(
        select(User).where(User.id == user.id).execution_options(populate_existing=True)
    )
    assert refreshed.password_hash and refreshed.oauth_provider == "google"
    assert (await _login(client, "newpass123")).status_code == 200
