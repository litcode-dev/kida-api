import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from sqlalchemy import select, func

from app.models.app_download_request import AppDownloadRequest
from app.services import app_download_service, s3_service
from app.exceptions import AppError, NotFoundError


@pytest.mark.asyncio
async def test_create_request_sets_3_day_expiry(db_session):
    req = await app_download_service.create_request(db_session, "user@test.com", "macos")
    assert req.token
    assert req.os == "macos"
    delta = req.expires_at - datetime.now(timezone.utc)
    assert timedelta(days=2, hours=23) < delta <= timedelta(days=3)


def test_build_download_link(monkeypatch):
    from app.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "api_base_url", "https://api.example/")
    link = app_download_service.build_download_link("tok123")
    assert link == "https://api.example/api/v1/app/download/tok123"


@pytest.mark.asyncio
async def test_redeem_valid_returns_presigned_url(db_session, monkeypatch):
    monkeypatch.setattr(s3_service, "generate_r2_presigned_url", AsyncMock(return_value="https://r2/signed"))
    req = await app_download_service.create_request(db_session, "u@test.com", "windows")
    url = await app_download_service.redeem(db_session, req.token)
    assert url == "https://r2/signed"
    refreshed = await db_session.get(AppDownloadRequest, req.id)
    assert refreshed.last_redeemed_at is not None


@pytest.mark.asyncio
async def test_redeem_unknown_token_raises_not_found(db_session):
    with pytest.raises(NotFoundError):
        await app_download_service.redeem(db_session, "does-not-exist")


@pytest.mark.asyncio
async def test_redeem_expired_token_raises_410(db_session):
    req = AppDownloadRequest(
        email="e@test.com",
        os="macos",
        token="expired-token",
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    db_session.add(req)
    await db_session.commit()
    with pytest.raises(AppError) as exc:
        await app_download_service.redeem(db_session, "expired-token")
    assert exc.value.status_code == 410


@pytest.mark.asyncio
async def test_create_request_throttles_repeat_email(db_session):
    first = await app_download_service.create_request(db_session, "dup@test.com", "macos")
    assert first is not None
    second = await app_download_service.create_request(db_session, "dup@test.com", "macos")
    assert second is None

    count = await db_session.scalar(
        select(func.count())
        .select_from(AppDownloadRequest)
        .where(AppDownloadRequest.email == "dup@test.com")
    )
    assert count == 1


async def _age(db_session, req, minutes, emailed=False):
    """Pretend ``req`` was created ``minutes`` ago, and emailed then if asked."""
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    req.created_at = when
    req.emailed_at = when if emailed else None
    await db_session.commit()


@pytest.mark.asyncio
async def test_failed_send_does_not_hold_off_a_retry(db_session):
    # Saved as fulfilled, but the email never went out (emailed_at is null).
    first = await app_download_service.create_request(db_session, "failed@test.com", "macos")
    await _age(db_session, first, minutes=5)

    second = await app_download_service.create_request(db_session, "failed@test.com", "macos")
    assert second is not None


@pytest.mark.asyncio
async def test_sent_email_holds_off_a_repeat_for_the_cooldown(db_session):
    first = await app_download_service.create_request(db_session, "sent@test.com", "macos")
    await _age(db_session, first, minutes=10, emailed=True)
    assert await app_download_service.create_request(db_session, "sent@test.com", "macos") is None

    await _age(db_session, first, minutes=16, emailed=True)
    assert await app_download_service.create_request(db_session, "sent@test.com", "macos") is not None


@pytest.mark.asyncio
async def test_mark_emailed_stamps_the_request(db_session):
    req = await app_download_service.create_request(db_session, "stamp@test.com", "macos")
    assert req.emailed_at is None
    await app_download_service.mark_emailed(db_session, req)
    await db_session.refresh(req)
    assert req.emailed_at is not None


async def _free_app(db_session, platforms):
    from app.models.desktop_app import DesktopApp

    app = DesktopApp(name="Toniq", platforms=platforms, is_paid=False)
    db_session.add(app)
    await db_session.commit()
    return app


ALL_DESKTOP = {
    "macos": "r2://installers/toniq.dmg",
    "windows": "https://cdn.example.com/toniq.exe",
    "linux": "https://cdn.example.com/toniq.AppImage",
}


@pytest.mark.asyncio
async def test_desktop_request_covers_every_desktop_build_requested_first(db_session):
    await _free_app(db_session, {**ALL_DESKTOP, "android": "https://cdn.example.com/t.apk"})
    result = await app_download_service.request_download(
        db_session, "all@test.com", "windows", app_name="Toniq",
    )
    assert app_download_service.platforms_for(result.request) == ["windows", "macos", "linux"]


@pytest.mark.asyncio
async def test_only_builds_the_app_has_are_covered(db_session):
    await _free_app(db_session, {"macos": ALL_DESKTOP["macos"], "linux": ALL_DESKTOP["linux"]})
    result = await app_download_service.request_download(
        db_session, "some@test.com", "linux", app_name="Toniq",
    )
    assert app_download_service.platforms_for(result.request) == ["linux", "macos"]


@pytest.mark.asyncio
async def test_mobile_request_covers_only_that_build(db_session):
    await _free_app(db_session, {**ALL_DESKTOP, "android": "https://cdn.example.com/t.apk"})
    result = await app_download_service.request_download(
        db_session, "phone@test.com", "android", app_name="Toniq",
    )
    assert app_download_service.platforms_for(result.request) == ["android"]


@pytest.mark.asyncio
async def test_redeem_serves_another_covered_build(db_session):
    await _free_app(db_session, ALL_DESKTOP)
    result = await app_download_service.request_download(
        db_session, "pick@test.com", "macos", app_name="Toniq",
    )
    url = await app_download_service.redeem(db_session, result.request.token, "linux")
    assert url == ALL_DESKTOP["linux"]


@pytest.mark.asyncio
async def test_redeem_refuses_a_build_the_link_does_not_cover(db_session):
    await _free_app(db_session, {**ALL_DESKTOP, "android": "https://cdn.example.com/t.apk"})
    result = await app_download_service.request_download(
        db_session, "nope@test.com", "android", app_name="Toniq",
    )
    with pytest.raises(NotFoundError):
        await app_download_service.redeem(db_session, result.request.token, "windows")


def test_build_download_link_with_os(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "api_base_url", "https://api.example")
    assert app_download_service.build_download_link("tok", "linux") == (
        "https://api.example/api/v1/app/download/tok?os=linux"
    )
