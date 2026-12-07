"""A requester hears about their loop request on every channel, and manages the in-app list.

Moving a request to in_progress, fulfilled or declined stores an in-app
notification, delivers it to the requester's open sockets, and enqueues both a
push and an email.
"""
import types
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.database import get_db
from app.main import app
from app.middleware.auth_middleware import get_redis
from app.models.loop_request import LoopRequest
from app.models.notification import Notification
from app.models.user import User, UserRole
from app.services import notification_service
from app.services.auth_service import create_access_token, hash_password
from tests.conftest import TestSessionLocal

WS_URL = "/api/v1/notifications/ws"


@pytest.fixture
def channels(monkeypatch):
    """The email and push tasks, kept off the real broker."""
    import app.routers.admin as mod

    email, push = MagicMock(), MagicMock()
    monkeypatch.setattr(mod, "send_loop_request_status_email", email)
    monkeypatch.setattr(mod, "send_notification_push", push)
    return types.SimpleNamespace(email=email, push=push)


async def _create_user(db, role=UserRole.user, full_name="Requester"):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4()}@test.com",
        password_hash=await hash_password("pass"),
        full_name=full_name,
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


async def _notify(db, user, title="Hello", read=False):
    from datetime import datetime, timezone

    row = Notification(
        id=uuid.uuid4(), user_id=user.id, type="test", title=title, body="Body",
        data={}, read_at=datetime.now(timezone.utc) if read else None,
    )
    db.add(row)
    await db.commit()
    return row


def _token(user):
    return create_access_token(str(user.id), user.role.value)


def _headers(user):
    return {"Authorization": f"Bearer {_token(user)}"}


async def _rows_for(db, user):
    user_id = user.id
    db.expire_all()
    return (
        await db.scalars(select(Notification).where(Notification.user_id == user_id))
    ).all()


# --- every channel on a status move --------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, title, body",
    [
        (
            "in_progress",
            "We're working on your stems request",
            '"Ye" by Burna Boy: we\'ve started on it. We\'ll let you know when it\'s ready.',
        ),
        (
            "fulfilled",
            "Your stems request is ready",
            '"Ye" by Burna Boy is now in Kida. Open the app to hear it.',
        ),
        (
            "declined",
            "About your stems request",
            '"Ye" by Burna Boy isn\'t one we can make. Send us another anytime.',
        ),
    ],
)
async def test_status_move_notifies_on_every_channel(
    client, db_session, channels, pubsub_broker, status, title, body
):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    loop_request = await _submit(
        db_session, ada, request_type="stems", artist_name="Burna Boy", song_title="Ye"
    )
    loop_request_id, ada_id = loop_request.id, ada.id

    response = await client.patch(
        f"/api/v1/admin/loop-requests/{loop_request.id}",
        headers=_headers(admin), json={"status": status},
    )
    assert response.status_code == 200

    # In-app: stored for the requester.
    [row] = await _rows_for(db_session, ada)
    assert row.type == "loop_request_status"
    assert row.title == title
    assert row.body == body
    assert row.data == {
        "type": "loop_request_status",
        "loop_request_id": str(loop_request_id),
        "status": status,
        "request_type": "stems",
    }
    assert row.read_at is None

    # ...and announced on the requester's own channel.
    assert notification_service.channel_for(ada_id) in [c for c, _ in pubsub_broker.published]

    # Push carries the stored row; email carries the request.
    channels.push.delay.assert_called_once_with(str(row.id))
    channels.email.delay.assert_called_once_with(str(loop_request_id))


@pytest.mark.asyncio
async def test_admin_response_replaces_the_closing_line(client, db_session, channels):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)

    await client.patch(
        f"/api/v1/admin/loop-requests/{loop_request.id}",
        headers=_headers(admin),
        json={"status": "declined", "admin_response": "We already have this one in the catalogue."},
    )

    [row] = await _rows_for(db_session, ada)
    assert row.body == '"Love Me JeJe" by Tems: We already have this one in the catalogue.'


@pytest.mark.asyncio
async def test_moving_back_to_new_notifies_nobody(client, db_session, channels):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada, status="in_progress")

    await client.patch(
        f"/api/v1/admin/loop-requests/{loop_request.id}",
        headers=_headers(admin), json={"status": "new"},
    )

    assert await _rows_for(db_session, ada) == []
    channels.push.delay.assert_not_called()
    channels.email.delay.assert_not_called()


