"""The admin audit log: what gets recorded, who reads it, and what it forgets."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.admin_audit_log import AdminAuditLog
from app.models.user import User, UserRole
from app.services import auth_service
from app.services.account_deletion_service import subject_hash
from app.services.auth_service import create_access_token
from tests.conftest import TestSessionLocal

ADMIN = "/api/v1/admin"
LOGS = f"{ADMIN}/audit-logs"


@pytest.fixture(autouse=True)
def _no_outbound(monkeypatch):
    async def _noop(*a, **kw):
        return None

    monkeypatch.setattr("app.services.email_service.send_email", _noop)
    monkeypatch.setattr("app.services.s3_service.delete_object", _noop)
    for task in (
        "app.tasks.notification_tasks.send_account_deleted_admin_notification",
        "app.tasks.notification_tasks.send_account_invitation_email",
        "app.tasks.deletion_tasks.propagate_account_deletion",
    ):
        monkeypatch.setattr(f"{task}.delay", lambda *a, **kw: None)


async def _make_user(db, role=UserRole.user, name="Test User"):
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex}@kidamail.com",
        full_name=name,
        role=role,
        is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


async def _rows():
    # Through a session of its own, so only committed rows count.
    async with TestSessionLocal() as db:
        return (
            await db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.created_at))
        ).all()


# ── What gets recorded ───────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("method, path, body, action, details", [
    ("PUT", "role?role=producer", None, "user.role_changed",
     {"from": "user", "to": "producer"}),
    ("PUT", "suspend", {"reason": "spam"}, "user.suspended", {"reason": "spam"}),
    ("PUT", "ai-enabled?enabled=false", None, "user.ai_access_changed",
     {"enabled": False}),
    ("PUT", "subscription/activate", {"plan": "monthly", "note": "comp"},
     "user.subscription_activated", {"plan": "monthly", "note": "comp"}),
])
async def test_user_actions_are_recorded(
    client, db_session, method, path, body, action, details
):
    admin = await _make_user(db_session, UserRole.admin)
    target = await _make_user(db_session)

    resp = await client.request(
        method, f"{ADMIN}/users/{target.id}/{path}", json=body, headers=_headers(admin)
    )

    assert resp.status_code == 200
    (row,) = await _rows()
    assert row.action == action
    assert (row.actor_id, row.actor_role) == (admin.id, "admin")
    assert row.target_user_id == target.id
    assert row.details == details


@pytest.mark.asyncio
async def test_adding_a_user_is_recorded(client, db_session):
    admin = await _make_user(db_session, UserRole.admin)

    resp = await client.post(
        f"{ADMIN}/users", headers=_headers(admin),
        json={"full_name": "Ada", "email": "ada@kidamail.com", "role": "producer"},
    )

    (row,) = await _rows()
    assert row.action == "user.created"
    assert str(row.target_user_id) == resp.json()["data"]["id"]
    assert row.details == {"role": "producer"}


@pytest.mark.asyncio
async def test_undoing_actions_are_recorded(client, db_session):
    admin = await _make_user(db_session, UserRole.admin)
    target = await _make_user(db_session)
    base = f"{ADMIN}/users/{target.id}"
    for path, body in (
        ("suspend", {"reason": "spam"}), ("unsuspend", None),
        ("subscription/activate", {"plan": "yearly"}),
        ("subscription/deactivate", {"note": "refunded"}),
    ):
        resp = await client.put(f"{base}/{path}", json=body, headers=_headers(admin))
        assert resp.status_code == 200

    rows = await _rows()
    assert [r.action for r in rows] == [
        "user.suspended", "user.unsuspended",
        "user.subscription_activated", "user.subscription_deactivated",
    ]
    assert rows[-1].details == {"note": "refunded"}


@pytest.mark.asyncio
async def test_mcp_key_actions_are_recorded_without_the_secret(client, db_session):
    admin = await _make_user(db_session, UserRole.admin)
    headers = _headers(admin)
    created = await client.post(
        f"{ADMIN}/mcp-keys", json={"name": "Claude"}, headers=headers
    )
    key = created.json()["data"]
    url = f"{ADMIN}/mcp-keys/{key['id']}"
    await client.patch(url, json={"name": "Renamed"}, headers=headers)
    rotated = (await client.post(f"{url}/rotate", headers=headers)).json()["data"]
    await client.post(f"{url}/revoke", headers=headers)
    await client.delete(url, headers=headers)

    rows = await _rows()
    assert [r.action for r in rows] == [
        "mcp_key.created", "mcp_key.updated", "mcp_key.rotated",
        "mcp_key.revoked", "mcp_key.deleted",
    ]
    assert all(r.details["key_id"] == key["id"] for r in rows)
    assert all(r.target_user_id is None and r.target_hash is None for r in rows)
    stored = str([r.details for r in rows])
    assert key["key"] not in stored and rotated["key"] not in stored


@pytest.mark.asyncio
async def test_refused_and_no_op_actions_leave_no_row(client, db_session):
    admin = await _make_user(db_session, UserRole.admin)
    other_admin = await _make_user(db_session, UserRole.admin)
    target = await _make_user(db_session)
    base = f"{ADMIN}/users/{target.id}"
    headers = _headers(admin)

    refused = [
        await client.put(f"{ADMIN}/users/{other_admin.id}/role?role=user", headers=headers),
        await client.request("DELETE", f"{ADMIN}/users/{other_admin.id}", headers=headers),
        await client.put(
            f"{base}/subscription/activate", headers=headers,
            json={"plan": "monthly", "expires_at": "2020-01-01T00:00:00Z"},
        ),
    ]
    assert [r.status_code for r in refused] == [403, 403, 400]
    await db_session.rollback()  # as closing the request's session does

    for path in (
        "role?role=user", "unsuspend", "ai-enabled?enabled=true",
        "subscription/deactivate",
    ):
        assert (await client.put(f"{base}/{path}", headers=headers)).status_code == 200

    assert await _rows() == []


# ── Deleted accounts ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_deleting_a_user_is_recorded_and_strips_what_identified_them(
    client, db_session
):
    admin = await _make_user(db_session, UserRole.admin)
    target = await _make_user(db_session)
    uid = target.id
    base = f"{ADMIN}/users/{uid}"
    await client.put(
        f"{base}/suspend", json={"reason": "Jane Doe, 0800"}, headers=_headers(admin)
    )
    resp = await client.request("DELETE", base, headers=_headers(admin))
    assert resp.status_code == 200

    rows = await _rows()
    assert [r.action for r in rows] == ["user.suspended", "user.deleted"]
    for row in rows:
        assert row.target_user_id is None
        assert row.target_hash == subject_hash(uid)
        assert row.actor_id == admin.id
    assert rows[0].details == {}
    assert rows[1].details == {"role": "user"}


@pytest.mark.asyncio
async def test_self_deletion_strips_free_text_too(client, db_session, fake_redis):
    admin = await _make_user(db_session, UserRole.admin)
    target = await _make_user(db_session)
    await client.put(
        f"{ADMIN}/users/{target.id}/subscription/activate",
        json={"plan": "monthly", "note": "for Jane"}, headers=_headers(admin),
    )

    await auth_service.delete_user(db_session, target, fake_redis, None)

    (row,) = await _rows()
    assert row.target_user_id is None
    assert row.details == {"plan": "monthly"}


@pytest.mark.asyncio
async def test_rows_outlive_the_admin_who_made_them(client, db_session, fake_redis):
    admin = await _make_user(db_session, UserRole.admin)
    reader = await _make_user(db_session, UserRole.super_admin)
    target = await _make_user(db_session)
    admin_id = admin.id
    await client.put(
        f"{ADMIN}/users/{target.id}/role?role=producer", headers=_headers(admin)
    )

    await auth_service.delete_user(db_session, admin, fake_redis, None)

    resp = await client.get(f"{LOGS}?actor_id={admin_id}", headers=_headers(reader))
    (item,) = resp.json()["data"]["items"]
    assert item["actor"] is None
    assert item["actor_role"] == "admin"
    assert item["target"]["id"] == str(target.id)


# ── Reading it ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.user, UserRole.producer, UserRole.admin])
async def test_only_super_admins_can_read_the_log(client, db_session, role):
    caller = await _make_user(db_session, role)
    assert (await client.get(LOGS, headers=_headers(caller))).status_code == 403


async def _seed(db, actor, target, action, age_minutes):
    db.add(AdminAuditLog(
        action=action,
        actor_id=actor.id, actor_hash=subject_hash(actor.id), actor_role=actor.role.value,
        target_user_id=target.id, target_hash=subject_hash(target.id),
        created_at=datetime.now(timezone.utc) - timedelta(minutes=age_minutes),
    ))
    await db.commit()


@pytest.mark.asyncio
async def test_listing_is_newest_first_paginated_and_names_people(client, db_session):
    boss = await _make_user(db_session, UserRole.super_admin, name="Boss")
    target = await _make_user(db_session, name="Target")
    for age, action in ((3, "user.created"), (2, "user.suspended"), (1, "user.unsuspended")):
        await _seed(db_session, boss, target, action, age)

    first = (await client.get(f"{LOGS}?page_size=2", headers=_headers(boss))).json()["data"]
    second = (
        await client.get(f"{LOGS}?page_size=2&page=2", headers=_headers(boss))
    ).json()["data"]

    assert first["total"] == 3
    assert [i["action"] for i in first["items"] + second["items"]] == [
        "user.unsuspended", "user.suspended", "user.created",
    ]
    item = first["items"][0]
    assert item["actor"] == {
        "id": str(boss.id), "full_name": "Boss", "email": boss.email,
    }
    assert item["target"]["full_name"] == "Target"
    assert item["target_deleted"] is False
    assert "actor_hash" not in item and "target_hash" not in item


@pytest.mark.asyncio
async def test_listing_filters(client, db_session, fake_redis):
    boss = await _make_user(db_session, UserRole.super_admin)
    admin = await _make_user(db_session, UserRole.admin)
    one, two = await _make_user(db_session), await _make_user(db_session)
    one_id = one.id
    await _seed(db_session, boss, one, "user.created", 3)
    await _seed(db_session, admin, one, "user.suspended", 2)
    await _seed(db_session, admin, two, "user.suspended", 1)
    await auth_service.delete_user(db_session, one, fake_redis, None)

    async def _total(query):
        resp = await client.get(f"{LOGS}?{query}", headers=_headers(boss))
        assert resp.status_code == 200
        return resp.json()["data"]["total"]

    assert await _total("action=user.suspended") == 2
    assert await _total(f"actor_id={admin.id}") == 2
    # Still findable by id once the account is gone.
    assert await _total(f"target_user_id={one_id}") == 2
    assert await _total(f"actor_id={admin.id}&target_user_id={two.id}") == 1

    bad = await client.get(f"{LOGS}?action=nope", headers=_headers(boss))
    assert bad.status_code == 422
