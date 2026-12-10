import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.middleware.auth_middleware import get_redis
from app.services import cache_service, redis_service


def _client():
    client = MagicMock()
    client.get = AsyncMock(return_value='{"items": []}')
    client.aclose = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock()
    return client


async def test_auth_and_cache_share_api_pool_until_shutdown(monkeypatch):
    client = _client()
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(redis_service, "_new_client", factory)

    async with redis_service.lifespan():
        for _ in range(10):
            dependency = get_redis()
            assert await anext(dependency) is client
            assert await cache_service.get("example") == {"items": []}
            await dependency.aclose()
        client.aclose.assert_not_awaited()

    factory.assert_called_once()
    client.aclose.assert_awaited_once()
    assert not redis_service._api_clients


def test_task_clients_are_closed_on_their_own_event_loop(monkeypatch):
    clients = []
    loops = []

    def factory():
        client = _client()
        clients.append(client)
        loops.append(asyncio.get_running_loop())
        return client

    monkeypatch.setattr(redis_service, "_new_client", factory)

    async def task():
        async with redis_service.client() as client:
            assert client is clients[-1]

    asyncio.run(task())
    asyncio.run(task())
    assert len(clients) == 2
    assert loops[0] is not loops[1]
    for client in clients:
        client.__aexit__.assert_awaited_once()
    assert not redis_service._api_clients


async def test_lifespan_closes_pool_after_failure(monkeypatch):
    client = _client()
    monkeypatch.setattr(redis_service, "_new_client", lambda: client)

    with pytest.raises(RuntimeError, match="request failed"):
        async with redis_service.lifespan():
            raise RuntimeError("request failed")

    client.aclose.assert_awaited_once()
    assert not redis_service._api_clients
