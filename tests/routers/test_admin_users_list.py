"""The admin user list: newest accounts first, held across pages."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password


async def _create_user(db, role=UserRole.user, created_at=None):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4()}@test.com",
        password_hash=await hash_password("pass"),
        full_name="Test",
        role=role,
        created_at=created_at,
    )
    db.add(user)
    await db.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


async def _seed_dated_users(db, count):
    """Oldest first, so the endpoint has to reverse them."""
    base = datetime.now(timezone.utc) - timedelta(days=count)
    return [
        await _create_user(db, created_at=base + timedelta(days=i))
        for i in range(count)
    ]


@pytest.mark.asyncio
async def test_users_are_listed_newest_first(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    users = await _seed_dated_users(db_session, 3)

    resp = await client.get("/api/v1/admin/users", headers=_headers(admin))

    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    dates = [item["created_at"] for item in items]
    assert dates == sorted(dates, reverse=True)
    # The admin was created before the seeded three, so they sit last.
    assert [i["id"] for i in items[:3]] == [str(u.id) for u in reversed(users)]


@pytest.mark.asyncio
async def test_ordering_holds_across_pages(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    users = await _seed_dated_users(db_session, 4)
    expected = [str(u.id) for u in reversed(users)] + [str(admin.id)]

    seen = []
    for page in (1, 2, 3):
        resp = await client.get(
            f"/api/v1/admin/users?page={page}&page_size=2", headers=_headers(admin)
        )
        assert resp.status_code == 200
        seen += [item["id"] for item in resp.json()["data"]["items"]]

    assert seen == expected


@pytest.mark.asyncio
async def test_search_matches_name_or_email(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    by_name = await _create_user(db_session)
    by_name.full_name = "Ada Lovelace"
    by_email = await _create_user(db_session)
    by_email.email = "lovelace.fan@example.com"
    await _create_user(db_session)  # matches neither
    await db_session.commit()

    resp = await client.get(
        "/api/v1/admin/users?search=LOVELACE", headers=_headers(admin)
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 2
    assert {i["id"] for i in data["items"]} == {str(by_name.id), str(by_email.id)}


@pytest.mark.asyncio
async def test_blank_search_lists_everyone(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    await _seed_dated_users(db_session, 2)

    resp = await client.get("/api/v1/admin/users?search=%20", headers=_headers(admin))

    assert resp.status_code == 200
    assert resp.json()["data"]["total"] == 3


@pytest.mark.asyncio
async def test_admins_lists_both_admin_roles_only(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    super_admin = await _create_user(db_session, role=UserRole.super_admin)
    await _create_user(db_session, role=UserRole.producer)
    await _create_user(db_session)

    resp = await client.get("/api/v1/admin/admins", headers=_headers(admin))

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 2
    assert {(i["id"], i["role"]) for i in data["items"]} == {
        (str(admin.id), "admin"),
        (str(super_admin.id), "super_admin"),
    }


@pytest.mark.asyncio
async def test_producers_lists_producers_only(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    producer = await _create_user(db_session, role=UserRole.producer)
    await _create_user(db_session, role=UserRole.super_admin)
    await _create_user(db_session)

    resp = await client.get("/api/v1/admin/producers", headers=_headers(admin))

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["total"] == 1
    assert [i["id"] for i in data["items"]] == [str(producer.id)]


@pytest.mark.asyncio
async def test_role_list_search_stays_within_the_role(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    match = await _create_user(db_session, role=UserRole.producer)
    match.full_name = "Ada Lovelace"
    await _create_user(db_session, role=UserRole.producer)  # right role, wrong name
    other_role = await _create_user(db_session)
    other_role.email = "lovelace.fan@example.com"
    await db_session.commit()

    resp = await client.get(
        "/api/v1/admin/producers?search=lovelace", headers=_headers(admin)
    )

    assert resp.status_code == 200
    assert [i["id"] for i in resp.json()["data"]["items"]] == [str(match.id)]


@pytest.mark.asyncio
async def test_role_list_is_paginated_newest_first(client, db_session):
    admin = await _create_user(db_session, role=UserRole.admin)
    base = datetime.now(timezone.utc) - timedelta(days=3)
    producers = [
        await _create_user(
            db_session, role=UserRole.producer, created_at=base + timedelta(days=i)
        )
        for i in range(3)
    ]

    seen = []
    for page in (1, 2):
        resp = await client.get(
            f"/api/v1/admin/producers?page={page}&page_size=2", headers=_headers(admin)
        )
        assert resp.json()["data"]["total"] == 3
        seen += [i["id"] for i in resp.json()["data"]["items"]]

    assert seen == [str(p.id) for p in reversed(producers)]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["admins", "producers"])
@pytest.mark.parametrize("role", [UserRole.user, UserRole.producer])
async def test_role_lists_require_an_admin(client, db_session, path, role):
    caller = await _create_user(db_session, role=role)

    resp = await client.get(f"/api/v1/admin/{path}", headers=_headers(caller))

    assert resp.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["admins", "producers"])
@pytest.mark.parametrize("params", ["page=0", "page_size=0", "page_size=101"])
async def test_role_lists_reject_out_of_range_paging(client, db_session, path, params):
    admin = await _create_user(db_session, role=UserRole.admin)

    resp = await client.get(f"/api/v1/admin/{path}?{params}", headers=_headers(admin))

    assert resp.status_code == 422
