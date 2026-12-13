"""DTOs, literal types, and field-set constants for field-level `PATCH` and worker merge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from backend.db.models import Item

ConflictReason = Literal["field_conflict", "ozon_in_flight", "invalid_base_version", "account_changed"]
WorkerDiscardReason = Literal["item_deleted_or_missing", "stale_photos_hash", "recognition_job_inactive"]

ITEM_EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "category_code",
        "title",
        "base_title",
        "price",
        "old_price",
        "length_mm",
        "width_mm",
        "height_mm",
        "weight_g",
        "dimensions_include_packaging",
        "is_bundle",
        "bundle_count",
        "defect_chips_json",
        "defect_notes",
        "has_defect",
        "annotation_plot",
        "annotation_final",
        "extra_attributes_json",
        "review_confirmed",
        "stock_status",
        "storage_location",
        "hall_external_id",
    }
)

BOOK_DETAILS_EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "authors_json",
        "publisher",
        "year",
        "isbn_clean",
        "isbn_formatted",
        "pages",
        "pages_breakdown_json",
        "print_run",
        "binding",
        "series",
        "translators_json",
        "illustrators_json",
        "language",
        "genre",
        "age_restriction",
    }
)

ALL_DIRECT_EDITABLE_FIELDS: frozenset[str] = (
    ITEM_EDITABLE_FIELDS | BOOK_DETAILS_EDITABLE_FIELDS
)

NON_LOCKABLE_CONTROL_FIELDS: frozenset[str] = frozenset(
    {
        "review_confirmed",
        "stock_status",
        "storage_location",
    }
)

# Fields that AI / recognition workers are NEVER allowed to touch even in full-reset mode
# (AGENTS.md invariant #4 + ARCHITECTURE.md §5.4)
AI_PHYSICAL_PROTECTED_FIELDS: frozenset[str] = frozenset(
    {
        "price",
        "old_price",
        "length_mm",
        "width_mm",
        "height_mm",
        "weight_g",
        "dimensions_include_packaging",
    }
)

NULLABLE_STRING_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "base_title",
        "defect_notes",
        "annotation_plot",
        "annotation_final",
        "hall_external_id",
        "publisher",
        "isbn_clean",
        "isbn_formatted",
        "binding",
        "series",
        "language",
        "genre",
        "age_restriction",
    }
)

OZON_BLOCKING_JOB_TYPES: tuple[str, ...] = ("ozon_upload", "ozon_restore", "ozon_poll_task")
ACTIVE_JOB_STATUSES: tuple[str, ...] = ("queued", "running")


@dataclass(slots=True, frozen=True)
class PatchResult:
    """Structured outcome of `patch_item`."""

    item: Item
    version: int
    merged_over_newer_version: bool
    applied_fields: list[str]
    manual_locks: list[str]
    review_confirmed: bool


@dataclass(slots=True, frozen=True)
class WorkerMergeResult:
    """Structured outcome of `apply_worker_fields`."""

    applied: bool
    item: Item | None
    version: int | None
    written_fields: list[str]
    skipped_locked_fields: list[str]
    discard_reason: WorkerDiscardReason | None = None
