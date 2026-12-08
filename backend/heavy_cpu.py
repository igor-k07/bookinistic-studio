"""One limit for media decoding and search CPU work in the application event loop."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TypeVar
from weakref import WeakKeyDictionary

from backend.config import get_settings

_Result = TypeVar("_Result")
_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def get_heavy_cpu_semaphore(max_concurrency: int | None = None) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _semaphores:
        limit = (
            get_settings().media_max_concurrent_jobs
            if max_concurrency is None else max_concurrency
        )
        _semaphores[loop] = asyncio.Semaphore(max(1, min(2, limit)))
    return _semaphores[loop]


async def run_heavy_cpu(function: Callable[..., _Result], *args: object) -> _Result:
    async with get_heavy_cpu_semaphore():
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The thread still owns its inputs (such as an upload stream) and CPU slot.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise
