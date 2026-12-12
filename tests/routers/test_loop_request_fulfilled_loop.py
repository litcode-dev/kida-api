"""A fulfilled loop request can point at the loop that answers it.

The app opens that loop's detail page from the request and from the
"your request is ready" notification, so the link has to reach both.
"""
import uuid
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

from app.models.loop import Genre, Loop, TempoFeel
from app.models.loop_request import LoopRequest
from app.models.notification import Notification
from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password


@pytest.fixture(autouse=True)
def quiet_tasks(monkeypatch):
    import app.routers.admin as mod

    monkeypatch.setattr(mod, "send_loop_request_status_email", MagicMock())
    monkeypatch.setattr(mod, "send_notification_push", MagicMock())


async def _user(db, role=UserRole.user):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex}@test.com",
        password_hash=await hash_password("pass"),
        full_name="Someone",
        role=role,
    )
    db.add(user)
    await db.commit()
    return user


async def _loop(db, owner):
    loop = Loop(
        id=uuid.uuid4(),
        title="Love Me JeJe Loop",
        slug=f"love-me-jeje-{uuid.uuid4().hex[:8]}",
        genre=Genre.afrobeat,
        bpm=100,
        duration=8,
        tempo_feel=TempoFeel.mid,
        tags=[],
        price=Decimal("0.00"),
        is_free=True,
        is_paid=False,
        status="ready",
        created_by=owner.id,
    )
    db.add(loop)
    await db.commit()
    return loop


async def _request(db, user, **overrides):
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


async def _patch(client, admin, loop_request, **body):
    return await client.patch(
        f"/api/v1/admin/loop-requests/{loop_request.id}", json=body, headers=_headers(admin)
    )


async def _notices(db, user):
    # The API wrote these through its own session; reload rather than trust
    # this session's identity map.
    return (await db.scalars(
        select(Notification)
        .where(Notification.user_id == user.id)
        .execution_options(populate_existing=True)
    )).all()


@pytest.mark.asyncio
async def test_fulfilling_with_a_loop_reaches_the_requester_and_the_notice(client, db_session):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop = await _loop(db_session, admin)
    loop_request = await _request(db_session, user)

    response = await _patch(client, admin, loop_request, status="fulfilled", loop_id=str(loop.id))

    assert response.status_code == 200
    assert response.json()["data"]["loop_id"] == str(loop.id)
    mine = await client.get("/api/v1/loop-requests", headers=_headers(user))
    assert mine.json()["data"]["items"][0]["loop_id"] == str(loop.id)
    [notice] = await _notices(db_session, user)
    assert notice.data["loop_id"] == str(loop.id)


@pytest.mark.asyncio
async def test_the_loop_is_optional(client, db_session):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop_request = await _request(db_session, user)

    response = await _patch(client, admin, loop_request, status="fulfilled")

    assert response.status_code == 200
    assert response.json()["data"]["loop_id"] is None
    [notice] = await _notices(db_session, user)
    assert "loop_id" not in notice.data


@pytest.mark.asyncio
async def test_attaching_later_updates_the_stored_notice_without_a_new_one(client, db_session):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop = await _loop(db_session, admin)
    loop_request = await _request(db_session, user)
    await _patch(client, admin, loop_request, status="fulfilled")

    response = await _patch(client, admin, loop_request, status="fulfilled", loop_id=str(loop.id))

    assert response.json()["data"]["loop_id"] == str(loop.id)
    [notice] = await _notices(db_session, user)
    assert notice.data["loop_id"] == str(loop.id)


@pytest.mark.asyncio
async def test_leaving_it_out_keeps_the_loop_and_null_detaches_it(client, db_session):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop = await _loop(db_session, admin)
    loop_request = await _request(db_session, user)
    await _patch(client, admin, loop_request, status="fulfilled", loop_id=str(loop.id))

    kept = await _patch(client, admin, loop_request, status="fulfilled", admin_response="Enjoy")
    assert kept.json()["data"]["loop_id"] == str(loop.id)

    cleared = await _patch(client, admin, loop_request, status="fulfilled", loop_id=None)
    assert cleared.json()["data"]["loop_id"] is None
    [notice] = await _notices(db_session, user)
    assert "loop_id" not in notice.data


@pytest.mark.asyncio
async def test_moving_off_fulfilled_detaches_the_loop(client, db_session):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop = await _loop(db_session, admin)
    loop_request = await _request(db_session, user)
    await _patch(client, admin, loop_request, status="fulfilled", loop_id=str(loop.id))

    response = await _patch(client, admin, loop_request, status="in_progress")

    assert response.json()["data"]["loop_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["new", "in_progress", "declined"])
async def test_a_loop_needs_the_fulfilled_status(client, db_session, status):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop = await _loop(db_session, admin)
    loop_request = await _request(db_session, user)

    response = await _patch(client, admin, loop_request, status=status, loop_id=str(loop.id))

    assert response.status_code == 422
    await db_session.refresh(loop_request)
    assert loop_request.status == "new"
    assert loop_request.loop_id is None


@pytest.mark.asyncio
async def test_a_stems_request_cannot_take_a_loop(client, db_session):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop = await _loop(db_session, admin)
    loop_request = await _request(db_session, user, request_type="stems")

    response = await _patch(client, admin, loop_request, status="fulfilled", loop_id=str(loop.id))

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_an_unknown_loop_is_refused(client, db_session):
    admin = await _user(db_session, UserRole.admin)
    user = await _user(db_session)
    loop_request = await _request(db_session, user)

    response = await _patch(client, admin, loop_request, status="fulfilled", loop_id=str(uuid.uuid4()))

    assert response.status_code == 422
    await db_session.refresh(loop_request)
    assert loop_request.status == "new"
