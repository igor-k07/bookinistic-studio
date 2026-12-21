"""Transactional SKU numbering, Excel pool reservations, two-phase renames, and shift summaries.

Implements ARCHITECTURE.md §3.1, §3.2 #6–#9 & #12, §6.3, §6.5, ADR-012/013/015/017/018,
SPEC.md §4.1 & §6, and AGENTS.md invariants #1, #3, #7, #8, #10, #11, #12, #13:
- Format: shop code, optional separator, category prefix, optional separator and a
  number padded to at least five digits (e.g. `TSBK00001` or `TS-MC_00125`).
- Category prefix resolution: `ozon_accounts.profile_overrides_json[category_code]["sku_code"]`
  with fallback to `category_profiles.sku_code` (zero hardcoded business constants).
- Independent monotonic counter per `(account_id, category_code)` serialized via
  `BEGIN IMMEDIATE` on SQLite / `SELECT ... FOR UPDATE` on PostgreSQL (`lock_for_write`).
  An issued number is NEVER returned to the counter.
- Excel transition pool (`pool_start..pool_end`) with seamless remainder carry-over,
  hard boundary stop (`SkuPoolExhaustedError`), batch pre-check across 4 local tables
  (`ozon_listings`, `sku_allocations`, `sku_history`, `work_log`) + `RemoteSkuChecker`
  (`/v3/product/info/list` in batches of up to 1000 items), strictly outside any open DB
  transaction (Invariant #10).
- Pre-upload draft transfer across cabinets (`transfer_draft_to_account`): clears the draft's
  `offer_id` in the target cabinet without returning the old number to the source counter,
  explicitly flagging the burned SKU in the source cabinet's Shift Summary.
- Crash-safe, idempotent two-phase archive SKU rename (`pending_offer_id -> sku_history`).
- Ready-to-copy plain-text Shift Summary («Сводка смены») for colleagues working in Excel.
"""

from backend.services.sku.allocation import (
    allocate_next_sku,
    assign_sku_to_listing,
    transfer_draft_to_account,
)
from backend.services.sku.errors import (
    InvalidSkuPrefixError,
    SkuAccountNotFoundError,
    SkuCategoryNotFoundError,
    SkuConflictError,
    SkuInvalidStateError,
    SkuNumberOutOfBoundsError,
    SkuPoolExhaustedError,
    SkuPoolInvalidBoundsError,
    SkuPoolNotConfiguredError,
    SkuPoolRemainderExistsError,
    SkuServiceError,
)
from backend.services.sku.formatting import (
    expand_equivalent_offer_ids,
    format_offer_id,
    is_standard_offer_id,
    known_sku_min_digits,
    parse_ozon_info_list_matches,
    parse_standard_offer_id,
    resolve_category_sku_code,
    resolve_sku_min_digits,
    resolve_sku_prefix,
)
from backend.services.sku.occupancy import check_sku_availability
from backend.services.sku.pool import (
    get_sku_pool_state,
    reserve_sku_pool,
    set_pool_mode,
)
from backend.services.sku.rename import (
    abort_pending_sku_rename,
    commit_pending_sku_rename,
    prepare_pending_sku_rename,
)
from backend.services.sku.summary import build_shift_sku_summary
from backend.services.sku.types import (
    DEFAULT_SKU_COUNTER_DIGITS,
    LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE,
    MAX_SKU_COUNTER_DIGITS,
    MAX_SKU_NUMBER,
    MIN_SKU_COUNTER_DIGITS,
    MIN_SKU_NUMBER,
    OZON_INFO_LIST_BATCH_LIMIT,
    SKU_COUNTER_DIGITS,
    AllocatedSkuResult,
    AllocationReason,
    BurnedSkuNotice,
    BurnedSkuReason,
    CategoryShiftSummary,
    CollisionSource,
    DraftTransferResult,
    PendingRenamePreparation,
    RemoteSkuChecker,
    RemoteSkuMatch,
    RenamedArchiveEntry,
    ShiftSkuSummary,
    SkuAvailabilityReport,
    SkuOccupancyConflict,
    SkuPoolState,
    SkuRenameCommitResult,
)

__all__ = [
    "DEFAULT_SKU_COUNTER_DIGITS",
    "LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE",
    "MAX_SKU_COUNTER_DIGITS",
    "MAX_SKU_NUMBER",
    "MIN_SKU_COUNTER_DIGITS",
    "MIN_SKU_NUMBER",
    "OZON_INFO_LIST_BATCH_LIMIT",
    "SKU_COUNTER_DIGITS",
    "AllocatedSkuResult",
    "AllocationReason",
    "BurnedSkuNotice",
    "BurnedSkuReason",
    "CategoryShiftSummary",
    "CollisionSource",
    "DraftTransferResult",
    "InvalidSkuPrefixError",
    "PendingRenamePreparation",
    "RemoteSkuChecker",
    "RemoteSkuMatch",
    "RenamedArchiveEntry",
    "ShiftSkuSummary",
    "SkuAccountNotFoundError",
    "SkuAvailabilityReport",
    "SkuCategoryNotFoundError",
    "SkuConflictError",
    "SkuInvalidStateError",
    "SkuNumberOutOfBoundsError",
    "SkuOccupancyConflict",
    "SkuPoolExhaustedError",
    "SkuPoolInvalidBoundsError",
    "SkuPoolNotConfiguredError",
    "SkuPoolRemainderExistsError",
    "SkuPoolState",
    "SkuRenameCommitResult",
    "SkuServiceError",
    "abort_pending_sku_rename",
    "allocate_next_sku",
    "assign_sku_to_listing",
    "build_shift_sku_summary",
    "check_sku_availability",
    "commit_pending_sku_rename",
    "expand_equivalent_offer_ids",
    "format_offer_id",
    "get_sku_pool_state",
    "is_standard_offer_id",
    "known_sku_min_digits",
    "parse_ozon_info_list_matches",
    "parse_standard_offer_id",
    "prepare_pending_sku_rename",
    "reserve_sku_pool",
    "resolve_category_sku_code",
    "resolve_sku_min_digits",
    "resolve_sku_prefix",
    "set_pool_mode",
    "transfer_draft_to_account",
]

