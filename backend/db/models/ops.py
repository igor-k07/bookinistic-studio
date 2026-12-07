"""Contour 4 ORM models: persistent background job queue, shift work log, and AI usage log."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.models.base import (
    JOB_STATUSES,
    JOB_TYPES,
    WORK_LOG_OPERATIONS,
    Base,
    UTCDateTime,
    _sql_in_list,
    utcnow,
)

ACTIVE_ITEM_JOB_WHERE_SQL = "item_id IS NOT NULL AND status IN ('queued', 'running')"
ACTIVE_ACCOUNT_JOB_WHERE_SQL = (
    "item_id IS NULL AND account_id IS NOT NULL AND status IN ('queued', 'running')"
)


# ============================================================================
# 11–12. Persistent Background Jobs Queue & Operational / AI Logs
# ============================================================================


class BackgroundJob(Base):
    """Persistent DB job queue protected by two partial unique indexes on active jobs."""

    __tablename__ = "background_jobs"
    __table_args__ = (
        CheckConstraint(_sql_in_list("job_type", JOB_TYPES), name="valid_job_type"),
        CheckConstraint(_sql_in_list("status", JOB_STATUSES), name="valid_status"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_background_jobs_queue", "status", "job_type", "created_at"),
        Index(
            "uq_background_jobs_active_item",
            "item_id",
            "job_type",
            unique=True,
            sqlite_where=sa.text(ACTIVE_ITEM_JOB_WHERE_SQL),
            postgresql_where=sa.text(ACTIVE_ITEM_JOB_WHERE_SQL),
        ),
        Index(
            "uq_background_jobs_active_account",
            "account_id",
            "job_type",
            unique=True,
            sqlite_where=sa.text(ACTIVE_ACCOUNT_JOB_WHERE_SQL),
            postgresql_where=sa.text(ACTIVE_ACCOUNT_JOB_WHERE_SQL),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=True,
    )
    account_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="CASCADE"),
        nullable=True,
    )
    triggered_by_user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="queued",
        server_default="queued",
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class WorkLog(Base):
    """Completed upload/restore operations log for shift summaries and v3 payroll."""

    __tablename__ = "work_log"
    __table_args__ = (
        CheckConstraint(
            _sql_in_list("operation_type", WORK_LOG_OPERATIONS),
            name="valid_operation_type",
        ),
        CheckConstraint("length(offer_id) > 0", name="offer_id_not_empty"),
        Index("ix_work_log_account_created", "account_id", "created_at"),
        Index("ix_work_log_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    operation_type: Mapped[str] = mapped_column(String(32), nullable=False)
    offer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )


class AiUsageLog(Base):
    """Token and estimated USD cost log for AI daily budget enforcement."""

    __tablename__ = "ai_usage_log"
    __table_args__ = (
        CheckConstraint("prompt_tokens >= 0", name="prompt_tokens_non_negative"),
        CheckConstraint(
            "completion_tokens >= 0",
            name="completion_tokens_non_negative",
        ),
        CheckConstraint("estimated_cost_usd >= 0", name="cost_non_negative"),
        CheckConstraint("length(trim(status)) > 0", name="status_not_empty"),
        Index("ix_ai_usage_log_created_status", "created_at", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    completion_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    estimated_cost_usd: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        server_default=sa.text("0.0"),
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )
