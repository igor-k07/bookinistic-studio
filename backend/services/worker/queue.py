"""Database queue mutations (`enqueue_job`, `cancel_job`, `cancel_active_item_jobs`)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import BackgroundJob, Item, utcnow
from backend.db.session import lock_for_write
from backend.services.worker.errors import (
    DuplicateActiveJobError,
    JobNotCancellableError,
    JobNotFoundError,
)
from backend.services.worker.types import _validate_job_type


async def enqueue_job(
    session: AsyncSession,
    *,
    job_type: str,
    item_id: str | None = None,
    account_id: int | None = None,
    triggered_by_user_id: int | None = None,
    payload: dict[str, Any] | None = None,
) -> BackgroundJob:
    """Insert a new `queued` job into `background_jobs`, guarding against double-clicks.

    Uses a nested savepoint so partial-unique-index violations raise `DuplicateActiveJobError`
    without rolling back unrelated work in the caller's session.
    """
    _validate_job_type(job_type)

    job = BackgroundJob(
        job_type=job_type,
        item_id=item_id,
        account_id=account_id,
        triggered_by_user_id=triggered_by_user_id,
        payload_json=dict(payload) if payload is not None else {},
        status="queued",
        attempts=0,
    )
    try:
        async with session.begin_nested():
            session.add(job)
            await session.flush()
    except IntegrityError as exc:
        err_text = str(exc).lower()
        if (
            "uq_background_jobs_active" in err_text
            or "unique constraint failed: background_jobs" in err_text
            or "duplicate key value violates unique constraint" in err_text
        ):
            raise DuplicateActiveJobError(
                job_type,
                item_id=item_id,
                account_id=account_id,
            ) from exc
        raise
    return job


async def lock_recognizing_item(session: AsyncSession, job_id: int) -> Item | None:
    """Follow the item -> job lock order used by recognition, photo edits and enqueue."""
    item_id = select(BackgroundJob.item_id).where(
        BackgroundJob.id == job_id, BackgroundJob.job_type == "recognize_item",
    ).scalar_subquery()
    result = await lock_for_write(session, select(Item).where(Item.id == item_id))
    return result.scalar_one_or_none()


async def cancel_job(
    session: AsyncSession,
    job_id: int,
    *,
    reason: str | None = None,
) -> BackgroundJob:
    """Cancel a `queued` or `running` job in the database."""
    item = await lock_recognizing_item(session, job_id)
    result = await lock_for_write(
        session,
        select(BackgroundJob).where(BackgroundJob.id == job_id),
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise JobNotFoundError(f"Job {job_id} not found")
    if job.status not in ("queued", "running"):
        raise JobNotCancellableError(
            f"Job {job_id} is already in terminal status '{job.status}'",
        )

    if job.status == "running" and job.job_type in {"ozon_upload", "ozon_restore", "ozon_poll_task"}:
        raise JobNotCancellableError("Дождитесь ответа Ozon. Отменить отправленный запрос нельзя.")
    if item is not None and item.workflow_status == "recognizing":
        previous = job.payload_json.get("previous_workflow_status")
        item.workflow_status = previous if previous in {"review", "error"} else "draft"
        item.version += 1
    job.status = "cancelled"
    job.finished_at = utcnow()
    if reason is not None:
        job.error_message = reason
    await session.flush()
    return job


async def cancel_active_item_jobs(
    session: AsyncSession,
    *,
    item_id: str,
    job_type: str,
    reason: str | None = None,
) -> list[int]:
    """Cancel all active (`queued` / `running`) jobs of `job_type` for `item_id`."""
    _validate_job_type(job_type)
    result = await lock_for_write(
        session,
        select(BackgroundJob).where(
            BackgroundJob.item_id == item_id,
            BackgroundJob.job_type == job_type,
            BackgroundJob.status.in_(("queued", "running")),
        ),
    )
    jobs = list(result.scalars().all())
    now = utcnow()
    cancelled_ids: list[int] = []
    for job in jobs:
        job.status = "cancelled"
        job.finished_at = now
        if reason is not None:
            job.error_message = reason
        cancelled_ids.append(job.id)
    if cancelled_ids:
        await session.flush()
    return cancelled_ids


async def invalidate_recognition(session: AsyncSession, item: Item, *, reason: str) -> None:
    """Cancel recognition under the caller's item lock and restore the prior workflow status."""
    cancelled = await cancel_active_item_jobs(
        session, item_id=item.id, job_type="recognize_item", reason=reason,
    )
    if item.workflow_status == "recognizing":
        job = await session.get(BackgroundJob, cancelled[0]) if cancelled else None
        previous = job.payload_json.get("previous_workflow_status") if job else None
        item.workflow_status = previous if previous in ("review", "error") else "draft"
