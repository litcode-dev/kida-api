"""Creating, editing and deleting loops, drum kits and drones is audited."""
import io
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
import soundfile as sf
from sqlalchemy import select

from app.models.admin_audit_log import AdminAuditLog
from app.models.drone_pad import Drone, DronePad, MusicalKey
from app.models.drum_kit import DrumKit, DrumSample
from app.models.loop import Genre, Loop, TempoFeel
from app.models.user import User, UserRole
from app.services import auth_service
from app.services.account_deletion_service import subject_hash
from app.services.auth_service import create_access_token
from tests.conftest import TestSessionLocal

ADMIN = "/api/v1/admin"
PRODUCER = "/api/v1/producer"


@pytest.fixture(autouse=True)
def _no_outbound(monkeypatch):
    for name in ("upload_bytes", "delete_object"):
        monkeypatch.setattr(f"app.services.s3_service.{name}", AsyncMock())
    for router in ("admin", "producer"):
        for task in (
            "process_loop_upload", "process_drone_upload", "process_drum_sample_upload"
        ):
            monkeypatch.setattr(f"app.routers.{router}.{task}", MagicMock())
    for task in (
        "app.tasks.notification_tasks.send_account_deleted_admin_notification",
        "app.tasks.deletion_tasks.propagate_account_deletion",
    ):
        monkeypatch.setattr(f"{task}.delay", lambda *a, **kw: None)


async def _make_user(db, role):
    user = User(
        id=uuid.uuid4(), email=f"{uuid.uuid4().hex}@kidamail.com",
        full_name="Someone", role=role, is_verified=True,
    )
    db.add(user)
    await db.commit()
    return user


def _headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role.value)}"}


def _wav() -> tuple:
    buf = io.BytesIO()
    sf.write(buf, np.zeros(2205, dtype="float32"), 44100, format="WAV")
    return ("a.wav", buf.getvalue(), "audio/wav")


async def _rows():
    async with TestSessionLocal() as db:
        return (
            await db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.created_at))
        ).all()


async def _seed(db, kind, owner):
    """One paid item called "Old", and its id."""
    common = dict(
        id=uuid.uuid4(), title="Old", price=Decimal("5.00"), is_free=False,
        created_by=owner.id,
    )
    if kind == "loops":
        db.add(Loop(
            **common, slug=uuid.uuid4().hex, genre=Genre.afrobeat, bpm=90, duration=4,
            tempo_feel=TempoFeel.mid, tags=["a"], is_paid=True, status="ready",
        ))
    elif kind == "drones":
        db.add(Drone(**common))
        await db.flush()
        db.add(DronePad(
            id=uuid.uuid4(), drone_id=common["id"], key=MusicalKey.E, duration=4,
            status="ready",
        ))
    else:
        db.add(DrumKit(**common, slug=uuid.uuid4().hex, tags=[]))
        await db.flush()
        db.add(DrumSample(
            id=uuid.uuid4(), drum_kit_id=common["id"], label="Kick", status="ready",
        ))
    await db.commit()
    return common["id"]


ACTIONS = {"loops": "loop", "drones": "drone", "drum-kits": "drum_kit"}
KINDS = pytest.mark.parametrize("kind", list(ACTIONS))
CREATES = {
    "loops": ("loops", lambda: dict(
        data={"title": "New", "genre": Genre.afrobeat.value, "bpm": "90",
              "tempo_feel": TempoFeel.mid.value, "price": "0", "is_free": "true"},
        files={"file": _wav()},
    )),
    "drones": ("drones/bulk", lambda: dict(
        data={"title": "New", "keys": "C#,E,G,A#", "is_free": "true"},
        files=[("files", _wav()) for _ in range(4)],
    )),
    "drum-kits": ("drum-kits", lambda: dict(
        data={"title": "New", "sample_labels": "Kick", "is_free": "true"},
        files=[("sample_files", _wav())],
    )),
}


# ── What gets recorded ───────────────────────────────────────────────────────

@KINDS
@pytest.mark.parametrize("prefix, role", [
    (ADMIN, UserRole.admin), (PRODUCER, UserRole.producer),
])
@pytest.mark.asyncio
async def test_creating_is_recorded(client, db_session, kind, prefix, role):
    actor = await _make_user(db_session, role)
    path, payload = CREATES[kind]

    resp = await client.post(f"{prefix}/{path}", headers=_headers(actor), **payload())

    assert resp.status_code in (200, 201), resp.text
    (row,) = await _rows()
    assert row.action == f"{ACTIONS[kind]}.created"
    assert (row.actor_id, row.actor_role) == (actor.id, role.value)
    assert row.details == {"item_id": resp.json()["data"]["id"], "title": "New"}


@KINDS
@pytest.mark.parametrize("prefix", [ADMIN, PRODUCER])
@pytest.mark.asyncio
async def test_editing_records_only_what_changed(client, db_session, kind, prefix):
    owner = await _make_user(db_session, UserRole.producer)
    actor = owner if prefix == PRODUCER else await _make_user(db_session, UserRole.admin)
    item_id = await _seed(db_session, kind, owner)

    # An edit form sends every field back, changed or not.
    resp = await client.put(
        f"{prefix}/{kind}/{item_id}", headers=_headers(actor),
        data={"title": "New", "price": "7.50", "is_free": "false"},
    )

    assert resp.status_code == 200, resp.text
    (row,) = await _rows()
    assert row.action == f"{ACTIONS[kind]}.updated"
    assert row.actor_id == actor.id
    # Whose item it was, so an admin editing a producer's work shows as that.
    assert row.target_user_id == owner.id
    assert row.details == {
        "item_id": str(item_id), "title": "New",
        "changes": {
            "title": {"from": "Old", "to": "New"},
            "price": {"from": "5.00", "to": "7.50"},
        },
    }


