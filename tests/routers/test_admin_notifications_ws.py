"""The admin notifications WebSocket: loop request badge count and new-request toasts.

Starlette's TestClient drives the socket from its own event loop in another
thread, so every database session the app opens here comes from a fresh
connection rather than the test's own ``db_session``.
"""
import uuid
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.database import get_db
from app.main import app
from app.middleware.auth_middleware import get_redis
from app.models.loop_request import LoopRequest
from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password
from tests.conftest import TestSessionLocal

WS_URL = "/api/v1/admin/notifications/ws"


@pytest.fixture
def ws_client(setup_db, fake_redis, monkeypatch):
    import app.routers.admin as admin_mod
    import app.routers.loop_requests as loop_requests_mod
    import app.routers.notifications as notifications_mod

    monkeypatch.setattr(notifications_mod, "session_factory", TestSessionLocal)
    monkeypatch.setattr(loop_requests_mod, "send_loop_request_admin_notification", MagicMock())
    monkeypatch.setattr(admin_mod, "send_loop_request_status_email", MagicMock())

    async def fresh_db():
        async with TestSessionLocal() as session:
            yield session

    app.dependency_overrides[get_db] = fresh_db
    app.dependency_overrides[get_redis] = lambda: fake_redis
    try:
        # Not entered as a context manager: that would run the lifespan and
        # start the digest scheduler, which these tests have no use for.
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


async def _create_user(db, role=UserRole.user, full_name="Requester", **extra):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4()}@test.com",
        password_hash=await hash_password("pass"),
        full_name=full_name,
        role=role,
        **extra,
    )
    db.add(user)
    await db.commit()
    return user


async def _submit(db, user, status="new", **overrides):
    fields = dict(
        user_id=user.id,
        request_type="loop",
        artist_name="Tems",
        song_title="Love Me JeJe",
        status=status,
    )
    fields.update(overrides)
    loop_request = LoopRequest(**fields)
    db.add(loop_request)
    await db.commit()
    await db.refresh(loop_request)
    return loop_request


def _token(user):
    return create_access_token(str(user.id), user.role.value)


def _headers(user):
    return {"Authorization": f"Bearer {_token(user)}"}


def _connect(client, user):
    return client.websocket_connect(f"{WS_URL}?token={_token(user)}")


def _assert_quiet(ws):
    """Nothing was sent ahead of the pong — the socket had nothing to say."""
    ws.send_text("ping")
    assert ws.receive_json() == {"type": "pong", "data": {}}


# --- who may connect ---------------------------------------------------------

def test_socket_without_token_is_closed_unauthorized(ws_client):
    with ws_client.websocket_connect(WS_URL) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


def test_socket_with_bad_token_is_closed_unauthorized(ws_client):
    with ws_client.websocket_connect(f"{WS_URL}?token=not-a-jwt") as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


@pytest.mark.asyncio
async def test_non_admin_is_closed_forbidden(ws_client, db_session):
    user = await _create_user(db_session)

    with _connect(ws_client, user) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4403


@pytest.mark.asyncio
async def test_suspended_admin_is_closed_unauthorized(ws_client, db_session):
    admin = await _create_user(
        db_session, UserRole.admin, is_suspended=True, suspension_reason="abuse"
    )

    with _connect(ws_client, admin) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


@pytest.mark.asyncio
async def test_bearer_header_is_accepted_too(ws_client, db_session):
    admin = await _create_user(db_session, UserRole.super_admin)

    with ws_client.websocket_connect(WS_URL, headers=_headers(admin)) as ws:
        assert ws.receive_json()["type"] == "loop_requests.count"


# --- the count -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_connect_sends_only_the_new_requests_count(ws_client, db_session):
    admin = await _create_user(db_session, UserRole.admin)
    user = await _create_user(db_session)
    await _submit(db_session, user)
    await _submit(db_session, user, song_title="Essence")
    await _submit(db_session, user, status="in_progress", song_title="Calm Down")
    await _submit(db_session, user, status="fulfilled", song_title="Ye")

    with _connect(ws_client, admin) as ws:
        assert ws.receive_json() == {
            "type": "loop_requests.count",
            "data": {"new_count": 2},
        }


@pytest.mark.asyncio
async def test_refresh_resends_the_count(ws_client, db_session):
    admin = await _create_user(db_session, UserRole.admin)

    with _connect(ws_client, admin) as ws:
        ws.receive_json()
        ws.send_json({"type": "refresh"})
        assert ws.receive_json() == {
            "type": "loop_requests.count",
            "data": {"new_count": 0},
        }


