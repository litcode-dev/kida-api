"""Ordered async mapping with a bounded number of scheduled workers."""
import asyncio


async def bounded_map(fn, items, concurrency: int = 8):
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    items = list(items)
    results = [None] * len(items)
    pending = iter(enumerate(items))

    async def worker():
        for index, item in pending:
            results[index] = await fn(item)

    # TaskGroup cancels and joins siblings on error before callers close
    # resources. Only a fixed number of tasks exist, even for large packs.
    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, len(items))):
                group.create_task(worker())
    except ExceptionGroup as error:
        raise error.exceptions[0] from None
    return results
