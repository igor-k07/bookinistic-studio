"""Safe startup recovery for `background_jobs` interrupted in `running` state."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.db.models import BackgroundJob, utcnow
from backend.db.session import lock_for_write
from backend.services.worker.types import (
    NON_IDEMPOTENT_OZON_JOB_TYPES,
    SAFE_REQUEUE_JOB_TYPES,
    OzonRecoveryReconciler,
    RecoveryDecision,
    RecoveryReport,
    _is_missing_table_error,
)

logger = logging.getLogger(__name__)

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
