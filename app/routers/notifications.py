"""Admin notifications over WebSocket.

    ws(s)://<host>/api/v1/admin/notifications/ws?token=<access token>

A browser cannot put an Authorization header on a WebSocket, so the access
token rides in the query string. Clients that can send the header may do that
instead.

Every frame the server sends is JSON, ``{"type": ..., "data": {...}}``:

- ``loop_requests.count`` — ``{"new_count": int}``: how many loop and stems
  requests are still ``new``. Sent once on connect, and again whenever the
  queue changes without a new arrival (an admin moves a request on).
- ``loop_requests.created`` — ``{"new_count", "message", "loop_request"}``: a
  request just came in. ``message`` is a one-line summary to show as-is;
  ``loop_request`` is the same object GET /admin/loop-requests lists.
- ``pong`` — the answer to a ``ping``.

The client may send ``ping`` (keep-alive through proxies that drop idle
connections) or ``refresh`` (re-send the count), either as plain text or as
``{"type": "ping"}``.

A socket is closed with code 4401 when the token is missing, invalid, expired
or belongs to a suspended account — including when an open socket's token
reaches its expiry — and 4403 when the user is not an admin. A browser cannot
read why an upgrade was refused, so the socket is accepted first and closed
with the code; on 4401 the client should refresh its token and reconnect.
"""
import asyncio
import json
from datetime import datetime, timezone

import jwt
import structlog
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from app.database import AsyncSessionLocal
from app.exceptions import UnauthorizedError
from app.middleware.auth_middleware import authenticate_token, get_redis
from app.models.user import ADMIN_ROLES
from app.services import loop_request_notifications

log = structlog.get_logger()

router = APIRouter(prefix="/admin/notifications", tags=["admin"])

CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403

# Each query opens its own short session: one held for the life of the socket
# would pin a pooled connection per open dashboard tab. A module attribute so
# tests can point it at their database.
session_factory = AsyncSessionLocal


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


async def _send_count(websocket: WebSocket) -> None:
    async with session_factory() as db:
        await websocket.send_json(await loop_request_notifications.count_message(db))


async def _relay_events(websocket: WebSocket, pubsub) -> None:
    async for event in pubsub.listen():
        if event.get("type") != "message":
            continue
        async with session_factory() as db:
            message = await loop_request_notifications.message_for(db, event["data"])
        if message is not None:
            await websocket.send_json(message)


async def _answer_client(websocket: WebSocket) -> None:
    while True:
        text = await websocket.receive_text()
        command = text.strip()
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
            await _send_count(websocket)


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:  # noqa: BLE001 - the client may already have gone
        pass


@router.websocket("/ws")
async def admin_notifications(websocket: WebSocket, redis: Redis = Depends(get_redis)):
    await websocket.accept()

    token = _token_from(websocket)
    if not token:
        await websocket.close(code=CLOSE_UNAUTHORIZED, reason="Authentication required")
        return
    try:
        async with session_factory() as db:
            user = await authenticate_token(token, db, redis)
    except UnauthorizedError as exc:
        await websocket.close(code=CLOSE_UNAUTHORIZED, reason=exc.message[:120])
        return
    if user.role not in ADMIN_ROLES:
        await websocket.close(code=CLOSE_FORBIDDEN, reason="Admin access required")
        return

    # Subscribe before the first count, so a request landing in between is
    # still heard about rather than falling into the gap.
    pubsub_redis = loop_request_notifications._redis()
    pubsub = pubsub_redis.pubsub()
    tasks: list[asyncio.Task] = []
    try:
        await pubsub.subscribe(loop_request_notifications.CHANNEL)
        await _send_count(websocket)

        tasks = [
            asyncio.create_task(_relay_events(websocket, pubsub)),
            asyncio.create_task(_answer_client(websocket)),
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
        log.error("admin_notifications.socket_failed", error=str(exc))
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
