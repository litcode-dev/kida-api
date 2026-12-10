"""Simple Redis-backed cache service.

Keys are namespaced under ``litmusic:cache:`` to avoid clashing with auth
refresh tokens or Celery data stored in the same Redis instance.
"""
import asyncio
import json
import uuid
from app.exceptions import AppError
from app.services import redis_service

# TTLs
TTL_DRONE_CATEGORIES = 3600   # 1 hour  – categories change infrequently
TTL_DRONE_TITLES = 300        # 5 minutes
TTL_DRONE_LIST = 300          # 5 minutes — invalidated explicitly on writes
TTL_DRUM_KIT_LIST = 300       # 5 minutes
TTL_DRUM_KIT_DETAIL = 600     # 10 minutes

_PREFIX = "litmusic:cache:"
_DELETE_BATCH_SIZE = 500

_LOCK_TTL = 30           # must outlive the bounded fetch below
_LOCK_POLL_INTERVAL = 0.05   # 50 ms between polls
_LOCK_WAIT_SECONDS = 35
_FETCH_TIMEOUT = 25

_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
_PUBLISH = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[2], ARGV[2], 'EX', ARGV[3])
    redis.call('del', KEYS[1])
    return 1
end
return 0
"""


def _redis():
    return redis_service.client()


async def get(key: str) -> dict | list | None:
    async with _redis() as r:
        raw = await r.get(f"{_PREFIX}{key}")
    return json.loads(raw) if raw else None


async def set(key: str, value: dict | list, ttl: int) -> None:
    async with _redis() as r:
        await r.set(f"{_PREFIX}{key}", json.dumps(value), ex=ttl)


async def delete(key: str) -> None:
    async with _redis() as r:
        await r.delete(f"{_PREFIX}{key}")


async def delete_pattern(pattern: str) -> None:
    """Invalidate matching entries without blocking Redis with a full KEYS scan."""
    async with _redis() as r:
        keys = []
        async for key in r.scan_iter(
            match=f"{_PREFIX}{pattern}", count=_DELETE_BATCH_SIZE
        ):
            keys.append(key)
            if len(keys) >= _DELETE_BATCH_SIZE:
                await r.delete(*keys)
                keys.clear()
        if keys:
            await r.delete(*keys)


async def get_or_set(key: str, fetch_fn, ttl: int) -> dict | list:
    """Cache-aside with a Redis lock to prevent stampede.

    Waiters retry the lock when its owner fails or expires. They never bypass
    it with simultaneous database fetches. Both publication and release check
    ownership, so a late owner cannot overwrite a successor's value or lock.
    """
    full_key = f"{_PREFIX}{key}"
    lock_key = f"{_PREFIX}lock:{key}"
    token = uuid.uuid4().hex
    deadline = asyncio.get_running_loop().time() + _LOCK_WAIT_SECONDS

    async with _redis() as r:
        while True:
            raw = await r.get(full_key)
            if raw is not None:
                return json.loads(raw)
            if await r.set(lock_key, token, nx=True, px=int(_LOCK_TTL * 1000)):
                try:
                    async with asyncio.timeout(_FETCH_TIMEOUT):
                        raw = await r.get(full_key)
                        if raw is not None:
                            return json.loads(raw)
                        value = await fetch_fn()
                        published = await r.eval(
                            _PUBLISH, 2, lock_key, full_key,
                            token, json.dumps(value), ttl,
                        )
                        if published:
                            return value
                except TimeoutError as exc:
                    raise AppError("Catalogue is busy; please retry shortly", status_code=503) from exc
                finally:
                    await r.eval(_RELEASE, 1, lock_key, token)
            if asyncio.get_running_loop().time() >= deadline:
                raise AppError("Catalogue is busy; please retry shortly", status_code=503)
            await asyncio.sleep(_LOCK_POLL_INTERVAL)
