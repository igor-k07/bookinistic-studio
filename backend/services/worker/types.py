"""Shared constants, DTOs, type aliases, and small helpers for the background worker."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings
from backend.db.models import JOB_TYPES, BackgroundJob
from backend.services.worker.errors import InvalidJobTypeError

SAFE_REQUEUE_JOB_TYPES: frozenset[str] = frozenset(
    {"recognize_item", "ozon_poll_task"},
)
NON_IDEMPOTENT_OZON_JOB_TYPES: frozenset[str] = frozenset(
    {"ozon_upload", "ozon_restore"},
)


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
