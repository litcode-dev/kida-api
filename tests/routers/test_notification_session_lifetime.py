from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from app.routers import notifications


async def test_count_releases_database_connection_before_sending(monkeypatch):
    active = False

    @asynccontextmanager
    async def session():
        nonlocal active
        active = True
        try:
            yield object()
        finally:
            active = False

    async def count(db):
        assert active
        return {"type": "notifications.count", "data": {"unread_count": 2}}

    async def send(message):
        assert not active, "A slow WebSocket must not hold a database connection"
        assert message["data"]["unread_count"] == 2

    monkeypatch.setattr(notifications, "session_factory", session)
    websocket = AsyncMock()
    websocket.send_json.side_effect = send
    await notifications._send_count(websocket, count)
    websocket.send_json.assert_awaited_once()