@pytest.mark.asyncio
async def test_repeating_or_rewording_a_status_notifies_nobody_again(client, db_session, channels):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)
    url = f"/api/v1/admin/loop-requests/{loop_request.id}"

    await client.patch(url, headers=_headers(admin), json={"status": "in_progress"})
    await client.patch(url, headers=_headers(admin), json={"status": "in_progress"})
    await client.patch(
        url, headers=_headers(admin), json={"status": "in_progress", "admin_response": "Soon."}
    )

    assert len(await _rows_for(db_session, ada)) == 1
    assert channels.push.delay.call_count == 1
    assert channels.email.delay.call_count == 1


@pytest.mark.asyncio
async def test_each_move_is_its_own_notification(client, db_session, channels):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)
    url = f"/api/v1/admin/loop-requests/{loop_request.id}"

    await client.patch(url, headers=_headers(admin), json={"status": "in_progress"})
    await client.patch(url, headers=_headers(admin), json={"status": "fulfilled"})

    statuses = sorted(r.data["status"] for r in await _rows_for(db_session, ada))
    assert statuses == ["fulfilled", "in_progress"]
    assert channels.push.delay.call_count == 2


@pytest.mark.asyncio
async def test_a_broker_outage_on_push_still_sends_the_email(client, db_session, channels):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)
    channels.push.delay.side_effect = ConnectionError("broker down")

    response = await client.patch(
        f"/api/v1/admin/loop-requests/{loop_request.id}",
        headers=_headers(admin), json={"status": "fulfilled"},
    )

    assert response.status_code == 200
    channels.email.delay.assert_called_once()
    assert len(await _rows_for(db_session, ada)) == 1


# --- the in-app list ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_is_own_newest_first_with_unread_count(client, db_session):
    ada = await _create_user(db_session)
    other = await _create_user(db_session)
    await _notify(db_session, ada, title="first", read=True)
    await _notify(db_session, ada, title="second")
    await _notify(db_session, other, title="not yours")

    response = await client.get("/api/v1/notifications", headers=_headers(ada))

    data = response.json()["data"]
    assert data["total"] == 2
    assert data["unread_count"] == 1
    assert [i["title"] for i in data["items"]] == ["second", "first"]
    assert [i["read"] for i in data["items"]] == [False, True]


@pytest.mark.asyncio
async def test_unread_only_filter(client, db_session):
    ada = await _create_user(db_session)
    await _notify(db_session, ada, title="old", read=True)
    await _notify(db_session, ada, title="new")

    response = await client.get(
        "/api/v1/notifications", params={"unread_only": "true"}, headers=_headers(ada)
    )

    assert [i["title"] for i in response.json()["data"]["items"]] == ["new"]


@pytest.mark.asyncio
async def test_unread_count_endpoint(client, db_session):
    ada = await _create_user(db_session)
    await _notify(db_session, ada)
    await _notify(db_session, ada)
    await _notify(db_session, ada, read=True)

    response = await client.get("/api/v1/notifications/unread-count", headers=_headers(ada))

    assert response.json()["data"] == {"unread_count": 2}


@pytest.mark.asyncio
async def test_mark_one_read_is_idempotent(client, db_session):
    ada = await _create_user(db_session)
    row = await _notify(db_session, ada)
    await _notify(db_session, ada)
    url = f"/api/v1/notifications/{row.id}/read"

    first = await client.post(url, headers=_headers(ada))
    second = await client.post(url, headers=_headers(ada))

    assert first.status_code == 200
    assert first.json()["data"]["notification"]["read"] is True
    assert first.json()["data"]["unread_count"] == 1
    assert (
        second.json()["data"]["notification"]["read_at"]
        == first.json()["data"]["notification"]["read_at"]
    )


@pytest.mark.asyncio
async def test_cannot_mark_someone_elses_notification(client, db_session):
    ada = await _create_user(db_session)
    other = await _create_user(db_session)
    row = await _notify(db_session, other)

    response = await client.post(f"/api/v1/notifications/{row.id}/read", headers=_headers(ada))

    assert response.status_code == 404
    row_id = row.id
    db_session.expire_all()
    assert (await db_session.get(Notification, row_id)).read_at is None


@pytest.mark.asyncio
async def test_read_all_marks_only_own(client, db_session):
    ada = await _create_user(db_session)
    other = await _create_user(db_session)
    await _notify(db_session, ada)
    await _notify(db_session, ada)
    theirs = await _notify(db_session, other)

    response = await client.post("/api/v1/notifications/read-all", headers=_headers(ada))

    assert response.json()["data"] == {"marked": 2, "unread_count": 0}
    theirs_id = theirs.id
    db_session.expire_all()
    assert (await db_session.get(Notification, theirs_id)).read_at is None


