"""Publish Celery jobs without blocking the API event loop."""
import asyncio
from typing import Any


async def enqueue(task: Any, *args: Any, **kwargs: Any) -> Any:
    # Await publication so callers retain their existing ordering and error
    # handling. Only the synchronous broker operation runs in a worker thread.
    return await asyncio.to_thread(task.delay, *args, **kwargs)
