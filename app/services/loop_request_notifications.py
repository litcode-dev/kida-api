"""Live loop request notifications for the admin dashboard.

The admin dashboard holds a WebSocket open (see ``app.routers.notifications``)
and is told, as it happens, how many requests are waiting in the ``new`` queue
and when a fresh one arrives.

Events travel over Redis pub/sub rather than an in-process list of sockets:
the request that changes the queue and the socket that should hear about it
are usually on different replicas. Each socket subscribes to one channel, and
anything that changes the queue publishes to it.

The count is never carried in the event. Each socket re-counts once the event
reaches it, which is necessarily after the change committed — so two changes
landing at once cannot leave a dashboard showing the older of two counts.
"""
import json
import uuid

import structlog
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.loop_request import LoopRequest
from app.models.user import User

log = structlog.get_logger()

CHANNEL = "litmusic:events:loop_requests"

# What goes to the dashboard. ``count`` is the badge; ``created`` is a new
# request the dashboard can toast, and carries the badge too.
EVENT_COUNT = "loop_requests.count"
EVENT_CREATED = "loop_requests.created"

# Published internally; never sent to a socket as-is.
_KIND_CREATED = "created"
_KIND_CHANGED = "changed"


def _redis() -> Redis:
    return Redis.from_url(get_settings().redis_url, decode_responses=True)


async def _publish(payload: dict) -> None:
    """Best effort: the change is already committed, and a Redis outage must not
    turn it into an error the caller would retry. A dashboard that misses an
    event is corrected by the next one, or by reconnecting."""
    try:
        async with _redis() as r:
            await r.publish(CHANNEL, json.dumps(payload))
    except Exception as exc:  # noqa: BLE001 - notification is not the request
        log.error("loop_request_event.publish_failed", kind=payload.get("kind"), error=str(exc))


async def publish_created(loop_request_id: uuid.UUID) -> None:
    await _publish({"kind": _KIND_CREATED, "loop_request_id": str(loop_request_id)})


async def publish_changed() -> None:
    """The queue moved without a new arrival — a status change, say."""
    await _publish({"kind": _KIND_CHANGED})


async def count_new(db: AsyncSession) -> int:
    return await db.scalar(
        select(func.count())
        .select_from(LoopRequest)
        .where(LoopRequest.status == "new", LoopRequest.deleted_at.is_(None))
    )


def describe(loop_request: LoopRequest, requester_name: str | None) -> str:
    """The one line a toast shows: who asked for what."""
    who = requester_name or "Someone"
    what = "stems for" if loop_request.request_type == "stems" else "a loop of"
    return f'{who} requested {what} "{loop_request.song_title}" by {loop_request.artist_name}'


async def count_message(db: AsyncSession) -> dict:
    return {"type": EVENT_COUNT, "data": {"new_count": await count_new(db)}}


async def message_for(db: AsyncSession, raw: str) -> dict | None:
    """Turn one published event into what a socket sends, or None to send nothing."""
    from app.schemas.loop_request import AdminLoopRequestResponse

    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None

    kind = payload.get("kind")
    if kind == _KIND_CHANGED:
        return await count_message(db)
    if kind != _KIND_CREATED:
        return None

    try:
        loop_request_id = uuid.UUID(payload["loop_request_id"])
    except (KeyError, TypeError, ValueError):
        return await count_message(db)

    row = (
        await db.execute(
            select(LoopRequest, User.full_name, User.email)
            .outerjoin(User, User.id == LoopRequest.user_id)
            .where(LoopRequest.id == loop_request_id, LoopRequest.deleted_at.is_(None))
        )
    ).first()
    if row is None:
        # Gone before the event arrived — the badge is all there is to update.
        return await count_message(db)

    loop_request, full_name, email = row
    item = AdminLoopRequestResponse.model_validate(loop_request)
    item.requester_name = full_name
    item.requester_email = email
    return {
        "type": EVENT_CREATED,
        "data": {
            "new_count": await count_new(db),
            "message": describe(loop_request, full_name),
            "loop_request": item.model_dump(mode="json"),
        },
    }
