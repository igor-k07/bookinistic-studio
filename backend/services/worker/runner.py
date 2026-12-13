"""Async background worker loop (`BackgroundWorker`) polling `background_jobs`."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings, get_settings
from backend.db.models import JOB_TYPES, BackgroundJob, utcnow
from backend.db.session import lock_for_write
from backend.services.worker.errors import JobCancelledError
from backend.services.worker.queue import lock_recognizing_item
from backend.services.worker.recovery import recover_interrupted_jobs
from backend.services.worker.types import (
    JobExecutionContext,
    JobHandler,
    OzonRecoveryReconciler,
    RecoveryReport,
    _is_missing_table_error,
    _validate_job_type,
)

logger = logging.getLogger(__name__)


class BackgroundWorker:
    """Async background worker polling `background_jobs` with per-type concurrency limits."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        settings: Settings | None = None,
        handlers: Mapping[str, JobHandler] | None = None,
        reconciler: OzonRecoveryReconciler | None = None,
        poll_interval_seconds: float = 0.5,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings or get_settings()
        self._handlers: dict[str, JobHandler] = {}
        self._reconciler = reconciler
        self._poll_interval = max(float(poll_interval_seconds), 0.05)

        self._concurrency_limits: dict[str, int] = {
            "recognize_item": max(int(self._settings.ai_max_concurrent_jobs), 1),
            "ozon_upload": 1,
            "ozon_restore": 1,
            "ozon_poll_task": 2,
            "ozon_catalog_sync": 1,
        }
        self._in_flight_by_type: dict[str, int] = {jt: 0 for jt in JOB_TYPES}
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._running = False

        if handlers:
            for job_type, handler in handlers.items():
                self.register_handler(job_type, handler)

    @property
    def is_running(self) -> bool:
        """Return True while the worker dispatch loop is active."""
        return self._running

    @property
    def active_task_count(self) -> int:
        """Return number of currently executing job tasks."""
        return len(self._active_tasks)

    @property
    def registered_job_types(self) -> list[str]:
        """Return sorted list of job types that currently have registered handlers."""
        return sorted(self._handlers.keys())

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        """Register an async handler for `job_type`."""
        _validate_job_type(job_type)
        self._handlers[job_type] = handler
        self.notify()

    def set_reconciler(self, reconciler: OzonRecoveryReconciler | None) -> None:
        """Register or replace the startup reconciler for interrupted Ozon jobs."""
        self._reconciler = reconciler

    def notify(self) -> None:
        """Wake the worker loop immediately to check for newly queued jobs."""
        self._wake_event.set()

    async def start(self) -> RecoveryReport:
        """Run safe startup recovery and start the async background dispatch loop."""
        report = await recover_interrupted_jobs(
            self._session_factory,
            reconciler=self._reconciler,
        )
        if self._running:
            return report

        self._stop_event.clear()
        self._wake_event.set()
        self._running = True
        self._loop_task = asyncio.create_task(
            self._run_loop(),
            name="background-jobs-worker-loop",
        )
        return report

    async def stop(self, *, timeout: float = 5.0) -> None:
        """Stop claiming new jobs and gracefully drain active tasks up to `timeout`."""
        self._running = False
        self._stop_event.set()
        self._wake_event.set()

        if self._loop_task is not None:
            try:
                await asyncio.wait_for(self._loop_task, timeout=timeout)
            except TimeoutError:
                self._loop_task.cancel()
                await asyncio.gather(self._loop_task, return_exceptions=True)
            except asyncio.CancelledError:
                pass
            finally:
                self._loop_task = None

        if self._active_tasks:
            tasks_snapshot = list(self._active_tasks)
            _, pending = await asyncio.wait(tasks_snapshot, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def _eligible_job_types(self) -> list[str]:
        eligible: list[str] = []
        serial = {"ozon_upload", "ozon_restore", "ozon_poll_task"}
        publishing = any(self._in_flight_by_type[key] for key in serial)
        for job_type in self._handlers:
            if publishing and job_type in serial:
                continue
            limit = self._concurrency_limits.get(job_type, 1)
            if self._in_flight_by_type.get(job_type, 0) < limit:
                eligible.append(job_type)
        return eligible

    async def claim_next_job(self) -> BackgroundJob | None:
        """Atomically claim the oldest eligible `queued` job (`queued` -> `running`)."""
        eligible_types = self._eligible_job_types()
        if not eligible_types:
            return None

        try:
            async with self._session_factory() as session:
                stmt = (
                    select(BackgroundJob)
                    .where(
                        BackgroundJob.status == "queued",
                        BackgroundJob.job_type.in_(eligible_types),
                    )
                    .order_by(BackgroundJob.created_at.asc(), BackgroundJob.id.asc())
                    .limit(1)
                )
                result = await lock_for_write(session, stmt, skip_locked=True)
                job = result.scalar_one_or_none()
                if job is None:
                    return None

                job.status = "running"
                job.attempts += 1
                job.started_at = utcnow()
                job.finished_at = None
                job.error_message = None
                await session.commit()
                return job
        except OperationalError as exc:
            if _is_missing_table_error(exc):
                return None
            raise

    async def _is_job_cancelled(self, job_id: int) -> bool:
        async with self._session_factory() as session:
            result = await session.execute(
                select(BackgroundJob.status).where(BackgroundJob.id == job_id),
            )
            status = result.scalar_one_or_none()
            return status == "cancelled"

    async def _finalize_job(
        self,
        job_id: int,
        *,
        status: Literal["done", "failed", "cancelled"],
        error_message: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            item = await lock_recognizing_item(session, job_id) if status != "done" else None
            locked = await lock_for_write(
                session,
                select(BackgroundJob).where(BackgroundJob.id == job_id),
            )
            job = locked.scalar_one_or_none()
            if job is None:
                return
            # Preserve an external cancellation that arrived while the handler was running
            if job.status not in {"queued", "running"}:
                return

            if item is not None and item.workflow_status == "recognizing":
                previous = job.payload_json.get("previous_workflow_status", "draft")
                item.workflow_status = "error" if status == "failed" else previous
                item.version += 1
            job.status = status
            job.finished_at = utcnow()
            job.error_message = error_message
            await session.commit()

    async def _execute_claimed_job(self, job: BackgroundJob) -> None:
        handler = self._handlers.get(job.job_type)
        if handler is None:
            await self._finalize_job(
                job.id,
                status="failed",
                error_message=f"No handler registered for job_type={job.job_type!r}",
            )
            return

        ctx = JobExecutionContext(
            job_id=job.id,
            job_type=job.job_type,
            item_id=job.item_id,
            account_id=job.account_id,
            triggered_by_user_id=job.triggered_by_user_id,
            payload=dict(job.payload_json or {}),
            attempts=job.attempts,
            session_factory=self._session_factory,
            settings=self._settings,
            is_cancelled=lambda: self._is_job_cancelled(job.id),
        )

        try:
            await handler(ctx)
        except JobCancelledError as exc:
            await self._finalize_job(
                job.id,
                status="cancelled",
                error_message=str(exc) or None,
            )
        except asyncio.CancelledError:
            # Server shutdown cancelled the task; leave DB status untouched (`running`)
            # so next startup's safe recovery decides what to do.
            raise
        except Exception as exc:
            logger.exception(
                "Background job %s (%s) failed: %s",
                job.id,
                job.job_type,
                exc,
            )
            await self._finalize_job(
                job.id,
                status="failed",
                error_message=f"{type(exc).__name__}: {exc}",
            )
        else:
            await self._finalize_job(job.id, status="done", error_message=None)

    def _spawn_job_task(self, job: BackgroundJob) -> asyncio.Task[None]:
        self._in_flight_by_type[job.job_type] = (
            self._in_flight_by_type.get(job.job_type, 0) + 1
        )
        task = asyncio.create_task(
            self._execute_claimed_job(job),
            name=f"bg-job-{job.id}-{job.job_type}",
        )
        self._active_tasks.add(task)

        def _on_done(finished_task: asyncio.Task[None]) -> None:
            self._active_tasks.discard(finished_task)
            self._in_flight_by_type[job.job_type] = max(
                self._in_flight_by_type.get(job.job_type, 1) - 1,
                0,
            )
            self.notify()

        task.add_done_callback(_on_done)
        return task

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()

            try:
                while not self._stop_event.is_set():
                    claimed = await self.claim_next_job()
                    if claimed is None:
                        break
                    self._spawn_job_task(claimed)
            except Exception as exc:
                logger.exception("Unexpected error in background worker poll loop: %s", exc)

            if self._stop_event.is_set():
                break

            try:
                await asyncio.wait_for(
                    self._wake_event.wait(),
                    timeout=self._poll_interval,
                )
            except TimeoutError:
                continue
