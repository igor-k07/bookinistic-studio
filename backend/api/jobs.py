"""API endpoints for inspecting and managing the `background_jobs` queue."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import BackgroundJob
from backend.db.session import get_db_session
from backend.services.worker import (
    BackgroundWorker,
    JobNotCancellableError,
    JobNotFoundError,
    cancel_job,
)

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

JobTypeLiteral = Literal[
    "recognize_item",
    "ozon_upload",
    "ozon_restore",
    "ozon_poll_task",
    "ozon_catalog_sync",
]
JobStatusLiteral = Literal["queued", "running", "done", "failed", "cancelled"]


class BackgroundJobResponse(BaseModel):
    """Serialized representation of a `background_jobs` row."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    job_type: JobTypeLiteral
    item_id: str | None
    account_id: int | None
    triggered_by_user_id: int | None
    payload_json: dict[str, Any]
    status: JobStatusLiteral
    attempts: int
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class BackgroundJobListResponse(BaseModel):
    """Paginated list of background jobs."""

    items: list[BackgroundJobResponse]
    total: int


class WorkerStatusResponse(BaseModel):
    """Live worker state and active queue counters."""

    running: bool
    active_tasks: int
    registered_handlers: list[str]
    queued_count: int
    running_count: int


class JobCancelRequest(BaseModel):
    """Optional cancellation reason."""

    reason: str | None = None


@router.get("", response_model=BackgroundJobListResponse)
async def list_jobs(
    status: JobStatusLiteral | None = Query(default=None),
    job_type: JobTypeLiteral | None = Query(default=None),
    item_id: str | None = Query(default=None),
    account_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> BackgroundJobListResponse:
    """List background jobs with optional filtering by status, type, item, or account."""
    filters = []
    if status is not None:
        filters.append(BackgroundJob.status == status)
    if job_type is not None:
        filters.append(BackgroundJob.job_type == job_type)
    if item_id is not None:
        filters.append(BackgroundJob.item_id == item_id)
    if account_id is not None:
        filters.append(BackgroundJob.account_id == account_id)

    total_stmt = select(func.count(BackgroundJob.id)).where(*filters)
    total = int((await session.execute(total_stmt)).scalar_one())

    items_stmt = (
        select(BackgroundJob)
        .where(*filters)
        .order_by(BackgroundJob.created_at.desc(), BackgroundJob.id.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = list((await session.execute(items_stmt)).scalars().all())
    return BackgroundJobListResponse(
        items=[BackgroundJobResponse.model_validate(row) for row in rows],
        total=total,
    )


@router.get("/status", response_model=WorkerStatusResponse)
async def get_worker_status(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> WorkerStatusResponse:
    """Return current worker status and counts of queued/running jobs."""
    worker: BackgroundWorker | None = getattr(request.app.state, "worker", None)

    queued_count = int(
        (
            await session.execute(
                select(func.count(BackgroundJob.id)).where(BackgroundJob.status == "queued"),
            )
        ).scalar_one(),
    )
    running_count = int(
        (
            await session.execute(
                select(func.count(BackgroundJob.id)).where(BackgroundJob.status == "running"),
            )
        ).scalar_one(),
    )
    return WorkerStatusResponse(
        running=bool(worker.is_running) if worker is not None else False,
        active_tasks=worker.active_task_count if worker is not None else 0,
        registered_handlers=worker.registered_job_types if worker is not None else [],
        queued_count=queued_count,
        running_count=running_count,
    )


@router.get("/{job_id}", response_model=BackgroundJobResponse)
async def get_job(
    job_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> BackgroundJobResponse:
    """Return a single background job by ID."""
    job = await session.get(BackgroundJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return BackgroundJobResponse.model_validate(job)


@router.post("/{job_id}/cancel", response_model=BackgroundJobResponse)
async def cancel_job_endpoint(
    job_id: int,
    body: JobCancelRequest | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> BackgroundJobResponse:
    """Cancel a `queued` or `running` background job."""
    reason = body.reason if body is not None else None
    try:
        job = await cancel_job(session, job_id, reason=reason)
        await session.commit()
    except JobNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except JobNotCancellableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return BackgroundJobResponse.model_validate(job)

