"""The download-link email task has to tell a failed send from a delivered one.

send_email returns False instead of raising, and the task used to log "done"
whatever happened, so a refused or unreachable provider lost the email for
good. Only a delivered email may start the resend cooldown (emailed_at).
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.services import app_download_service


@pytest.fixture(autouse=True)
def worker_sessions():
    """Bind sessions as a Celery worker does at startup (see celery_app).

    With the API's pooled engine, the second asyncio.run reuses a connection
    from the first, closed loop and fails: the bug that stopped these emails.
    """
    from app.database import AsyncSessionLocal, use_null_pool

    previous = AsyncSessionLocal.kw["bind"]
    use_null_pool()
    yield
    AsyncSessionLocal.configure(bind=previous)


async def _run_task(request_id):
    """Run the task as a worker would, attempt after attempt, until it stops retrying.

    Celery tasks drive their own event loop, so they run on a worker thread.
    An eager run raises Retry instead of scheduling the next attempt, so each
    attempt is applied here with its retry count. Returns how many ran.
    """
    from celery.exceptions import Retry

    from app.tasks.notification_tasks import send_app_download_email

    attempt = 0
    while True:
        try:
            await asyncio.to_thread(
                send_app_download_email.apply, args=[request_id], retries=attempt, throw=True,
            )
            return attempt + 1
        except Retry:
            attempt += 1


@pytest.mark.asyncio
async def test_delivered_email_is_stamped(db_session):
    req = await app_download_service.create_request(db_session, "ok@test.com", "macos")

    with patch("app.services.email_service.send_email", new=AsyncMock(return_value=True)) as send:
        await _run_task(str(req.id))

    send.assert_awaited_once()
    await db_session.refresh(req)
    assert req.emailed_at is not None


@pytest.mark.asyncio
async def test_failed_send_is_retried_then_stamped(db_session):
    req = await app_download_service.create_request(db_session, "flaky@test.com", "macos")

    results = AsyncMock(side_effect=[False, False, True])
    with patch("app.services.email_service.send_email", new=results):
        attempts = await _run_task(str(req.id))

    assert attempts == results.await_count == 3
    await db_session.refresh(req)
    assert req.emailed_at is not None


@pytest.mark.asyncio
async def test_send_that_keeps_failing_gives_up_unstamped(db_session):
    from app.tasks.notification_tasks import APP_DOWNLOAD_EMAIL_RETRY_DELAYS

    req = await app_download_service.create_request(db_session, "down@test.com", "macos")

    with patch("app.services.email_service.send_email", new=AsyncMock(return_value=False)) as send:
        attempts = await _run_task(str(req.id))

    assert attempts == send.await_count == len(APP_DOWNLOAD_EMAIL_RETRY_DELAYS) + 1
    await db_session.refresh(req)
    # Unstamped, so the address is not held off: the user can ask again.
    assert req.emailed_at is None


@pytest.mark.asyncio
async def test_already_emailed_request_is_not_sent_again(db_session):
    req = await app_download_service.create_request(db_session, "twice@test.com", "macos")
    await app_download_service.mark_emailed(db_session, req)

    with patch("app.services.email_service.send_email", new=AsyncMock(return_value=True)) as send:
        await _run_task(str(req.id))

    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_email_links_every_desktop_build_of_the_app(db_session):
    from app.models.desktop_app import DesktopApp

    db_session.add(DesktopApp(name="Toniq", is_paid=False, platforms={
        "macos": "r2://installers/toniq.dmg",
        "windows": "https://cdn.example.com/toniq.exe",
        "linux": "https://cdn.example.com/toniq.AppImage",
    }))
    await db_session.commit()
    result = await app_download_service.request_download(
        db_session, "all@test.com", "macos", app_name="Toniq",
    )

    with patch("app.services.email_service.send_email", new=AsyncMock(return_value=True)) as send:
        await _run_task(str(result.request.id))

    sent = send.await_args.kwargs
    token = result.request.token
    for body in (sent["html"], sent["text"]):
        assert f"/app/download/{token}?os=windows" in body
        assert f"/app/download/{token}?os=linux" in body
        assert "?os=macos" not in body  # the requested build is the main link
    assert "Also available for" in sent["text"]
