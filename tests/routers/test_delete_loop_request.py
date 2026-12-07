"""A requester can withdraw their own loop or stems request.

The row is kept with ``deleted_at`` set, so it still counts against the month's
free-tier allowance; everywhere else it is gone.
"""
import json
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from app.models.loop_request import LoopRequest
from app.models.notification import Notification
from app.models.user import User, UserRole
from app.services import loop_request_notifications, notification_service
from app.services.auth_service import create_access_token, hash_password


@pytest.fixture(autouse=True)
def no_broker(monkeypatch):
    import app.routers.admin as admin_mod
    import app.routers.loop_requests as loop_requests_mod

    monkeypatch.setattr(loop_requests_mod, "send_loop_request_admin_notification", MagicMock())
    monkeypatch.setattr(admin_mod, "send_loop_request_status_email", MagicMock())
    monkeypatch.setattr(admin_mod, "send_notification_push", MagicMock())


async def _create_user(db, role=UserRole.user):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4()}@test.com",
        password_hash=await hash_password("pass"),
        full_name="Requester",
        role=role,
    )
    db.add(user)
    await db.commit()
    return user


async def _submit(db, user, **overrides):
    fields = dict(
        user_id=user.id, request_type="loop", artist_name="Tems", song_title="Love Me JeJe",
    )
    fields.update(overrides)
    loop_request = LoopRequest(**fields)
    db.add(loop_request)
    await db.commit()
    await db.refresh(loop_request)
    return loop_request


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


async def _reload(db, model, pk):
    db.expire_all()
    return await db.get(model, pk)


@pytest.mark.asyncio
async def test_requester_deletes_own_request(client, db_session):
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)
    request_id = loop_request.id

    response = await client.delete(f"/api/v1/loop-requests/{request_id}", headers=_headers(ada))

    assert response.status_code == 200
    assert response.json() == {
        "status": "success",
        "data": {"id": str(request_id)},
        "message": "Loop request deleted",
    }
    listing = await client.get("/api/v1/loop-requests", headers=_headers(ada))
    assert listing.json()["data"]["total"] == 0
    assert listing.json()["data"]["items"] == []
    # Kept, marked withdrawn.
    assert (await _reload(db_session, LoopRequest, request_id)).deleted_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["new", "in_progress", "fulfilled", "declined"])
async def test_any_status_can_be_deleted(client, db_session, status):
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada, status=status)

    response = await client.delete(
        f"/api/v1/loop-requests/{loop_request.id}", headers=_headers(ada)
    )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_cannot_delete_someone_elses_request(client, db_session):
    ada = await _create_user(db_session)
    other = await _create_user(db_session)
    theirs = await _submit(db_session, other)
    theirs_id = theirs.id

    response = await client.delete(f"/api/v1/loop-requests/{theirs_id}", headers=_headers(ada))

    assert response.status_code == 404
    assert response.json()["message"] == "Loop request not found"
    assert (await _reload(db_session, LoopRequest, theirs_id)).deleted_at is None


@pytest.mark.asyncio
async def test_deleting_twice_or_a_missing_id_is_404(client, db_session):
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)
    url = f"/api/v1/loop-requests/{loop_request.id}"

    assert (await client.delete(url, headers=_headers(ada))).status_code == 200
    assert (await client.delete(url, headers=_headers(ada))).status_code == 404
    missing = await client.delete(f"/api/v1/loop-requests/{uuid.uuid4()}", headers=_headers(ada))
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_delete_requires_auth(client, db_session):
    response = await client.delete(f"/api/v1/loop-requests/{uuid.uuid4()}")
    assert response.status_code in (401, 403)


