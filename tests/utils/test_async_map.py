import asyncio
import pytest
from app.utils.async_map import bounded_map


async def test_mapping_is_ordered_and_limits_active_work():
    active = peak = 0
    async def transform(value):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return value * 2
    assert await bounded_map(transform, range(1000), concurrency=4) == [v * 2 for v in range(1000)]
    assert peak == 4


async def test_mapping_cancels_and_joins_workers_on_failure():
    active = 0
    async def transform(value):
        nonlocal active
        active += 1
        try:
            if value == 0:
                await asyncio.sleep(0)
                raise RuntimeError('failed')
            await asyncio.Event().wait()
        finally:
            active -= 1
    with pytest.raises(RuntimeError, match='failed'):
        await bounded_map(transform, range(100), concurrency=4)
    assert active == 0
