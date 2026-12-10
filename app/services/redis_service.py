"""Reuse Redis connections in the API without sharing them across event loops.

Celery tasks use a fresh asyncio.run() per invocation. Outside the API's
lifespan, clients therefore remain local to the operation that owns them.
Pub/sub clients have a separate lifetime and are not borrowed from this pool.
"""
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from redis.asyncio import Redis

from app.config import get_settings

_api_clients: dict[asyncio.AbstractEventLoop, Redis] = {}


def _new_client() -> Redis:
    return Redis.from_url(
        get_settings().redis_url, decode_responses=True,
        socket_connect_timeout=3, socket_timeout=3,
    )


@asynccontextmanager
async def lifespan() -> AsyncIterator[None]:
    loop = asyncio.get_running_loop()
    redis = _new_client()
    _api_clients[loop] = redis
    try:
        yield
    finally:
        del _api_clients[loop]
        await redis.aclose()


@asynccontextmanager
async def client() -> AsyncIterator[Redis]:
    redis = _api_clients.get(asyncio.get_running_loop())
    if redis is not None:
        # The lifespan owns the pool; a request must not close it.
        yield redis
    else:
        async with _new_client() as redis:
            yield redis
