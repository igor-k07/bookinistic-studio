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

from backend.services.worker.errors import (
    DuplicateActiveJobError,
    InvalidJobTypeError,
    JobCancelledError,
    JobNotCancellableError,
    JobNotFoundError,
    WorkerError,
)
from backend.services.worker.queue import (
    cancel_active_item_jobs,
    cancel_job,
    enqueue_job,
)
from backend.services.worker.recovery import recover_interrupted_jobs
from backend.services.worker.runner import BackgroundWorker
from backend.services.worker.types import (
    NON_IDEMPOTENT_OZON_JOB_TYPES,
    SAFE_REQUEUE_JOB_TYPES,
    JobExecutionContext,
    JobHandler,
    OzonRecoveryReconciler,
    RecoveryDecision,
    RecoveryReport,
)

__all__ = [
    "NON_IDEMPOTENT_OZON_JOB_TYPES",
    "SAFE_REQUEUE_JOB_TYPES",
    "BackgroundWorker",
    "DuplicateActiveJobError",
    "InvalidJobTypeError",
    "JobCancelledError",
    "JobExecutionContext",
    "JobHandler",
    "JobNotCancellableError",
    "JobNotFoundError",
    "OzonRecoveryReconciler",
    "RecoveryDecision",
    "RecoveryReport",
    "WorkerError",
    "cancel_active_item_jobs",
    "cancel_job",
    "enqueue_job",
    "recover_interrupted_jobs",
]