# --- events ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_new_request_reaches_the_admin_with_message_and_count(ws_client, db_session):
    admin = await _create_user(db_session, UserRole.admin)
    ada = await _create_user(db_session, full_name="Ada Lovelace")
    other = await _create_user(db_session)
    await _submit(db_session, other)

    with _connect(ws_client, admin) as ws:
        assert ws.receive_json()["data"]["new_count"] == 1

        response = ws_client.post(
            "/api/v1/loop-requests",
            headers=_headers(ada),
            json={"request_type": "stems", "artist_name": "Burna Boy", "song_title": "Ye"},
        )
        assert response.status_code == 201

        event = ws.receive_json()
        assert event["type"] == "loop_requests.created"
        data = event["data"]
        assert data["new_count"] == 2
        assert data["message"] == 'Ada Lovelace requested stems for "Ye" by Burna Boy'
        item = data["loop_request"]
        assert item["id"] == response.json()["data"]["id"]
        assert item["requester_name"] == "Ada Lovelace"
        assert item["requester_email"] == ada.email
        assert item["status"] == "new"


@pytest.mark.asyncio
async def test_every_open_dashboard_hears_the_new_request(ws_client, db_session):
    admin_one = await _create_user(db_session, UserRole.admin)
    admin_two = await _create_user(db_session, UserRole.super_admin)
    user = await _create_user(db_session)

    with _connect(ws_client, admin_one) as one, _connect(ws_client, admin_two) as two:
        one.receive_json()
        two.receive_json()

        ws_client.post(
            "/api/v1/loop-requests",
            headers=_headers(user),
            json={"request_type": "loop", "artist_name": "Tems", "song_title": "Free Mind"},
        )

        assert one.receive_json()["type"] == "loop_requests.created"
        assert two.receive_json()["type"] == "loop_requests.created"


@pytest.mark.asyncio
async def test_moving_a_request_on_updates_the_count(ws_client, db_session):
    admin = await _create_user(db_session, UserRole.admin)
    user = await _create_user(db_session)
    first = await _submit(db_session, user)
    await _submit(db_session, user, song_title="Essence")

    with _connect(ws_client, admin) as ws:
        assert ws.receive_json()["data"]["new_count"] == 2

        response = ws_client.patch(
            f"/api/v1/admin/loop-requests/{first.id}",
            headers=_headers(admin),
            json={"status": "in_progress"},
        )
        assert response.status_code == 200

        assert ws.receive_json() == {
            "type": "loop_requests.count",
            "data": {"new_count": 1},
        }


@pytest.mark.asyncio
async def test_rewording_or_repeating_a_status_sends_nothing(ws_client, db_session):
    admin = await _create_user(db_session, UserRole.admin)
    user = await _create_user(db_session)
    loop_request = await _submit(db_session, user, status="in_progress")

    with _connect(ws_client, admin) as ws:
        ws.receive_json()

        ws_client.patch(
            f"/api/v1/admin/loop-requests/{loop_request.id}",
            headers=_headers(admin),
            json={"status": "in_progress", "admin_response": "On it this week."},
        )

        _assert_quiet(ws)


@pytest.mark.asyncio
async def test_expired_token_closes_an_open_socket(ws_client, db_session, monkeypatch):
    import app.routers.notifications as notifications_mod

    monkeypatch.setattr(notifications_mod, "_seconds_until_expiry", lambda token: 0)
    admin = await _create_user(db_session, UserRole.admin)

    with _connect(ws_client, admin) as ws:
        assert ws.receive_json()["type"] == "loop_requests.count"
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4401


@pytest.mark.asyncio
async def test_redis_outage_does_not_fail_the_submission(client, db_session, monkeypatch):
    import app.routers.loop_requests as loop_requests_mod
    from app.services import loop_request_notifications

    def unreachable():
        raise ConnectionError("redis is down")

    monkeypatch.setattr(loop_request_notifications, "_redis", unreachable)
    monkeypatch.setattr(loop_requests_mod, "send_loop_request_admin_notification", MagicMock())
    user = await _create_user(db_session)

    response = await client.post(
        "/api/v1/loop-requests",
        headers=_headers(user),
        json={"request_type": "loop", "artist_name": "Tems", "song_title": "Me & U"},
    )

    assert response.status_code == 201