@KINDS
@pytest.mark.asyncio
async def test_first_values_and_a_new_thumbnail_are_recorded(client, db_session, kind):
    admin = await _make_user(db_session, UserRole.admin)
    item_id = await _seed(db_session, kind, admin)
    url, headers = f"{ADMIN}/{kind}/{item_id}", _headers(admin)
    image = {"thumbnail": ("t.png", b"image", "image/png")}

    await client.put(
        url, headers=headers, files=image,
        data={"description": "Warm", "desired_price_usd": "2.99"},
    )
    # The same picture again replaces nothing.
    await client.put(url, headers=headers, files=image)

    (row,) = await _rows()
    assert row.details["replaced"] == ["thumbnail"]
    assert row.details["changes"] == {
        "description": {"from": None, "to": "Warm"},
        "desired_price_usd": {"from": None, "to": "2.99"},
    }


@pytest.mark.asyncio
async def test_loop_fields_that_are_not_plain_json_are_recorded(client, db_session):
    admin = await _make_user(db_session, UserRole.admin)
    item_id = await _seed(db_session, "loops", admin)
    genre = next(g for g in Genre if g != Genre.afrobeat)

    resp = await client.put(
        f"{ADMIN}/loops/{item_id}", headers=_headers(admin),
        data={"genre": genre.value, "tags": "a,b"}, files={"file": _wav()},
    )

    assert resp.status_code == 200, resp.text
    (row,) = await _rows()
    assert row.details["replaced"] == ["audio"]
    assert row.details["changes"] == {
        "genre": {"from": Genre.afrobeat.value, "to": genre.value},
        "tags": {"from": ["a"], "to": ["a", "b"]},
    }


@pytest.mark.parametrize("prefix", [ADMIN, PRODUCER])
@pytest.mark.parametrize("kind, part, model, details", [
    ("drones", "pads", DronePad, {"pad": "E"}),
    ("drum-kits", "samples", DrumSample, {"sample": "Kick"}),
])
@pytest.mark.asyncio
async def test_replacing_one_sound_is_an_edit(
    client, db_session, prefix, kind, part, model, details
):
    actor = await _make_user(db_session, UserRole.producer if prefix == PRODUCER else UserRole.admin)
    item_id = await _seed(db_session, kind, actor)
    part_id = await db_session.scalar(select(model.id))

    resp = await client.patch(
        f"{prefix}/{kind}/{item_id}/{part}/{part_id}",
        headers=_headers(actor), files={"file": _wav()},
    )

    assert resp.status_code == 200, resp.text
    (row,) = await _rows()
    assert row.action == f"{ACTIONS[kind]}.updated"
    assert row.details == {
        "item_id": str(item_id), "title": "Old", "replaced": ["audio"], **details
    }


@KINDS
@pytest.mark.asyncio
async def test_deleting_is_recorded(client, db_session, kind):
    owner = await _make_user(db_session, UserRole.producer)
    admin = await _make_user(db_session, UserRole.admin)
    item_id = await _seed(db_session, kind, owner)

    resp = await client.delete(f"{ADMIN}/{kind}/{item_id}", headers=_headers(admin))

    assert resp.status_code == 200, resp.text
    (row,) = await _rows()
    assert row.action == f"{ACTIONS[kind]}.deleted"
    assert (row.actor_id, row.target_user_id) == (admin.id, owner.id)
    assert row.details == {"item_id": str(item_id), "title": "Old"}


@KINDS
@pytest.mark.asyncio
async def test_refused_and_no_op_edits_leave_no_row(client, db_session, kind):
    owner = await _make_user(db_session, UserRole.producer)
    other = await _make_user(db_session, UserRole.producer)
    admin = await _make_user(db_session, UserRole.admin)
    item_id = await _seed(db_session, kind, owner)

    not_theirs = await client.put(
        f"{PRODUCER}/{kind}/{item_id}", headers=_headers(other), data={"title": "X"}
    )
    missing = await client.delete(f"{ADMIN}/{kind}/{uuid.uuid4()}", headers=_headers(admin))
    same = await client.put(
        f"{ADMIN}/{kind}/{item_id}", headers=_headers(admin),
        data={"title": "Old", "price": "5", "is_free": "false"},
    )

    assert [r.status_code for r in (not_theirs, missing, same)] == [403, 404, 200]
    assert await _rows() == []


# ── Deleted accounts ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_deleting_the_owner_erases_the_words_they_wrote(
    client, db_session, fake_redis
):
    """An AI loop is titled with its owner's prompt, so a title can be personal."""
    owner = await _make_user(db_session, UserRole.user)
    admin = await _make_user(db_session, UserRole.admin)
    item_id, owner_id = await _seed(db_session, "loops", owner), owner.id
    url = f"{ADMIN}/loops/{item_id}"
    await client.put(url, headers=_headers(admin), data={"title": "New"})
    await client.delete(url, headers=_headers(admin))

    await auth_service.delete_user(db_session, owner, fake_redis, None)

    rows = await _rows()
    assert [r.action for r in rows] == ["loop.updated", "loop.deleted"]
    for row in rows:
        assert row.details == {"item_id": str(item_id)}
        assert (row.target_user_id, row.target_hash) == (None, subject_hash(owner_id))