@pytest.mark.asyncio
async def test_list_requires_auth(client):
    response = await client.get("/api/v1/notifications")
    assert response.status_code in (401, 403)


# --- the push task -----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_push_task_sends_the_stored_notification(db_session, monkeypatch):
    from app.services import onesignal_service
    from app.tasks import notification_tasks

    ada = await _create_user(db_session)
    ada.onesignal_player_id = "device-1"
    await db_session.commit()
    row = Notification(
        id=uuid.uuid4(), user_id=ada.id, type="loop_request_status",
        title="Your loop request is ready", body='"Ye" by Burna Boy is now in Kida.',
        data={"type": "loop_request_status", "status": "fulfilled"},
    )
    db_session.add(row)
    await db_session.commit()

    send = AsyncMock(return_value={"unreachable": []})
    monkeypatch.setattr(onesignal_service, "send_to_user", send)
    monkeypatch.setattr(onesignal_service, "delivery_problem", lambda: None)
    monkeypatch.setattr("app.database.AsyncSessionLocal", TestSessionLocal)

    # A Celery task runs its own event loop; give it a thread of its own.
    import asyncio

    await asyncio.to_thread(notification_tasks.send_notification_push, str(row.id))

    send.assert_awaited_once_with(
        str(ada.id),
        title="Your loop request is ready",
        message='"Ye" by Burna Boy is now in Kida.',
        data={"type": "loop_request_status", "status": "fulfilled", "notification_id": str(row.id)},
        subscription_id="device-1",
    )


def test_push_task_skips_when_onesignal_is_not_configured(monkeypatch):
    from app.services import onesignal_service
    from app.tasks import notification_tasks

    send = AsyncMock()
    monkeypatch.setattr(onesignal_service, "send_to_user", send)
    monkeypatch.setattr(onesignal_service, "delivery_problem", lambda: "ONESIGNAL_APP_ID is empty")

    notification_tasks.send_notification_push(str(uuid.uuid4()))

    send.assert_not_awaited()


# --- the live socket -----------------------------------------------------------------------

@pytest.fixture
def ws_client(setup_db, fake_redis, monkeypatch, channels):
    import app.routers.notifications as notifications_mod

    monkeypatch.setattr(notifications_mod, "session_factory", TestSessionLocal)

    async def fresh_db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = fresh_db
    app.dependency_overrides[get_redis] = lambda: fake_redis
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _connect(client, user):
    return client.websocket_connect(f"{WS_URL}?token={_token(user)}")


@pytest.mark.asyncio
async def test_socket_sends_unread_count_on_connect(ws_client, db_session):
    ada = await _create_user(db_session)
    await _notify(db_session, ada)
    await _notify(db_session, ada, read=True)

    with _connect(ws_client, ada) as ws:
        assert ws.receive_json() == {"type": "notifications.count", "data": {"unread_count": 1}}


def test_socket_without_token_is_closed_unauthorized(ws_client):
    with ws_client.websocket_connect(WS_URL) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


@pytest.mark.asyncio
async def test_status_move_arrives_live_and_only_for_the_requester(ws_client, db_session):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session)
    bystander = await _create_user(db_session)
    loop_request = await _submit(db_session, ada)

    with _connect(ws_client, ada) as ws, _connect(ws_client, bystander) as other:
        assert ws.receive_json()["data"]["unread_count"] == 0
        other.receive_json()

        ws_client.patch(
            f"/api/v1/admin/loop-requests/{loop_request.id}",
            headers=_headers(admin), json={"status": "in_progress"},
        )

        event = ws.receive_json()
        assert event["type"] == "notification.created"
        assert event["data"]["unread_count"] == 1
        notification = event["data"]["notification"]
        assert notification["title"] == "We're working on your loop request"
        assert notification["data"]["loop_request_id"] == str(loop_request.id)
        assert notification["read"] is False

        # Marking it read, from any device, updates the badge.
        ws_client.post(f"/api/v1/notifications/{notification['id']}/read", headers=_headers(ada))
        assert ws.receive_json() == {"type": "notifications.count", "data": {"unread_count": 0}}

        # The bystander heard nothing.
        other.send_text("ping")
        assert other.receive_json() == {"type": "pong", "data": {}}
