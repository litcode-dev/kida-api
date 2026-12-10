import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.tasks.dispatch import enqueue


async def test_broker_publication_does_not_block_the_event_loop():
    started, release = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    heartbeat = asyncio.Event()

    def publish(*args, **kwargs):
        started.set()
        loop.call_soon_threadsafe(heartbeat.set)
        assert release.wait(2), "The event loop could not release broker publication"
        return args, kwargs

    job = asyncio.create_task(enqueue(SimpleNamespace(delay=publish), "job", value=7))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        await asyncio.wait_for(heartbeat.wait(), 1)
        assert not job.done()
    finally:
        release.set()
    assert await job == (("job",), {"value": 7})


async def test_publication_errors_reach_the_original_callers():
    delay = Mock(side_effect=RuntimeError("broker unavailable"))
    with pytest.raises(RuntimeError, match="broker unavailable"):
        await enqueue(SimpleNamespace(delay=delay), "job")
    delay.assert_called_once_with("job")
