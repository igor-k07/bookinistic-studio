"""Shared worker cancellation checks for the catalog import pipeline."""

from __future__ import annotations

from backend.services.worker import JobCancelledError, JobExecutionContext


async def check_running(ctx: JobExecutionContext) -> None:
    if await ctx.is_cancelled():
        raise JobCancelledError("Импорт Ozon отменён")
