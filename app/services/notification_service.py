"""In-app notifications: the stored list, its unread count, and live delivery.

A notice reaches a user three ways: a row here (the in-app list and badge),
a push through OneSignal, and an email. This module owns the first and tells
the user's open sockets about it. Push and email go out from Celery tasks,
since both call third parties that may be slow or down.

Live delivery works like the admin loop request feed: each user has a Redis
channel, a change publishes to it, and every socket the user has open (phone,
desktop, a second tab) recounts unread once the event reaches it.
"""
import json
import uuid
from datetime import datetime, timezone

import structlog
from redis.asyncio import Redis
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.notification import Notification

log = structlog.get_logger()

CHANNEL_PREFIX = "litmusic:events:notifications:"

EVENT_COUNT = "notifications.count"
EVENT_CREATED = "notification.created"

_KIND_CREATED = "created"
_KIND_CHANGED = "changed"

TYPE_LOOP_REQUEST_STATUS = "loop_request_status"


def channel_for(user_id: uuid.UUID | str) -> str:
    return f"{CHANNEL_PREFIX}{user_id}"


def _redis() -> Redis:
    return Redis.from_url(get_settings().redis_url, decode_responses=True)


async def _publish(user_id: uuid.UUID | str, payload: dict) -> None:
    """Best effort, as with the admin feed: the row is committed and will be
    seen on the next list, count or reconnect even if this never arrives."""
    try:
        async with _redis() as r:
            await r.publish(channel_for(user_id), json.dumps(payload))
    except Exception as exc:  # noqa: BLE001 - delivery is not the change
        log.error(
            "notification_event.publish_failed",
            user_id=str(user_id), kind=payload.get("kind"), error=str(exc),
        )


# --- writing -------------------------------------------------------------------

def add(
    db: AsyncSession,
    user_id: uuid.UUID,
    type: str,
    title: str,
    body: str,
    data: dict | None = None,
) -> Notification:
    """Stage a notification in the caller's transaction.

    Not committed here, so it is saved with whatever caused it or not at all.
    Call ``announce`` once the caller has committed.
    """
    notification = Notification(
        id=uuid.uuid4(), user_id=user_id, type=type, title=title, body=body,
        data=data or {},
    )
    db.add(notification)
    return notification


async def announce(notification: Notification) -> None:
    await _publish(
        notification.user_id,
        {"kind": _KIND_CREATED, "notification_id": str(notification.id)},
    )


async def remove_for_loop_request(
    db: AsyncSession, user_id: uuid.UUID, loop_request_id: uuid.UUID
) -> int:
    """Stage removal of the notices about one request, in the caller's transaction.

    Used when the requester withdraws it: a notice left behind would open a
    request that is no longer there. Call ``announce_changed`` after commit if
    this removed anything.
    """
    result = await db.execute(
        delete(Notification).where(
            Notification.user_id == user_id,
            Notification.type == TYPE_LOOP_REQUEST_STATUS,
            Notification.data["loop_request_id"].astext == str(loop_request_id),
        )
    )
    return result.rowcount


async def relink_loop_request_notices(db: AsyncSession, loop_request) -> int:
    """Stage the request's current ``loop_id`` onto its stored "fulfilled" notices.

    An admin may attach the loop after the request was already marked
    fulfilled; without this the notice the requester taps would still open
    nothing. Push and email already sent stay as they were. Call
    ``announce_changed`` after commit if this changed anything.
    """
    rows = await db.scalars(
        select(Notification).where(
            Notification.user_id == loop_request.user_id,
            Notification.type == TYPE_LOOP_REQUEST_STATUS,
            Notification.data["loop_request_id"].astext == str(loop_request.id),
            Notification.data["status"].astext == "fulfilled",
        )
    )
    changed = 0
    for notification in rows.all():
        data = {k: v for k, v in (notification.data or {}).items() if k != "loop_id"}
        if loop_request.loop_id is not None:
            data["loop_id"] = str(loop_request.loop_id)
        if data != notification.data:
            # A fresh dict, so the JSONB column is seen as changed.
            notification.data = data
            changed += 1
    return changed


