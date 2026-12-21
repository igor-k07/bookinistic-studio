"""Data structures, constants, type aliases, and protocols for the SKU service."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from backend.db.models.base import (
    DEFAULT_SKU_COUNTER_DIGITS as DEFAULT_SKU_COUNTER_DIGITS,
    MAX_SKU_COUNTER_DIGITS as MAX_SKU_COUNTER_DIGITS,
    MAX_SKU_NUMBER as MAX_SKU_NUMBER,
    MIN_SKU_COUNTER_DIGITS as MIN_SKU_COUNTER_DIGITS,
)

if TYPE_CHECKING:
    from backend.db.models import OzonAccount

SKU_COUNTER_DIGITS = DEFAULT_SKU_COUNTER_DIGITS  # Default minimum width, including leading zeroes.
MIN_SKU_NUMBER = 1
MAX_SKU_POOL_SIZE = 99_999  # Bound the number of offers checked in a single reservation.
OZON_INFO_LIST_BATCH_LIMIT = 1000
LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE = 500

AllocationReason = Literal["new", "restore_rename"]
CollisionSource = Literal[
    "ozon_listings.offer_id",
    "ozon_listings.pending_offer_id",
    "sku_allocations",
    "sku_history.old_offer_id",
    "sku_history.new_offer_id",
    "work_log",
    "ozon_remote",
]
BurnedSkuReason = Literal[
    "transferred_out",
    "trashed_draft",
    "aborted_or_unassigned",
]


@dataclass(slots=True, frozen=True)
class RemoteSkuMatch:
    """Occupied `offer_id` record discovered on Ozon via `/v3/product/info/list`."""

    offer_id: str
    ozon_product_id: int | None = None
    is_archived: bool = False
    is_autoarchived: bool = False
    name: str | None = None


@runtime_checkable
class RemoteSkuChecker(Protocol):
    """Adapter protocol for batch checking `offer_id` occupancy in Ozon (including archive).

    Connected to `OzonClient` (`POST /v3/product/info/list` without `result` wrapper,
    up to 1000 `offer_id`s per call) in Step 5.1. Always invoked strictly outside DB
    transactions (AGENTS.md invariant #10).
    """

    async def find_existing_offer_ids(
        self,
        *,
        account: OzonAccount,
        offer_ids: Sequence[str],
    ) -> Sequence[RemoteSkuMatch | str] | set[str]:
        """Return occupied `offer_id`s (as `RemoteSkuMatch` objects or plain strings)."""
        ...


@dataclass(slots=True, frozen=True)
class SkuOccupancyConflict:
    """Detailed collision entry across the 4 local tables or remote Ozon API."""

    offer_id: str
    source: CollisionSource
    number: int | None = None
    ozon_product_id: int | None = None
    is_archived: bool = False
    details: str | None = None


@dataclass(slots=True, frozen=True)
class SkuAvailabilityReport:
    """Batch occupancy check outcome across local DB (4 tables) and Ozon."""

    checked_count: int
    is_free: bool
    conflicts: list[SkuOccupancyConflict]


@dataclass(slots=True, frozen=True)
class SkuPoolState:
    """Snapshot of `(account_id, category_code)` counter and Excel pool state."""

    account_id: int
    account_code: str
    category_code: str
    category_sku_code: str
    prefix: str
    last_number: int
    pool_mode_enabled: bool
    pool_start: int | None
    pool_end: int | None
    next_number: int | None
    remaining_count: int | None
    remainder_start: int | None
    remainder_end: int | None
    remainder_start_offer_id: str | None
    remainder_end_offer_id: str | None
    carried_over_count: int = 0
    newly_added_count: int = 0
    min_digits: int = SKU_COUNTER_DIGITS


@dataclass(slots=True, frozen=True)
class AllocatedSkuResult:
    """Outcome of issuing or idempotently reading a SKU."""

    account_id: int
    category_code: str
    offer_id: str
    number: int
    allocation_reason: AllocationReason
    already_assigned: bool
    pool_remaining: int | None


@dataclass(slots=True, frozen=True)
class DraftTransferResult:
    """Outcome of transferring a pre-upload draft to another Ozon cabinet."""

    item_id: str
    from_account_id: int
    from_account_code: str
    to_account_id: int
    to_account_code: str
    burned_offer_id: str | None
    new_offer_id: str | None
    old_price: int | None


@dataclass(slots=True, frozen=True)
class PendingRenamePreparation:
    """Phase 1 outcome of two-phase archive SKU rename (`pending_offer_id`)."""

    item_id: str
    account_id: int
    current_offer_id: str
    pending_offer_id: str | None
    needs_rename: bool
    already_staged: bool
    allocated_number: int | None


@dataclass(slots=True, frozen=True)
class SkuRenameCommitResult:
    """Phase 2 outcome of two-phase archive SKU rename (`pending_offer_id -> sku_history`)."""

    item_id: str
    account_id: int
    old_offer_id: str
    new_offer_id: str
    history_id: int | None
    already_committed: bool


@dataclass(slots=True, frozen=True)
class BurnedSkuNotice:
    """Notice for an allocated SKU that was not uploaded (e.g. draft transferred to another shop)."""

    offer_id: str
    number: int
    item_id: str | None
    reason: BurnedSkuReason
    target_account_code: str | None = None
    target_account_name: str | None = None


@dataclass(slots=True, frozen=True)
class RenamedArchiveEntry:
    """Old -> New `offer_id` pair for archive restorations that consumed a new SKU."""

    old_offer_id: str
    new_offer_id: str
    is_pending: bool = False


@dataclass(slots=True, frozen=True)
class CategoryShiftSummary:
    """Per-category SKU consumption, burned/transferred notices, and Excel pool remainder."""

    category_code: str
    category_display_name: str
    prefix: str
    allocated_count: int
    allocated_ranges: list[tuple[str, str, int]]
    new_items_count: int
    restore_renamed_count: int
    burned_notices: list[BurnedSkuNotice]
    renamed_entries: list[RenamedArchiveEntry]
    pool_mode_enabled: bool
    pool_start: int | None
    pool_end: int | None
    pool_remaining_count: int | None
    pool_remainder_start_offer_id: str | None
    pool_remainder_end_offer_id: str | None
    last_number: int


@dataclass(slots=True, frozen=True)
class ShiftSkuSummary:
    """Structured + plain-text copyable Shift Summary («Сводка смены») for colleagues in Excel."""

    account_id: int
    account_code: str
    account_name: str
    shift_date: date
    timezone_name: str
    shift_start_utc: datetime
    shift_end_utc: datetime
    categories: list[CategoryShiftSummary]
    restored_kept_sku_offer_ids: list[str]
    total_allocated: int
    total_burned: int
    total_restored_kept_sku: int
    text: str

