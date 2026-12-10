"""Notifications: the user's in-app list, and live feeds over WebSocket.

Two sockets, the same protocol:

    ws(s)://<host>/api/v1/notifications/ws?token=<access token>        any user
    ws(s)://<host>/api/v1/admin/notifications/ws?token=<access token>  admins

A browser cannot put an Authorization header on a WebSocket, so the access
token rides in the query string. Clients that can send the header may do that
instead.

Every frame the server sends is JSON, ``{"type": ..., "data": {...}}``.

User socket:

- ``notifications.count`` — ``{"unread_count": int}``. Sent on connect, and
  whenever notifications are marked read (from this device or another).
- ``notification.created`` — ``{"unread_count", "notification"}``: a new
  in-app notification, the same object GET /notifications lists.

Admin socket:

- ``loop_requests.count`` — ``{"new_count": int}``: how many loop and stems
  requests are still ``new``. Sent on connect, and whenever an admin moves a
  request on.
- ``loop_requests.created`` — ``{"new_count", "message", "loop_request"}``: a
  request just came in. ``message`` is a one-line summary to show as-is;
  ``loop_request`` is the same object GET /admin/loop-requests lists.

Both answer ``ping`` with ``pong``, and ``refresh`` by re-sending the count,
whether sent as plain text or as ``{"type": "ping"}``.

A socket is closed with code 4401 when the token is missing, invalid, expired
or belongs to a suspended account — including when an open socket's token
reaches its expiry — and 4403 when a non-admin opens the admin socket. A
browser cannot read why an upgrade was refused, so the socket is accepted first
and closed with the code; on 4401 the client should refresh its token and
reconnect.
"""
import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import jwt
import structlog
from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_db
from app.exceptions import NotFoundError, UnauthorizedError
from app.middleware.auth_middleware import authenticate_token, get_current_user, get_redis
from app.models.notification import Notification
from app.models.user import ADMIN_ROLES, User
from app.schemas.common import success
from app.schemas.notification import NotificationResponse
from app.services import loop_request_notifications, notification_service

log = structlog.get_logger()

router = APIRouter(prefix="/notifications", tags=["notifications"])
admin_router = APIRouter(prefix="/admin/notifications", tags=["admin"])

CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403

# Each query opens its own short session: one held for the life of the socket
# would pin a pooled connection per open tab or device. A module attribute so
# tests can point it at their database.
session_factory = AsyncSessionLocal


# --- in-app list -------------------------------------------------------------------

