"""Persistent DB-backed background job queue (`background_jobs`) and safe startup recovery.

Implements ARCHITECTURE.md §3.2 #11 and AGENTS.md invariants #9, #10, #11, #12:
- All jobs live in the `background_jobs` table protected by two partial unique indexes
  against double-clicks (`item_id` + `job_type`, `account_id` + `job_type`).
- Short DB transactions: claim -> close session -> run async handler -> finalize in a
  new short session. Network calls (Ozon / AI) NEVER hold an open SQLite transaction.
- Safe startup recovery:
  * `recognize_item` and `ozon_poll_task` interrupted in `running` -> `queued`.
  * `ozon_upload` and `ozon_restore` interrupted in `running` are NEVER blindly re-sent:
    they consult an optional Ozon reconciler (outside DB transactions) or transition to
    `failed` with an explicit operator message.
  * `ozon_catalog_sync` interrupted in `running` -> `failed` (safe manual re-trigger).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings, get_settings
from backend.db.models import JOB_TYPES, BackgroundJob, utcnow
from backend.db.session import lock_for_write

logger = logging.getLogger(__name__)

SAFE_REQUEUE_JOB_TYPES: frozenset[str] = frozenset(
    {"recognize_item", "ozon_poll_task"},
)
NON_IDEMPOTENT_OZON_JOB_TYPES: frozenset[str] = frozenset(
    {"ozon_upload", "ozon_restore"},
)

_INTERRUPTED_ERROR_MESSAGES: dict[str, str] = {
    "ozon_upload": (
        "Выгрузка на Ozon прервана перезапуском сервера. Повторная отправка вслепую "
        "заблокирована — проверьте статус карточки на Ozon перед повтором."
    ),
    "ozon_restore": (
        "Восстановление на Ozon прервано перезапуском сервера. Повторная отправка вслепую "
        "заблокирована — проверьте статус карточки на Ozon перед повтором."
    ),
    "ozon_catalog_sync": (
        "Синхронизация каталога Ozon прервана перезапуском сервера — "
        "запустите обновление каталога повторно."
    ),
}


class WorkerError(Exception):
    """Base exception for background queue operations."""


class InvalidJobTypeError(WorkerError):
    """Raised when an unknown `job_type` is requested."""


class DuplicateActiveJobError(WorkerError):
    """Raised when an active (`queued` or `running`) job already exists for the target."""

    def __init__(
        self,
        job_type: str,
        *,
        item_id: str | None = None,
        account_id: int | None = None,
    ) -> None:
        self.job_type = job_type
        self.item_id = item_id
        self.account_id = account_id
        target = f"item_id={item_id}" if item_id is not None else f"account_id={account_id}"
        super().__init__(f"Active job '{job_type}' already exists for {target}")


class JobNotFoundError(WorkerError):
    """Raised when a job ID does not exist."""


class JobNotCancellableError(WorkerError):
    """Raised when attempting to cancel a job that is already in a terminal state."""


class JobCancelledError(WorkerError):
    """Raised by a handler when it stops cleanly due to job cancellation."""


@dataclass(frozen=True, slots=True)
class RecoveryDecision:
    """Decision returned by an external Ozon reconciler for an interrupted job."""

    action: Literal["requeue", "mark_done", "mark_failed"]
    error_message: str | None = None


OzonRecoveryReconciler = Callable[[BackgroundJob], Awaitable[RecoveryDecision]]


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    """Summary of startup recovery for interrupted `running` jobs."""

    requeued_ids: tuple[int, ...] = ()
    failed_ids: tuple[int, ...] = ()
    reconciled_done_ids: tuple[int, ...] = ()
    skipped_missing_table: bool = False


@dataclass(frozen=True, slots=True)
class JobExecutionContext:
    """Runtime context passed to a registered job handler (outside any DB transaction)."""

    job_id: int
    job_type: str
    item_id: str | None
    account_id: int | None
    triggered_by_user_id: int | None
    payload: dict[str, Any]
    attempts: int
    session_factory: async_sessionmaker[AsyncSession]
    settings: Settings
    is_cancelled: Callable[[], Awaitable[bool]]


JobHandler = Callable[[JobExecutionContext], Awaitable[Any]]


def _validate_job_type(job_type: str) -> None:
    if job_type not in JOB_TYPES:
        raise InvalidJobTypeError(
            f"Unsupported job_type {job_type!r}; expected one of {JOB_TYPES}",
        )


def _is_missing_table_error(exc: OperationalError) -> bool:
    text = str(exc).lower()
    return "no such table" in text or "undefined_table" in text or "does not exist" in text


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


async def cancel_job(
    session: AsyncSession,
    job_id: int,
    *,
    reason: str | None = None,
) -> BackgroundJob:
    """Cancel a `queued` or `running` job in the database."""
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


async def recover_interrupted_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    reconciler: OzonRecoveryReconciler | None = None,
) -> RecoveryReport:
    """Safely recover jobs left in `running` state after an unclean server shutdown.

    - `recognize_item` and `ozon_poll_task` -> `queued` (safe to re-run).
    - `ozon_upload` and `ozon_restore` -> reconciled via optional `reconciler`
      (strictly outside DB transactions) or marked `failed` so they are NEVER
      blindly re-sent to Ozon.
    - `ozon_catalog_sync` -> `failed` (operator can re-trigger sync cleanly).
    """
    try:
        async with session_factory() as session:
            result = await session.execute(
                select(BackgroundJob)
                .where(BackgroundJob.status == "running")
                .order_by(BackgroundJob.created_at.asc(), BackgroundJob.id.asc()),
            )
            interrupted = list(result.scalars().all())
    except OperationalError as exc:
        if _is_missing_table_error(exc):
            logger.warning(
                "Skipping startup job recovery because `background_jobs` table does not exist yet.",
            )
            return RecoveryReport(skipped_missing_table=True)
        raise

    if not interrupted:
        return RecoveryReport()

    requeued_ids: list[int] = []
    failed_ids: list[int] = []
    reconciled_done_ids: list[int] = []

    for job_snapshot in interrupted:
        decision: RecoveryDecision
        if job_snapshot.job_type in SAFE_REQUEUE_JOB_TYPES:
            decision = RecoveryDecision(action="requeue")
        elif (
            job_snapshot.job_type in NON_IDEMPOTENT_OZON_JOB_TYPES
            and reconciler is not None
        ):
            try:
                decision = await reconciler(job_snapshot)
            except Exception as exc:
                logger.exception(
                    "Ozon reconciler failed for interrupted job %s (%s): %s",
                    job_snapshot.id,
                    job_snapshot.job_type,
                    exc,
                )
                decision = RecoveryDecision(
                    action="mark_failed",
                    error_message=(
                        f"{_INTERRUPTED_ERROR_MESSAGES[job_snapshot.job_type]} "
                        f"(Ошибка сверки: {type(exc).__name__}: {exc})"
                    ),
                )
        else:
            default_msg = _INTERRUPTED_ERROR_MESSAGES.get(
                job_snapshot.job_type,
                "Задача прервана перезапуском сервера и переведена в ошибку для ручной проверки.",
            )
            decision = RecoveryDecision(action="mark_failed", error_message=default_msg)

        # Apply recovery decision in a short locked transaction
        async with session_factory() as session:
            locked = await lock_for_write(
                session,
                select(BackgroundJob).where(BackgroundJob.id == job_snapshot.id),
            )
            job = locked.scalar_one_or_none()
            if job is None or job.status != "running":
                continue

            if decision.action == "requeue":
                job.status = "queued"
                job.started_at = None
                job.finished_at = None
                job.error_message = None
                requeued_ids.append(job.id)
            elif decision.action == "mark_done":
                job.status = "done"
                job.finished_at = utcnow()
                job.error_message = None
                reconciled_done_ids.append(job.id)
            else:
                job.status = "failed"
                job.finished_at = utcnow()
                job.error_message = decision.error_message
                failed_ids.append(job.id)

            await session.commit()

    logger.info(
        "Startup job recovery finished: requeued=%s, failed=%s, reconciled_done=%s",
        requeued_ids,
        failed_ids,
        reconciled_done_ids,
    )
    return RecoveryReport(
        requeued_ids=tuple(requeued_ids),
        failed_ids=tuple(failed_ids),
        reconciled_done_ids=tuple(reconciled_done_ids),
    )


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
        for job_type in self._handlers:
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
            locked = await lock_for_write(
                session,
                select(BackgroundJob).where(BackgroundJob.id == job_id),
            )
            job = locked.scalar_one_or_none()
            if job is None:
                return
            # Preserve an external cancellation that arrived while the handler was running
            if job.status == "cancelled":
                return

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

