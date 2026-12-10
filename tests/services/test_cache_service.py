import fnmatch
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import cache_service


@pytest.mark.parametrize("key_count", [0, 1, 1205])
async def test_invalidation_is_namespaced_and_bounded(monkeypatch, key_count):
    keys = {f"litmusic:cache:drone:list:{n}" for n in range(key_count)}
    keep = {"refresh:token", "litmusic:cache:drum_kit:list:1", "celery:task"}
    keys.update(keep)
    client = MagicMock()
    client.__aenter__.return_value = client

    async def scan_iter(*, match, count):
        for key in sorted(keys):
            if fnmatch.fnmatchcase(key, match):
                yield key

    async def delete(*batch):
        assert 0 < len(batch) <= 500
        keys.difference_update(batch)

    client.scan_iter = scan_iter
    client.delete = AsyncMock(side_effect=delete)
    monkeypatch.setattr(cache_service, "_redis", lambda: client)

    await cache_service.delete_pattern("drone:list:*")

    assert keys == keep
    client.keys.assert_not_called()
    assert client.delete.await_count == (key_count + 499) // 500