@router.get(
    "",
    summary="Your in-app notifications",
    description=(
        "The caller's notifications, newest first, with the unread total for the "
        "badge. `unread_only=true` lists just the unread ones.\n\n"
        "Each has a `type` the app branches on to decide where a tap goes, and a "
        "`data` object with what that screen needs. For `loop_request_status`, "
        "`data` carries `loop_request_id`, `status` and `request_type`."
    ),
    responses={200: {"description": "The caller's notifications"}, 401: {"description": "Authentication required"}},
)
async def list_notifications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    unread_only: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    filters = [Notification.user_id == user.id]
    if unread_only:
        filters.append(Notification.read_at.is_(None))

    total = await db.scalar(select(func.count()).select_from(Notification).where(*filters))
    rows = await db.scalars(
        select(Notification)
        .where(*filters)
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return success({
        "total": total,
        "unread_count": await notification_service.unread_count(db, user.id),
        "page": page,
        "page_size": page_size,
        "items": [NotificationResponse.from_row(r).model_dump(mode="json") for r in rows.all()],
    })


@router.get(
    "/unread-count",
    summary="How many of your notifications are unread",
    responses={200: {"description": "The unread total"}, 401: {"description": "Authentication required"}},
)
async def get_unread_count(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return success({"unread_count": await notification_service.unread_count(db, user.id)})


@router.post(
    "/read-all",
    summary="Mark all your notifications read",
    responses={200: {"description": "How many were marked"}, 401: {"description": "Authentication required"}},
)
async def mark_all_notifications_read(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    marked = await notification_service.mark_all_read(db, user.id)
    return success({"marked": marked, "unread_count": 0})


@router.post(
    "/{notification_id}/read",
    summary="Mark one notification read",
    description="Safe to repeat: a notification already read keeps its first `read_at`.",
    responses={
        200: {"description": "The notification, now read"},
        401: {"description": "Authentication required"},
        404: {"description": "No such notification for this user"},
    },
)
async def mark_notification_read(
    notification_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    notification = await notification_service.mark_read(db, user.id, notification_id)
    if notification is None:
        raise NotFoundError("Notification not found")
    return success({
        "notification": NotificationResponse.from_row(notification).model_dump(mode="json"),
        "unread_count": await notification_service.unread_count(db, user.id),
    })


# --- sockets -----------------------------------------------------------------------

def _token_from(websocket: WebSocket) -> str | None:
    token = websocket.query_params.get("token")
    if token:
        return token
    scheme, _, credentials = websocket.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and credentials:
        return credentials
    return None


def _seconds_until_expiry(token: str) -> float | None:
    # Already verified by authenticate_token; this only reads the claim.
    exp = jwt.decode(token, options={"verify_signature": False}).get("exp")
    if exp is None:
        return None
    return max(0.0, exp - datetime.now(timezone.utc).timestamp())


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:  # noqa: BLE001 - the client may already have gone
        pass


CountFn = Callable[[AsyncSession], Awaitable[dict]]
EventFn = Callable[[AsyncSession, str], Awaitable[dict | None]]


async def _send_count(websocket: WebSocket, count: CountFn) -> None:
    async with session_factory() as db:
        message = await count(db)
    await websocket.send_json(message)


async def _relay_events(websocket: WebSocket, pubsub, on_event: EventFn) -> None:
    async for event in pubsub.listen():
        if event.get("type") != "message":
            continue
        async with session_factory() as db:
            message = await on_event(db, event["data"])
        if message is not None:
            await websocket.send_json(message)


async def _answer_client(websocket: WebSocket, count: CountFn) -> None:
    while True:
        command = (await websocket.receive_text()).strip()
        try:
            parsed = json.loads(command)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            command = str(parsed.get("type", ""))
        command = command.lower()

        if command == "ping":
            await websocket.send_json({"type": "pong", "data": {}})
        elif command == "refresh":
            await _send_count(websocket, count)


async def _authenticate(websocket: WebSocket, redis: Redis, admin_only: bool) -> tuple[User, str] | None:
    """Accept, then close with the right code if the caller may not listen."""
    await websocket.accept()
    token = _token_from(websocket)
    if not token:
        await _close(websocket, CLOSE_UNAUTHORIZED, "Authentication required")
        return None
    try:
        async with session_factory() as db:
            user = await authenticate_token(token, db, redis)
    except UnauthorizedError as exc:
        await _close(websocket, CLOSE_UNAUTHORIZED, exc.message[:120])
        return None
    if admin_only and user.role not in ADMIN_ROLES:
        await _close(websocket, CLOSE_FORBIDDEN, "Admin access required")
        return None
    return user, token


async def _serve(
    websocket: WebSocket,
    token: str,
    redis_factory: Callable[[], Redis],
    channel: str,
    count: CountFn,
    on_event: EventFn,
) -> None:
    # Subscribe before the first count, so a change landing in between is
    # still heard about rather than falling into the gap.
    pubsub_redis = redis_factory()
    pubsub = pubsub_redis.pubsub()
    tasks: list[asyncio.Task] = []
    try:
        await pubsub.subscribe(channel)
        await _send_count(websocket, count)

        tasks = [
            asyncio.create_task(_relay_events(websocket, pubsub, on_event)),
            asyncio.create_task(_answer_client(websocket, count)),
        ]
        expires_in = _seconds_until_expiry(token)
        if expires_in is not None:
            tasks.append(asyncio.create_task(asyncio.sleep(expires_in)))

        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finished = done.pop()
        if expires_in is not None and finished is tasks[-1]:
            await _close(websocket, CLOSE_UNAUTHORIZED, "Token has expired")
        elif finished.exception() is not None:
            raise finished.exception()
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 - Redis or the database, mid-socket
        log.error("notifications.socket_failed", channel=channel, error=str(exc))
        await _close(websocket, 1011, "Notifications unavailable")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await pubsub.unsubscribe()
            await pubsub.aclose()
            await pubsub_redis.aclose()
        except Exception:  # noqa: BLE001 - the socket is gone either way
            pass


@router.websocket("/ws")
async def user_notifications(websocket: WebSocket, redis: Redis = Depends(get_redis)):
    authed = await _authenticate(websocket, redis, admin_only=False)
    if authed is None:
        return
    user, token = authed
    user_id = user.id
    await _serve(
        websocket,
        token,
        notification_service._redis,
        notification_service.channel_for(user_id),
        count=lambda db: notification_service.count_message(db, user_id),
        on_event=lambda db, raw: notification_service.message_for(db, user_id, raw),
    )


@admin_router.websocket("/ws")
async def admin_notifications(websocket: WebSocket, redis: Redis = Depends(get_redis)):
    authed = await _authenticate(websocket, redis, admin_only=True)
    if authed is None:
        return
    _, token = authed
    await _serve(
        websocket,
        token,
        loop_request_notifications._redis,
        loop_request_notifications.CHANNEL,
        count=loop_request_notifications.count_message,
        on_event=loop_request_notifications.message_for,
    )
