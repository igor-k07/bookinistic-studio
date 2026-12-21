"""Shared declarative Base, naming convention, UTC datetime type, and domain constants."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime, MetaData
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# Allowed domain values enforced by portable SQL CHECK constraints
USER_ROLES: tuple[str, ...] = ("manager", "owner", "admin")
WORKFLOW_STATUSES: tuple[str, ...] = (
    "draft",
    "recognizing",
    "review",
    "error",
    "ozon_processing",
    "ozon_needs_photos",
    "ready",
    "archived",
)
STOCK_STATUSES: tuple[str, ...] = ("in_stock", "sold", "written_off")
STORAGE_LOCATIONS: tuple[str, ...] = ("ozon_warehouse", "offline_hall", "shared")
ISBN_SOURCES: tuple[str, ...] = ("barcode", "ocr", "manual")
PHOTO_ROLES: tuple[str, ...] = ("raw_source", "ozon_ready", "ozon_remote")
OZON_STATUSES: tuple[str, ...] = ("draft", "active", "archived", "processing", "error")
RESTORE_STAGES: tuple[str, ...] = (
    "none",
    "unarchived",
    "attributes_submitted",
    "offer_id_updated",
)
# Seller identifiers and the portable signed INTEGER used by SKU counters.
MAX_OFFER_ID_LENGTH = 50
MAX_SKU_NUMBER = 2_147_483_647
MIN_SKU_COUNTER_DIGITS = 1
DEFAULT_SKU_COUNTER_DIGITS = 5
MAX_SKU_COUNTER_DIGITS = len(str(MAX_SKU_NUMBER))
MAX_SKU_PREFIX_LENGTH = MAX_OFFER_ID_LENGTH - MAX_SKU_COUNTER_DIGITS
MAX_SKU_CODE_LENGTH = MAX_SKU_PREFIX_LENGTH - 1

ALLOCATION_REASONS: tuple[str, ...] = ("new", "restore_rename")
JOB_TYPES: tuple[str, ...] = (
    "recognize_item",
    "ozon_upload",
    "ozon_restore",
    "ozon_poll_task",
    "ozon_catalog_sync",
)
JOB_STATUSES: tuple[str, ...] = ("queued", "running", "done", "failed", "cancelled")
WORK_LOG_OPERATIONS: tuple[str, ...] = (
    "create",
    "update",
    "restore_renamed",
    "restore_kept_sku",
)


def utcnow() -> datetime:
    """Return current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def generate_uuid_str() -> str:
    """Return a canonical 36-character UUID4 string."""
    return str(uuid.uuid4())


def _sql_in_list(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{val}'" for val in values)
    return f"{column} IN ({quoted})"


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC datetime portable across SQLite and PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def process_result_value(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    """Declarative base with deterministic constraint naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