async def announce_changed(user_id: uuid.UUID) -> None:
    """The user's list or unread count changed without a new notification."""
    await _publish(user_id, {"kind": _KIND_CHANGED})


async def mark_read(db: AsyncSession, user_id: uuid.UUID, notification_id: uuid.UUID) -> Notification | None:
    """Mark one of the user's own notifications read. None if it is not theirs."""
    notification = await db.get(Notification, notification_id)
    if notification is None or notification.user_id != user_id:
        return None
    if notification.read_at is None:
        notification.read_at = datetime.now(timezone.utc)
        await db.commit()
        await db.refresh(notification)
        await _publish(user_id, {"kind": _KIND_CHANGED})
    return notification


async def mark_all_read(db: AsyncSession, user_id: uuid.UUID) -> int:
    result = await db.execute(
        update(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        .values(read_at=datetime.now(timezone.utc))
    )
    await db.commit()
    if result.rowcount:
        await _publish(user_id, {"kind": _KIND_CHANGED})
    return result.rowcount


# --- reading -------------------------------------------------------------------

async def unread_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    return await db.scalar(
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
    )


async def count_message(db: AsyncSession, user_id: uuid.UUID) -> dict:
    return {"type": EVENT_COUNT, "data": {"unread_count": await unread_count(db, user_id)}}


async def message_for(db: AsyncSession, user_id: uuid.UUID, raw: str) -> dict | None:
    """Turn one published event into what the user's socket sends."""
    from app.schemas.notification import NotificationResponse

    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None

    kind = payload.get("kind")
    if kind == _KIND_CHANGED:
        return await count_message(db, user_id)
    if kind != _KIND_CREATED:
        return None

    try:
        notification_id = uuid.UUID(payload["notification_id"])
    except (KeyError, TypeError, ValueError):
        return await count_message(db, user_id)

    notification = await db.get(Notification, notification_id)
    if notification is None or notification.user_id != user_id:
        return await count_message(db, user_id)

    return {
        "type": EVENT_CREATED,
        "data": {
            "unread_count": await unread_count(db, user_id),
            "notification": NotificationResponse.from_row(notification).model_dump(mode="json"),
        },
    }


# --- loop request status ---------------------------------------------------------

# Short enough for a push banner. The email carries the long version.
_LOOP_REQUEST_STATUS_NOTICE = {
    "in_progress": {
        "title": "We're working on your {what} request",
        "body": '"{song}" by {artist}: we\'ve started on it. We\'ll let you know when it\'s ready.',
    },
    "fulfilled": {
        "title": "Your {what} request is ready",
        "body": '"{song}" by {artist} is now in Kida. Open the app to hear it.',
    },
    "declined": {
        "title": "About your {what} request",
        "body": '"{song}" by {artist} isn\'t one we can make. Send us another anytime.',
    },
}


def loop_request_status_notice(loop_request) -> tuple[str, str, dict] | None:
    """Title, body and data for a status change, or None for a status nobody is
    told about. An admin's own words replace the closing line, as in the email."""
    copy = _LOOP_REQUEST_STATUS_NOTICE.get(loop_request.status)
    if copy is None:
        return None
    what = "stems" if loop_request.request_type == "stems" else "loop"
    title = copy["title"].format(what=what)
    if loop_request.admin_response:
        body = f'"{loop_request.song_title}" by {loop_request.artist_name}: {loop_request.admin_response}'
    else:
        body = copy["body"].format(song=loop_request.song_title, artist=loop_request.artist_name)
    data = {
        "type": TYPE_LOOP_REQUEST_STATUS,
        "loop_request_id": str(loop_request.id),
        "status": loop_request.status,
        "request_type": loop_request.request_type,
    }
    if loop_request.loop_id is not None:
        # Lets the app open the loop's detail page straight from the notice.
        data["loop_id"] = str(loop_request.loop_id)
    return title, body, data
