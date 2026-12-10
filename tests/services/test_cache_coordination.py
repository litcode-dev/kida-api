import asyncio
import json
import time

import pytest

from app.exceptions import AppError
from app.services import cache_service


class MemoryRedis:
    def __init__(self):
        self.values, self.expires = {}, {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def get(self, key):
        if self.expires.get(key, float('inf')) <= time.monotonic():
            self.values.pop(key, None)
        return self.values.get(key)

    async def set(self, key, value, nx=False, px=None):
        if nx and await self.get(key) is not None:
            return None
        self.values[key] = value
        if px is not None:
            self.expires[key] = time.monotonic() + px / 1000
        return True

    async def eval(self, script, numkeys, lock, *args):
        if numkeys == 2:
            full_key, token, value, ttl = args
        else:
            token, = args
        if await self.get(lock) != token:
            return 0
        if numkeys == 2:
            self.values[full_key] = value
        self.values.pop(lock, None)
        return 1


@pytest.fixture
def redis(monkeypatch):
    client = MemoryRedis()
    monkeypatch.setattr(cache_service, '_redis', lambda: client)
    monkeypatch.setattr(cache_service, '_LOCK_POLL_INTERVAL', 0.001)
    return client


async def test_slow_miss_does_not_fan_out_fetches(redis):
    started, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return {'value': 1}

    tasks = [asyncio.create_task(cache_service.get_or_set('test', fetch, 30)) for _ in range(20)]
    await started.wait()
    # Exceed the old one-second fallback window.
    await asyncio.sleep(1.05)
    assert calls == 1
    finish.set()
    assert await asyncio.gather(*tasks) == [{'value': 1}] * 20
    assert calls == 1


async def test_expired_owner_cannot_publish_over_a_successor_or_delete_its_lock(redis):
    lock = 'litmusic:cache:lock:test'
    full = 'litmusic:cache:test'

    async def fetch():
        redis.values[lock] = 'new-owner'
        redis.values[full] = json.dumps({'value': 'new'})
        return {'value': 'old'}

    assert await cache_service.get_or_set('test', fetch, 30) == {'value': 'new'}
    assert redis.values[lock] == 'new-owner'


async def test_failed_owner_releases_lock_for_the_next_request(redis):
    async def fail():
        raise RuntimeError('db unavailable')
    with pytest.raises(RuntimeError):
        await cache_service.get_or_set('test', fail, 30)
    assert 'litmusic:cache:lock:test' not in redis.values
    async def succeed():
        return []
    assert await cache_service.get_or_set('test', succeed, 30) == []


async def test_wait_timeout_refuses_to_bypass_an_active_owner(redis, monkeypatch):
    monkeypatch.setattr(cache_service, '_LOCK_WAIT_SECONDS', 0.005)
    await redis.set('litmusic:cache:lock:test', 'owner')
    async def forbidden():
        pytest.fail('A waiter bypassed the lock')
    with pytest.raises(AppError) as error:
        await cache_service.get_or_set('test', forbidden, 30)
    assert error.value.status_code == 503
    assert redis.values['litmusic:cache:lock:test'] == 'owner'


async def test_fetch_timeout_cleans_up_the_lock(redis, monkeypatch):
    monkeypatch.setattr(cache_service, '_FETCH_TIMEOUT', 0.005)
    async def stuck():
        await asyncio.Event().wait()
    with pytest.raises(AppError) as error:
        await cache_service.get_or_set('test', stuck, 30)
    assert error.value.status_code == 503
    assert 'litmusic:cache:lock:test' not in redis.values