# --- the allowance -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_deleting_does_not_give_the_allowance_back(client, db_session):
    ada = await _create_user(db_session)
    submitted = await client.post(
        "/api/v1/loop-requests",
        headers=_headers(ada),
        json={"request_type": "loop", "artist_name": "Tems", "song_title": "Free Mind"},
    )
    assert submitted.status_code == 201
    request_id = submitted.json()["data"]["id"]

    before = (await client.get("/api/v1/loop-requests/quota", headers=_headers(ada))).json()["data"]
    await client.delete(f"/api/v1/loop-requests/{request_id}", headers=_headers(ada))
    after = (await client.get("/api/v1/loop-requests/quota", headers=_headers(ada))).json()["data"]

    assert after["used"] == before["used"] == 1
    resubmit = await client.post(
        "/api/v1/loop-requests",
        headers=_headers(ada),
        json={"request_type": "loop", "artist_name": "Tems", "song_title": "Free Mind"},
    )
    assert resubmit.status_code == 403
    assert resubmit.json()["error"] == "loop_request_limit"


# --- the admin side ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deleted_request_leaves_the_admin_queue(client, db_session):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    gone = await _submit(db_session, ada, song_title="Gone")
    await _submit(db_session, ada, song_title="Kept")
    gone_id = gone.id

    await client.delete(f"/api/v1/loop-requests/{gone_id}", headers=_headers(ada))

    listing = await client.get("/api/v1/admin/loop-requests", headers=_headers(admin))
    assert [i["song_title"] for i in listing.json()["data"]["items"]] == ["Kept"]
    assert listing.json()["data"]["total"] == 1
    assert await loop_request_notifications.count_new(db_session) == 1

    patch = await client.patch(
        f"/api/v1/admin/loop-requests/{gone_id}",
        headers=_headers(admin), json={"status": "in_progress"},
    )
    assert patch.status_code == 404


@pytest.mark.asyncio
async def test_deleting_a_new_request_updates_the_admin_badge(client, db_session, pubsub_broker):
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)

    await client.delete(f"/api/v1/loop-requests/{loop_request.id}", headers=_headers(ada))

    admin_events = [
        json.loads(d) for c, d in pubsub_broker.published
        if c == loop_request_notifications.CHANNEL
    ]
    assert admin_events == [{"kind": "changed"}]


@pytest.mark.asyncio
async def test_deleting_a_worked_request_leaves_the_admin_badge_alone(
    client, db_session, pubsub_broker
):
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada, status="fulfilled")

    await client.delete(f"/api/v1/loop-requests/{loop_request.id}", headers=_headers(ada))

    assert loop_request_notifications.CHANNEL not in [c for c, _ in pubsub_broker.published]


# --- the requester's notifications -----------------------------------------------------

@pytest.mark.asyncio
async def test_notices_about_the_request_go_with_it(client, db_session, pubsub_broker):
    ada = await _create_user(db_session)
    gone = await _submit(db_session, ada, status="in_progress")
    kept = await _submit(db_session, ada, status="in_progress", song_title="Kept")
    gone_id, kept_id, ada_id = gone.id, kept.id, ada.id

    def notice(request_id):
        return Notification(
            id=uuid.uuid4(), user_id=ada_id, type="loop_request_status",
            title="t", body="b",
            data={"type": "loop_request_status", "loop_request_id": str(request_id)},
        )

    about_gone, about_kept = notice(gone_id), notice(kept_id)
    unrelated = Notification(
        id=uuid.uuid4(), user_id=ada_id, type="other", title="t", body="b", data={},
        read_at=datetime.now(timezone.utc),
    )
    db_session.add_all([about_gone, about_kept, unrelated])
    await db_session.commit()
    gone_notice, kept_notice, other_notice = about_gone.id, about_kept.id, unrelated.id

    await client.delete(f"/api/v1/loop-requests/{gone_id}", headers=_headers(ada))

    assert await _reload(db_session, Notification, gone_notice) is None
    assert await _reload(db_session, Notification, kept_notice) is not None
    assert await _reload(db_session, Notification, other_notice) is not None
    # The requester's open sockets recount.
    assert notification_service.channel_for(ada_id) in [c for c, _ in pubsub_broker.published]


@pytest.mark.asyncio
async def test_no_notices_means_no_user_event(client, db_session, pubsub_broker):
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)
    ada_id = ada.id

    await client.delete(f"/api/v1/loop-requests/{loop_request.id}", headers=_headers(ada))

    assert notification_service.channel_for(ada_id) not in [c for c, _ in pubsub_broker.published]
