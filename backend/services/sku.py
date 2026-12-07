"""Transactional SKU numbering, Excel pool reservations, two-phase renames, and shift summaries.

Implements ARCHITECTURE.md §3.1, §3.2 #6–#9 & #12, §6.3, §6.5, ADR-012/013/015/017,
SPEC.md §4.1 & §6, and AGENTS.md invariants #1, #3, #7, #8, #10, #11, #12, #13:
- Format: `[shop_code: 2 letters][category_sku_code: 1–2 letters][counter: 5 digits]`
  (e.g. `TSBK00001`, `MNMC00125`), supporting Latin and Cyrillic letters.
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

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, Protocol, runtime_checkable
import unicodedata
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.config import get_settings
from backend.db.models import (
    ALLOCATION_REASONS,
    BackgroundJob,
    CategoryProfile,
    Item,
    OzonAccount,
    OzonListing,
    SkuAllocation,
    SkuCounter,
    SkuHistory,
    WorkLog,
    utcnow,
)
from backend.db.search import compose_item_search_text
from backend.db.session import (
    begin_immediate_if_sqlite,
    has_uncommitted_writes,
    lock_for_write,
)
from backend.services.item_patch import (
    ACTIVE_JOB_STATUSES,
    OZON_BLOCKING_JOB_TYPES,
    ItemDeletedError,
    ItemNotFoundError,
    calculate_old_price,
    reevaluate_item_soft_validations,
)

SKU_COUNTER_DIGITS = 5
MIN_SKU_NUMBER = 1
MAX_SKU_NUMBER = (10**SKU_COUNTER_DIGITS) - 1  # 99_999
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


# ============================================================================
# Domain Exceptions
# ============================================================================


class SkuServiceError(Exception):
    """Base domain error for SKU numbering, Excel pools, and two-phase renames."""


class SkuAccountNotFoundError(SkuServiceError):
    """Raised when `account_id` does not exist in `ozon_accounts`."""

    def __init__(self, account_id: int) -> None:
        super().__init__(f"OzonAccount id={account_id} not found")
        self.account_id = account_id


class SkuCategoryNotFoundError(SkuServiceError):
    """Raised when `category_code` does not exist in `category_profiles`."""

    def __init__(self, category_code: str) -> None:
        super().__init__(f"CategoryProfile '{category_code}' not found")
        self.category_code = category_code


class InvalidSkuPrefixError(SkuServiceError):
    """Raised when shop code (2 letters) or category `sku_code` (1–2 letters) is invalid or collides."""


class SkuNumberOutOfBoundsError(SkuServiceError):
    """Raised when a counter number falls outside the 5-digit range `1..99999`."""

    def __init__(self, number: int) -> None:
        super().__init__(
            f"SKU number {number} is out of valid {SKU_COUNTER_DIGITS}-digit bounds "
            f"({MIN_SKU_NUMBER}..{MAX_SKU_NUMBER})"
        )
        self.number = number


class SkuPoolNotConfiguredError(SkuServiceError):
    """Raised when `pool_mode_enabled=True` but no Excel pool has been reserved yet."""

    def __init__(self, *, account_id: int, category_code: str) -> None:
        super().__init__(
            f"SKU pool is not configured for account_id={account_id}, "
            f"category_code='{category_code}' (reserve a pool before issuing SKUs)"
        )
        self.account_id = account_id
        self.category_code = category_code


class SkuPoolExhaustedError(SkuServiceError):
    """Raised on hard stop at the upper bound (`pool_end`) of an Excel SKU pool."""

    def __init__(
        self,
        *,
        account_id: int,
        category_code: str,
        pool_start: int,
        pool_end: int,
        last_number: int,
    ) -> None:
        super().__init__(
            f"SKU pool {pool_start}..{pool_end} exhausted for account_id={account_id}, "
            f"category_code='{category_code}' (last_number={last_number}); "
            "reserve a new pool to continue"
        )
        self.account_id = account_id
        self.category_code = category_code
        self.pool_start = pool_start
        self.pool_end = pool_end
        self.last_number = last_number


class SkuPoolInvalidBoundsError(SkuServiceError):
    """Raised when requested pool start/count parameters violate monotonic counter rules."""


class SkuPoolRemainderExistsError(SkuServiceError):
    """Raised when jumping over an unspent Excel pool remainder without explicit confirmation."""

    def __init__(
        self,
        *,
        account_id: int,
        category_code: str,
        remainder_start: int,
        remainder_end: int,
        remainder_start_offer_id: str,
        remainder_end_offer_id: str,
        requested_start: int,
    ) -> None:
        remainder_count = remainder_end - remainder_start + 1
        super().__init__(
            f"Unspent pool remainder {remainder_start_offer_id}–{remainder_end_offer_id} "
            f"({remainder_count} шт.) exists for account_id={account_id}, "
            f"category_code='{category_code}'; cannot jump to {requested_start} "
            "without allow_discard_remainder=True"
        )
        self.account_id = account_id
        self.category_code = category_code
        self.remainder_start = remainder_start
        self.remainder_end = remainder_end
        self.remainder_count = remainder_count
        self.remainder_start_offer_id = remainder_start_offer_id
        self.remainder_end_offer_id = remainder_end_offer_id
        self.requested_start = requested_start


class SkuConflictError(SkuServiceError):
    """Raised when one or more candidate SKUs are already occupied locally or on Ozon."""

    def __init__(self, conflicts: Sequence[SkuOccupancyConflict]) -> None:
        conflict_list = list(conflicts)
        preview = ", ".join(
            f"{c.offer_id} ({c.source})" for c in conflict_list[:5]
        )
        more = (
            f" and {len(conflict_list) - 5} more"
            if len(conflict_list) > 5
            else ""
        )
        super().__init__(f"SKU occupancy conflict detected: {preview}{more}")
        self.conflicts = conflict_list


class SkuInvalidStateError(SkuServiceError):
    """Raised on invalid listing/item state for SKU assignment, transfer, or rename."""


# ============================================================================
# Protocols & Data Structures
# ============================================================================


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


# ============================================================================
# Prefix Resolution, Standard Format Validation & Ozon Payload Parsing
# ============================================================================


def _chunked(values: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for idx in range(0, len(values), size):
        yield values[idx : idx + size]


def _chunked_ints(values: Sequence[int], size: int) -> Iterable[Sequence[int]]:
    for idx in range(0, len(values), size):
        yield values[idx : idx + size]


def _norm_nfc_strip(raw: str | None) -> str:
    if not raw:
        return ""
    return unicodedata.normalize("NFC", raw).strip()


def _norm_offer_upper(raw: str | None) -> str:
    return _norm_nfc_strip(raw).upper()


def _validate_shop_code(raw_code: Any) -> str:
    if not isinstance(raw_code, str):
        raise InvalidSkuPrefixError(
            f"Shop code must consist of exactly 2 letters, got {raw_code!r}"
        )
    code = _norm_offer_upper(raw_code)
    if len(code) != 2 or not code.isalpha():
        raise InvalidSkuPrefixError(
            f"Shop code must consist of exactly 2 letters, got {raw_code!r}"
        )
    return code


def _validate_category_sku_code(raw_sku_code: Any, *, category_code: str) -> str:
    if not isinstance(raw_sku_code, str):
        raise InvalidSkuPrefixError(
            f"Category SKU code for '{category_code}' must consist of 1–2 letters, "
            f"got {raw_sku_code!r}"
        )
    code = _norm_offer_upper(raw_sku_code)
    if not (1 <= len(code) <= 2) or not code.isalpha():
        raise InvalidSkuPrefixError(
            f"Category SKU code for '{category_code}' must consist of 1–2 letters, "
            f"got {raw_sku_code!r}"
        )
    return code


def resolve_category_sku_code(
    account: OzonAccount,
    profile: CategoryProfile,
) -> str:
    """Resolve 1–2 letter category SKU prefix from `ozon_accounts.profile_overrides_json` -> `category_profiles.sku_code`."""
    override_code: Any = None
    has_explicit_override = False
    overrides = account.profile_overrides_json
    if isinstance(overrides, Mapping):
        if profile.category_code in overrides:
            cat_block = overrides.get(profile.category_code)
            if isinstance(cat_block, Mapping):
                if "sku_code" in cat_block and cat_block["sku_code"] is not None:
                    override_code = cat_block["sku_code"]
                    has_explicit_override = True
            elif cat_block is not None:
                override_code = cat_block
                has_explicit_override = True

        if not has_explicit_override:
            sku_codes_map = overrides.get("sku_codes")
            if (
                isinstance(sku_codes_map, Mapping)
                and profile.category_code in sku_codes_map
                and sku_codes_map[profile.category_code] is not None
            ):
                override_code = sku_codes_map[profile.category_code]
                has_explicit_override = True

    chosen = override_code if has_explicit_override else profile.sku_code
    return _validate_category_sku_code(chosen, category_code=profile.category_code)


def resolve_sku_prefix(
    account: OzonAccount,
    profile: CategoryProfile,
) -> tuple[str, str, str]:
    """Return `(shop_code, category_sku_code, full_prefix)` validated against SKU format rules."""
    shop_code = _validate_shop_code(account.code)
    cat_sku_code = resolve_category_sku_code(account, profile)
    return shop_code, cat_sku_code, f"{shop_code}{cat_sku_code}"


def format_offer_id(
    shop_code: str,
    category_sku_code: str,
    number: int,
) -> str:
    """Format canonical `[2-letter shop][1–2 letter category][5-digit number]` SKU."""
    clean_shop = _validate_shop_code(shop_code)
    clean_cat = _validate_category_sku_code(
        category_sku_code,
        category_code=category_sku_code,
    )
    if isinstance(number, bool) or not isinstance(number, int):
        raise SkuNumberOutOfBoundsError(-1)
    if number < MIN_SKU_NUMBER or number > MAX_SKU_NUMBER:
        raise SkuNumberOutOfBoundsError(number)
    return f"{clean_shop}{clean_cat}{number:0{SKU_COUNTER_DIGITS}d}"


def parse_standard_offer_id(
    offer_id: str | None,
    account: OzonAccount,
    profile: CategoryProfile,
) -> int | None:
    """Return integer counter `1..99999` if `offer_id` strictly conforms to `(account, profile)` standard, else None."""
    if not offer_id:
        return None
    candidate = _norm_nfc_strip(offer_id)
    _, _, prefix = resolve_sku_prefix(account, profile)
    if len(candidate) != len(prefix) + SKU_COUNTER_DIGITS:
        return None
    if not candidate.startswith(prefix):
        return None
    digits = candidate[len(prefix) :]
    if not (digits.isascii() and digits.isdigit()):
        return None
    number = int(digits)
    if number < MIN_SKU_NUMBER or number > MAX_SKU_NUMBER:
        return None
    return number


def is_standard_offer_id(
    offer_id: str | None,
    account: OzonAccount,
    profile: CategoryProfile,
) -> bool:
    """Return True if `offer_id` already conforms to the current shop+category SKU format."""
    return parse_standard_offer_id(offer_id, account, profile) is not None


def parse_ozon_info_list_matches(
    payload: Mapping[str, Any],
) -> list[RemoteSkuMatch]:
    """Parse `/v3/product/info/list` JSON response into `RemoteSkuMatch` entries.

    Handles both unwrapped `{"items": [...]}` (actual `/v3/product/info/list` contract
    verified on the 4th test cabinet) and defensive `{"result": {"items": [...]}}`.
    """
    raw_items = payload.get("items")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        result_block = payload.get("result")
        if isinstance(result_block, Mapping):
            raw_items = result_block.get("items")

    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return []

    matches: list[RemoteSkuMatch] = []
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        raw_offer = entry.get("offer_id")
        if not isinstance(raw_offer, str) or not raw_offer.strip():
            continue
        raw_id = entry.get("id")
        if raw_id is None:
            raw_id = entry.get("product_id")
        product_id = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
        is_archived = bool(entry.get("is_archived") or entry.get("archived"))
        is_autoarchived = bool(entry.get("is_autoarchived"))
        raw_name = entry.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        matches.append(
            RemoteSkuMatch(
                offer_id=raw_offer.strip(),
                ozon_product_id=product_id,
                is_archived=is_archived,
                is_autoarchived=is_autoarchived,
                name=name,
            )
        )
    return matches


# ============================================================================
# Internal DB Helpers & Prefix Uniqueness Validation
# ============================================================================


async def _get_account_and_profile(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str,
    populate_existing: bool = False,
) -> tuple[OzonAccount, CategoryProfile]:
    account = await session.get(
        OzonAccount,
        account_id,
        populate_existing=populate_existing,
    )
    if account is None:
        raise SkuAccountNotFoundError(account_id)
    profile = await session.get(
        CategoryProfile,
        category_code,
        populate_existing=populate_existing,
    )
    if profile is None:
        raise SkuCategoryNotFoundError(category_code)
    return account, profile


async def _ensure_no_category_prefix_collision(
    session: AsyncSession,
    account: OzonAccount,
    target_profile: CategoryProfile,
    resolved_cat_sku_code: str,
    *,
    populate_existing: bool = False,
) -> None:
    """Ensure no other `CategoryProfile` resolves to the exact same `sku_code` in `account`."""
    stmt = select(CategoryProfile).where(
        CategoryProfile.category_code != target_profile.category_code
    )
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    other_profiles = (await session.scalars(stmt)).all()
    for other in other_profiles:
        other_code = resolve_category_sku_code(account, other)
        if other_code == resolved_cat_sku_code:
            raise InvalidSkuPrefixError(
                f"Duplicate category SKU prefix '{resolved_cat_sku_code}' in account "
                f"'{account.code}': categories '{target_profile.category_code}' and "
                f"'{other.category_code}' resolve to identical offer_id prefixes"
            )


def _compute_pool_state(
    *,
    account: OzonAccount,
    profile: CategoryProfile,
    last_number: int,
    pool_mode_enabled: bool,
    pool_start: int | None,
    pool_end: int | None,
    carried_over_count: int = 0,
    newly_added_count: int = 0,
) -> SkuPoolState:
    shop_code, cat_sku_code, prefix = resolve_sku_prefix(account, profile)

    if pool_mode_enabled:
        if pool_start is None or pool_end is None:
            return SkuPoolState(
                account_id=account.id,
                account_code=shop_code,
                category_code=profile.category_code,
                category_sku_code=cat_sku_code,
                prefix=prefix,
                last_number=last_number,
                pool_mode_enabled=True,
                pool_start=None,
                pool_end=None,
                next_number=None,
                remaining_count=0,
                remainder_start=None,
                remainder_end=None,
                remainder_start_offer_id=None,
                remainder_end_offer_id=None,
                carried_over_count=carried_over_count,
                newly_added_count=newly_added_count,
            )

        candidate_next = max(last_number + 1, pool_start)
        if candidate_next <= pool_end and candidate_next <= MAX_SKU_NUMBER:
            rem_start = candidate_next
            rem_end = pool_end
            rem_count = rem_end - rem_start + 1
            return SkuPoolState(
                account_id=account.id,
                account_code=shop_code,
                category_code=profile.category_code,
                category_sku_code=cat_sku_code,
                prefix=prefix,
                last_number=last_number,
                pool_mode_enabled=True,
                pool_start=pool_start,
                pool_end=pool_end,
                next_number=candidate_next,
                remaining_count=rem_count,
                remainder_start=rem_start,
                remainder_end=rem_end,
                remainder_start_offer_id=format_offer_id(shop_code, cat_sku_code, rem_start),
                remainder_end_offer_id=format_offer_id(shop_code, cat_sku_code, rem_end),
                carried_over_count=carried_over_count,
                newly_added_count=newly_added_count,
            )

        return SkuPoolState(
            account_id=account.id,
            account_code=shop_code,
            category_code=profile.category_code,
            category_sku_code=cat_sku_code,
            prefix=prefix,
            last_number=last_number,
            pool_mode_enabled=True,
            pool_start=pool_start,
            pool_end=pool_end,
            next_number=None,
            remaining_count=0,
            remainder_start=None,
            remainder_end=None,
            remainder_start_offer_id=None,
            remainder_end_offer_id=None,
            carried_over_count=carried_over_count,
            newly_added_count=newly_added_count,
        )

    # `pool_mode_enabled == False` (v3 unlimited counter mode)
    floor_next = max(last_number + 1, pool_start if pool_start is not None else 1)
    next_num = floor_next if floor_next <= MAX_SKU_NUMBER else None
    return SkuPoolState(
        account_id=account.id,
        account_code=shop_code,
        category_code=profile.category_code,
        category_sku_code=cat_sku_code,
        prefix=prefix,
        last_number=last_number,
        pool_mode_enabled=False,
        pool_start=pool_start,
        pool_end=pool_end,
        next_number=next_num,
        remaining_count=None,
        remainder_start=None,
        remainder_end=None,
        remainder_start_offer_id=None,
        remainder_end_offer_id=None,
        carried_over_count=carried_over_count,
        newly_added_count=newly_added_count,
    )


async def _lock_existing_counter(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str,
) -> SkuCounter | None:
    """Acquire write lock on `(account_id, category_code)` counter without inserting if absent.

    On SQLite: `lock_for_write` acquires `BEGIN IMMEDIATE` before `SELECT`.
    On PostgreSQL: if `SkuCounter` row does not exist yet, locks the parent `OzonAccount`
    row with `FOR UPDATE` and re-queries `SkuCounter` to serialize initial creation without
    dirtying `session` before validation passes.
    """
    stmt = select(SkuCounter).where(
        SkuCounter.account_id == account_id,
        SkuCounter.category_code == category_code,
    )
    counter = (await lock_for_write(session, stmt)).scalar_one_or_none()
    if counter is not None:
        return counter

    parent_acc_stmt = select(OzonAccount.id).where(OzonAccount.id == account_id)
    parent_id = (await lock_for_write(session, parent_acc_stmt)).scalar_one_or_none()
    if parent_id is None:
        raise SkuAccountNotFoundError(account_id)

    return (await lock_for_write(session, stmt)).scalar_one_or_none()


async def _abort_write_safely(session: AsyncSession, *, commit: bool) -> None:
    """Release open transaction on error; ALWAYS rolls back if any write or flush occurred."""
    if not commit or not session.in_transaction():
        return
    if not has_uncommitted_writes(session) and not session.sync_session.expire_on_commit:
        await session.commit()
    else:
        await session.rollback()


async def _refresh_item_search_text(
    session: AsyncSession,
    item: Item,
) -> None:
    """Recompute `item.search_text` (triggering `items_fts` update) with current listings & SKU history."""
    hist_rows = list(
        (
            await session.scalars(
                select(SkuHistory).where(SkuHistory.item_id == item.id)
            )
        ).all()
    )
    item.search_text = compose_item_search_text(
        item,
        book_details=item.book_details,
        isbns=item.isbns,
        listings=item.listings,
        sku_history_entries=hist_rows,
    )


# ============================================================================
# Occupancy Checking (4 Local Tables + RemoteSkuChecker)
# ============================================================================


async def _find_local_conflicts(
    session: AsyncSession,
    *,
    account_id: int,
    offer_ids: Sequence[str],
    category_code: str | None = None,
    number_by_upper_offer: Mapping[str, int] | None = None,
) -> list[SkuOccupancyConflict]:
    """Check candidate `offer_ids` (and counter numbers) across all 4 local SKU-bearing tables:
    1. `ozon_listings` (`offer_id` and `pending_offer_id`, including Trash items)
    2. `sku_allocations` (`offer_id` + `(account_id, category_code, number)`)
    3. `sku_history` (`old_offer_id` and `new_offer_id`)
    4. `work_log` (`offer_id`)
    """
    if not offer_ids:
        return []

    canonical_by_upper: dict[str, str] = {}
    ordered_uppers: list[str] = []
    for raw in offer_ids:
        clean = _norm_nfc_strip(raw)
        if not clean:
            continue
        up = clean.upper()
        if up not in canonical_by_upper:
            canonical_by_upper[up] = clean
            ordered_uppers.append(up)

    if not ordered_uppers:
        return []

    conflicts_by_key: dict[tuple[str, CollisionSource], SkuOccupancyConflict] = {}

    def _record(
        upper_offer: str,
        source: CollisionSource,
        *,
        number: int | None = None,
        ozon_product_id: int | None = None,
        is_archived: bool = False,
        details: str | None = None,
    ) -> None:
        canonical = canonical_by_upper.get(upper_offer, upper_offer)
        resolved_num = (
            number
            if number is not None
            else (number_by_upper_offer.get(upper_offer) if number_by_upper_offer else None)
        )
        key = (_norm_offer_upper(canonical), source)
        if key not in conflicts_by_key:
            conflicts_by_key[key] = SkuOccupancyConflict(
                offer_id=canonical,
                source=source,
                number=resolved_num,
                ozon_product_id=ozon_product_id,
                is_archived=is_archived,
                details=details,
            )

    for chunk in _chunked(ordered_uppers, LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE):
        # 1. `ozon_listings` (`offer_id` and `pending_offer_id`)
        listing_rows = (
            await session.execute(
                select(
                    OzonListing.offer_id,
                    OzonListing.pending_offer_id,
                    OzonListing.ozon_product_id,
                    OzonListing.ozon_status,
                ).where(
                    OzonListing.account_id == account_id,
                    or_(
                        func.upper(OzonListing.offer_id).in_(chunk),
                        func.upper(OzonListing.pending_offer_id).in_(chunk),
                    ),
                )
            )
        ).all()
        chunk_set = set(chunk)
        for off, pend, prod_id, oz_status in listing_rows:
            off_up = _norm_offer_upper(off)
            if off_up and off_up in chunk_set:
                _record(
                    off_up,
                    "ozon_listings.offer_id",
                    ozon_product_id=prod_id,
                    is_archived=(oz_status == "archived"),
                    details=f"ozon_status={oz_status}",
                )
            pend_up = _norm_offer_upper(pend)
            if pend_up and pend_up in chunk_set:
                _record(
                    pend_up,
                    "ozon_listings.pending_offer_id",
                    ozon_product_id=prod_id,
                    is_archived=(oz_status == "archived"),
                    details=f"pending rename (ozon_status={oz_status})",
                )

        # 2. `sku_allocations` (`offer_id`)
        alloc_rows = (
            await session.execute(
                select(
                    SkuAllocation.offer_id,
                    SkuAllocation.number,
                    SkuAllocation.allocation_reason,
                ).where(
                    SkuAllocation.account_id == account_id,
                    func.upper(SkuAllocation.offer_id).in_(chunk),
                )
            )
        ).all()
        for off, num, reason in alloc_rows:
            _record(
                _norm_offer_upper(off),
                "sku_allocations",
                number=num,
                details=f"allocation_reason={reason}",
            )

        # 3. `sku_history` (`old_offer_id` and `new_offer_id`)
        hist_rows = (
            await session.execute(
                select(SkuHistory.old_offer_id, SkuHistory.new_offer_id).where(
                    SkuHistory.account_id == account_id,
                    or_(
                        func.upper(SkuHistory.old_offer_id).in_(chunk),
                        func.upper(SkuHistory.new_offer_id).in_(chunk),
                    ),
                )
            )
        ).all()
        for old_off, new_off in hist_rows:
            old_up = _norm_offer_upper(old_off)
            if old_up and old_up in chunk_set:
                _record(
                    old_up,
                    "sku_history.old_offer_id",
                    details=f"renamed to {new_off}",
                )
            new_up = _norm_offer_upper(new_off)
            if new_up and new_up in chunk_set:
                _record(
                    new_up,
                    "sku_history.new_offer_id",
                    details=f"renamed from {old_off}",
                )

        # 4. `work_log` (`offer_id`)
        wlog_rows = (
            await session.execute(
                select(WorkLog.offer_id, WorkLog.operation_type).where(
                    WorkLog.account_id == account_id,
                    func.upper(WorkLog.offer_id).in_(chunk),
                )
            )
        ).all()
        for off, op_type in wlog_rows:
            _record(
                _norm_offer_upper(off),
                "work_log",
                details=f"operation_type={op_type}",
            )

    # Also guard `(account_id, category_code, number)` in `sku_allocations` in case `sku_code`
    # was edited in settings (e.g. `CS -> MC`) after prior numbers were already allocated.
    if category_code and number_by_upper_offer:
        offer_by_num = {num: up_off for up_off, num in number_by_upper_offer.items()}
        all_nums = list(offer_by_num.keys())
        for num_chunk in _chunked_ints(all_nums, LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE):
            num_rows = (
                await session.execute(
                    select(SkuAllocation.number, SkuAllocation.offer_id).where(
                        SkuAllocation.account_id == account_id,
                        SkuAllocation.category_code == category_code,
                        SkuAllocation.number.in_(num_chunk),
                    )
                )
            ).all()
            for num, existing_off in num_rows:
                target_upper = offer_by_num.get(num)
                if target_upper is not None:
                    _record(
                        target_upper,
                        "sku_allocations",
                        number=num,
                        details=f"number {num} already issued as {existing_off}",
                    )

    order_index = {up: idx for idx, up in enumerate(ordered_uppers)}
    sorted_conflicts = sorted(
        conflicts_by_key.values(),
        key=lambda c: (order_index.get(c.offer_id.upper(), 10**9), c.source),
    )
    return sorted_conflicts


async def _query_remote_conflicts(
    remote_checker: RemoteSkuChecker,
    *,
    account: OzonAccount,
    offer_ids: Sequence[str],
    number_by_upper_offer: Mapping[str, int] | None = None,
) -> list[SkuOccupancyConflict]:
    """Query `RemoteSkuChecker` in batches of `<= 1000` items strictly outside any DB transaction."""
    if not offer_ids:
        return []

    canonical_by_upper: dict[str, str] = {}
    deduped_offers: list[str] = []
    for raw in offer_ids:
        clean = _norm_nfc_strip(raw)
        if not clean:
            continue
        up = clean.upper()
        if up not in canonical_by_upper:
            canonical_by_upper[up] = clean
            deduped_offers.append(clean)

    remote_conflicts: dict[str, SkuOccupancyConflict] = {}
    for batch in _chunked(deduped_offers, OZON_INFO_LIST_BATCH_LIMIT):
        found = await remote_checker.find_existing_offer_ids(
            account=account,
            offer_ids=list(batch),
        )
        for item in found:
            if isinstance(item, RemoteSkuMatch):
                up = _norm_offer_upper(item.offer_id)
                if up not in canonical_by_upper:
                    continue
                state_label = (
                    "autoarchived"
                    if item.is_autoarchived
                    else ("archived" if item.is_archived else "active")
                )
                remote_conflicts[up] = SkuOccupancyConflict(
                    offer_id=canonical_by_upper[up],
                    source="ozon_remote",
                    number=(
                        number_by_upper_offer.get(up)
                        if number_by_upper_offer
                        else None
                    ),
                    ozon_product_id=item.ozon_product_id,
                    is_archived=item.is_archived or item.is_autoarchived,
                    details=state_label,
                )
            elif isinstance(item, str) and item.strip():
                up = _norm_offer_upper(item)
                if up not in canonical_by_upper:
                    continue
                remote_conflicts[up] = SkuOccupancyConflict(
                    offer_id=canonical_by_upper[up],
                    source="ozon_remote",
                    number=(
                        number_by_upper_offer.get(up)
                        if number_by_upper_offer
                        else None
                    ),
                )

    order_index = {off.upper(): idx for idx, off in enumerate(deduped_offers)}
    return sorted(
        remote_conflicts.values(),
        key=lambda c: order_index.get(c.offer_id.upper(), 10**9),
    )


async def _release_clean_read_tx_before_network(
    session: AsyncSession,
    *,
    preserve_objects: Sequence[Any] = (),
) -> None:
    """Close read-only DB transaction before external HTTP I/O (AGENTS.md invariant #10).

    Raises `SkuInvalidStateError` if `session` holds any unflushed OR already-flushed
    uncommitted writes, preventing any caller from either keeping a write transaction open
    across an Ozon API request or silently committing caller writes prematurely.
    """
    if has_uncommitted_writes(session):
        raise SkuInvalidStateError(
            "Cannot execute RemoteSkuChecker network call while AsyncSession has uncommitted "
            "writes (AGENTS.md invariant #10: short DB transactions)"
        )
    if session.in_transaction():
        if not session.sync_session.expire_on_commit:
            await session.commit()
        else:
            for obj in preserve_objects:
                if obj in session:
                    session.expunge(obj)
            await session.rollback()


async def check_sku_availability(
    session: AsyncSession,
    *,
    account_id: int,
    offer_ids: Sequence[str],
    category_code: str | None = None,
    number_by_offer_id: Mapping[str, int] | None = None,
    remote_checker: RemoteSkuChecker | None = None,
) -> SkuAvailabilityReport:
    """Batch-check `offer_ids` occupancy across the 4 local tables and optional `RemoteSkuChecker`."""
    account = await session.get(OzonAccount, account_id)
    if account is None:
        raise SkuAccountNotFoundError(account_id)

    profile: CategoryProfile | None = None
    if category_code is not None:
        profile = await session.get(CategoryProfile, category_code)
        if profile is None:
            raise SkuCategoryNotFoundError(category_code)

    clean_offers: list[str] = []
    seen_uppers: set[str] = set()
    for raw in offer_ids:
        stripped = _norm_nfc_strip(raw)
        if not stripped:
            continue
        up = stripped.upper()
        if up not in seen_uppers:
            seen_uppers.add(up)
            clean_offers.append(stripped)

    if not clean_offers:
        return SkuAvailabilityReport(checked_count=0, is_free=True, conflicts=[])

    num_by_upper: dict[str, int] | None = None
    if number_by_offer_id:
        num_by_upper = {
            _norm_offer_upper(k): v for k, v in number_by_offer_id.items()
        }
    elif profile is not None:
        derived_nums: dict[str, int] = {}
        for off in clean_offers:
            parsed_num = parse_standard_offer_id(off, account, profile)
            if parsed_num is not None:
                derived_nums[_norm_offer_upper(off)] = parsed_num
        if derived_nums:
            num_by_upper = derived_nums

    local_conflicts = await _find_local_conflicts(
        session,
        account_id=account_id,
        offer_ids=clean_offers,
        category_code=category_code,
        number_by_upper_offer=num_by_upper,
    )

    remote_conflicts: list[SkuOccupancyConflict] = []
    if remote_checker is not None:
        await _release_clean_read_tx_before_network(
            session,
            preserve_objects=(account,),
        )
        remote_conflicts = await _query_remote_conflicts(
            remote_checker,
            account=account,
            offer_ids=clean_offers,
            number_by_upper_offer=num_by_upper,
        )

    all_conflicts = [*local_conflicts, *remote_conflicts]
    order_map = {off.upper(): idx for idx, off in enumerate(clean_offers)}
    all_conflicts.sort(key=lambda c: (order_map.get(c.offer_id.upper(), 10**9), c.source))

    return SkuAvailabilityReport(
        checked_count=len(clean_offers),
        is_free=(len(all_conflicts) == 0),
        conflicts=all_conflicts,
    )


# ============================================================================
# Excel Pool Reservation & Mode Toggle
# ============================================================================


def _plan_pool_bounds(
    *,
    account: OzonAccount,
    profile: CategoryProfile,
    last_number: int,
    current_pool_start: int | None,
    current_pool_end: int | None,
    start_number: int | None,
    count: int,
    allow_discard_remainder: bool,
) -> tuple[int, int, int, int]:
    """Compute `(new_pool_start, new_pool_end, carried_over_count, newly_added_count)` and enforce pool rules."""
    if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
        raise SkuPoolInvalidBoundsError(
            f"Pool count must be a positive integer, got {count!r}"
        )
    if start_number is not None and (
        isinstance(start_number, bool) or not isinstance(start_number, int)
    ):
        raise SkuPoolInvalidBoundsError(
            f"Pool start_number must be an integer or None, got {start_number!r}"
        )

    shop_code, cat_sku_code, _ = resolve_sku_prefix(account, profile)

    # Compute current unspent remainder `[rem_start..rem_end]`, if any
    rem_start: int | None = None
    rem_end: int | None = None
    rem_count = 0
    if current_pool_start is not None and current_pool_end is not None:
        candidate = max(last_number + 1, current_pool_start)
        if candidate <= current_pool_end:
            rem_start = candidate
            rem_end = current_pool_end
            rem_count = rem_end - rem_start + 1

    # Quick-extend mode (`+10 / +20 / +30` buttons where `start_number is None`)
    if start_number is None:
        if rem_start is not None and rem_end is not None:
            new_pool_start = rem_start
            new_pool_end = rem_end + count
            carried_over = rem_count
            newly_added = count
        else:
            baseline = max(last_number, current_pool_end or 0)
            new_pool_start = baseline + 1
            new_pool_end = new_pool_start + count - 1
            carried_over = 0
            newly_added = count
    else:
        if start_number < MIN_SKU_NUMBER:
            raise SkuPoolInvalidBoundsError(
                f"Pool start_number ({start_number}) must be >= {MIN_SKU_NUMBER}"
            )
        if start_number <= last_number:
            raise SkuPoolInvalidBoundsError(
                f"Pool start_number ({start_number}) cannot be <= last_number ({last_number}); "
                "issued SKU numbers are never returned to the counter"
            )

        if rem_start is not None and rem_end is not None:
            # Case A: Explicit contiguous extension right after `rem_end` (`start_number == rem_end + 1`)
            if start_number == rem_end + 1:
                new_pool_start = rem_start
                new_pool_end = rem_end + count
                carried_over = rem_count
                newly_added = count
            # Case B: Re-specifying from exact `rem_start` without shrinking below `rem_end`
            elif start_number == rem_start and (start_number + count - 1) >= rem_end:
                new_pool_start = rem_start
                new_pool_end = start_number + count - 1
                carried_over = rem_count
                newly_added = new_pool_end - rem_end
            else:
                if not allow_discard_remainder:
                    raise SkuPoolRemainderExistsError(
                        account_id=account.id,
                        category_code=profile.category_code,
                        remainder_start=rem_start,
                        remainder_end=rem_end,
                        remainder_start_offer_id=format_offer_id(
                            shop_code,
                            cat_sku_code,
                            rem_start,
                        ),
                        remainder_end_offer_id=format_offer_id(
                            shop_code,
                            cat_sku_code,
                            rem_end,
                        ),
                        requested_start=start_number,
                    )
                new_pool_start = start_number
                new_pool_end = start_number + count - 1
                carried_over = 0
                newly_added = count
        else:
            new_pool_start = start_number
            new_pool_end = start_number + count - 1
            carried_over = 0
            newly_added = count

    if new_pool_start > MAX_SKU_NUMBER:
        raise SkuNumberOutOfBoundsError(new_pool_start)
    if new_pool_end > MAX_SKU_NUMBER:
        raise SkuNumberOutOfBoundsError(new_pool_end)

    return new_pool_start, new_pool_end, carried_over, newly_added


async def get_sku_pool_state(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str,
) -> SkuPoolState:
    """Return current counter and Excel pool state for `(account_id, category_code)`."""
    account, profile = await _get_account_and_profile(
        session,
        account_id=account_id,
        category_code=category_code,
    )
    counter = await session.get(SkuCounter, (account_id, category_code))
    if counter is None:
        return _compute_pool_state(
            account=account,
            profile=profile,
            last_number=0,
            pool_mode_enabled=True,
            pool_start=None,
            pool_end=None,
        )
    return _compute_pool_state(
        account=account,
        profile=profile,
        last_number=counter.last_number,
        pool_mode_enabled=counter.pool_mode_enabled,
        pool_start=counter.pool_start,
        pool_end=counter.pool_end,
    )


async def reserve_sku_pool(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str,
    count: int,
    start_number: int | None = None,
    remote_checker: RemoteSkuChecker | None = None,
    allow_discard_remainder: bool = False,
    commit: bool = True,
) -> SkuPoolState:
    """Reserve or contiguously extend an Excel SKU pool with batch local + Ozon pre-verification.

    Transaction safety (AGENTS.md invariant #3 & #10):
    1. Short read phase: computes candidate range `[new_pool_start..new_pool_end]` (carrying over
       any unspent remainder without gaps) and runs local 4-table occupancy pre-check.
    2. Network phase (strictly outside DB transactions): checks the entire active range against
       `remote_checker` (`/v3/product/info/list` in batches of `<= 1000`).
    3. Short atomic write phase (`BEGIN IMMEDIATE` / `FOR UPDATE`): re-verifies counter bounds and
       local 4-table occupancy under the write lock before persisting `pool_start..pool_end`.
    """
    # Phase 1: Read configuration & pre-validate locally
    try:
        account, profile = await _get_account_and_profile(
            session,
            account_id=account_id,
            category_code=category_code,
            populate_existing=True,
        )
        shop_code, cat_sku_code, _ = resolve_sku_prefix(account, profile)
        await _ensure_no_category_prefix_collision(
            session,
            account,
            profile,
            cat_sku_code,
            populate_existing=True,
        )

        existing_counter = await session.get(
            SkuCounter,
            (account_id, category_code),
            populate_existing=True,
        )
        snap_last = existing_counter.last_number if existing_counter is not None else 0
        snap_start = existing_counter.pool_start if existing_counter is not None else None
        snap_end = existing_counter.pool_end if existing_counter is not None else None

        planned_start, planned_end, _, _ = _plan_pool_bounds(
            account=account,
            profile=profile,
            last_number=snap_last,
            current_pool_start=snap_start,
            current_pool_end=snap_end,
            start_number=start_number,
            count=count,
            allow_discard_remainder=allow_discard_remainder,
        )

        candidate_offers: list[str] = []
        num_by_upper: dict[str, int] = {}
        for num in range(planned_start, planned_end + 1):
            off = format_offer_id(shop_code, cat_sku_code, num)
            candidate_offers.append(off)
            num_by_upper[off.upper()] = num

        initial_local_conflicts = await _find_local_conflicts(
            session,
            account_id=account_id,
            offer_ids=candidate_offers,
            category_code=category_code,
            number_by_upper_offer=num_by_upper,
        )
        if initial_local_conflicts:
            raise SkuConflictError(initial_local_conflicts)
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise

    # Phase 2: Remote Ozon check strictly outside any open DB transaction (Invariant #10)
    if remote_checker is not None:
        await _release_clean_read_tx_before_network(
            session,
            preserve_objects=(account,),
        )
        remote_conflicts = await _query_remote_conflicts(
            remote_checker,
            account=account,
            offer_ids=candidate_offers,
            number_by_upper_offer=num_by_upper,
        )
        if remote_conflicts:
            raise SkuConflictError(remote_conflicts)

    # Phase 3: Atomic write lock (`BEGIN IMMEDIATE` / `FOR UPDATE`) + fresh re-verification
    try:
        counter = await _lock_existing_counter(
            session,
            account_id=account_id,
            category_code=category_code,
        )
        locked_acc, locked_prof = await _get_account_and_profile(
            session,
            account_id=account_id,
            category_code=category_code,
            populate_existing=True,
        )
        locked_shop, locked_cat, _ = resolve_sku_prefix(locked_acc, locked_prof)
        await _ensure_no_category_prefix_collision(
            session,
            locked_acc,
            locked_prof,
            locked_cat,
            populate_existing=True,
        )

        cur_last = counter.last_number if counter is not None else 0
        cur_start = counter.pool_start if counter is not None else None
        cur_end = counter.pool_end if counter is not None else None

        final_start, final_end, carried_over, newly_added = _plan_pool_bounds(
            account=locked_acc,
            profile=locked_prof,
            last_number=cur_last,
            current_pool_start=cur_start,
            current_pool_end=cur_end,
            start_number=start_number,
            count=count,
            allow_discard_remainder=allow_discard_remainder,
        )

        final_offers: list[str] = []
        final_num_by_upper: dict[str, int] = {}
        for num in range(final_start, final_end + 1):
            off = format_offer_id(locked_shop, locked_cat, num)
            final_offers.append(off)
            final_num_by_upper[off.upper()] = num

        # If concurrent activity shifted `final_offers` beyond what `remote_checker` just verified,
        # require a clean retry rather than accepting unverified remote SKUs.
        if remote_checker is not None:
            verified_set = {o.upper() for o in candidate_offers}
            unverified = [o for o in final_offers if o.upper() not in verified_set]
            if unverified:
                raise SkuPoolInvalidBoundsError(
                    "Concurrent pool mutation occurred during remote Ozon verification; please retry"
                )

        locked_local_conflicts = await _find_local_conflicts(
            session,
            account_id=account_id,
            offer_ids=final_offers,
            category_code=category_code,
            number_by_upper_offer=final_num_by_upper,
        )
        if locked_local_conflicts:
            raise SkuConflictError(locked_local_conflicts)

        now = utcnow()
        if counter is None:
            counter = SkuCounter(
                account_id=account_id,
                category_code=category_code,
                last_number=0,
                pool_mode_enabled=True,
                pool_start=final_start,
                pool_end=final_end,
                updated_at=now,
            )
            session.add(counter)
        else:
            counter.pool_mode_enabled = True
            counter.pool_start = final_start
            counter.pool_end = final_end
            counter.updated_at = now

        await session.flush()
        state = _compute_pool_state(
            account=locked_acc,
            profile=locked_prof,
            last_number=counter.last_number,
            pool_mode_enabled=counter.pool_mode_enabled,
            pool_start=counter.pool_start,
            pool_end=counter.pool_end,
            carried_over_count=carried_over,
            newly_added_count=newly_added,
        )
        if commit:
            await session.commit()
        return state
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


async def set_pool_mode(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str,
    enabled: bool,
    initial_last_number: int | None = None,
    commit: bool = True,
) -> SkuPoolState:
    """Toggle `pool_mode_enabled` (for v3 transition off Excel) without ever rewinding `last_number`."""
    try:
        counter = await _lock_existing_counter(
            session,
            account_id=account_id,
            category_code=category_code,
        )
        account, profile = await _get_account_and_profile(
            session,
            account_id=account_id,
            category_code=category_code,
            populate_existing=True,
        )
        cur_last = counter.last_number if counter is not None else 0
        if initial_last_number is not None:
            if isinstance(initial_last_number, bool) or not isinstance(
                initial_last_number,
                int,
            ):
                raise SkuNumberOutOfBoundsError(-1)
            if initial_last_number < 0 or initial_last_number > MAX_SKU_NUMBER:
                raise SkuNumberOutOfBoundsError(initial_last_number)
            if initial_last_number < cur_last:
                raise SkuPoolInvalidBoundsError(
                    f"Cannot rewind last_number from {cur_last} to {initial_last_number}"
                )
            cur_last = initial_last_number

        now = utcnow()
        if counter is None:
            counter = SkuCounter(
                account_id=account_id,
                category_code=category_code,
                last_number=cur_last,
                pool_mode_enabled=bool(enabled),
                pool_start=None,
                pool_end=None,
                updated_at=now,
            )
            session.add(counter)
        else:
            counter.last_number = cur_last
            if not enabled and initial_last_number is not None:
                if (
                    counter.pool_start is not None
                    and counter.pool_start > counter.last_number + 1
                ):
                    counter.pool_start = None
                    counter.pool_end = None
            elif enabled and (
                counter.pool_start is not None and counter.pool_end is not None
            ):
                if counter.last_number >= counter.pool_end:
                    counter.pool_start = None
                    counter.pool_end = None
            counter.pool_mode_enabled = bool(enabled)
            counter.updated_at = now

        await session.flush()
        state = _compute_pool_state(
            account=account,
            profile=profile,
            last_number=counter.last_number,
            pool_mode_enabled=counter.pool_mode_enabled,
            pool_start=counter.pool_start,
            pool_end=counter.pool_end,
        )
        if commit:
            await session.commit()
        return state
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


# ============================================================================
# Transactional Counter Increment, Draft SKU Assignment & Cross-Cabinet Transfer
# ============================================================================


async def _allocate_sku_under_lock(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str,
    item_id: str | None,
    user_id: int | None,
    allocation_reason: AllocationReason,
) -> tuple[SkuCounter, OzonAccount, CategoryProfile, SkuAllocation, int | None]:
    """Internal atomic allocator assuming caller executes inside `BEGIN IMMEDIATE` / `FOR UPDATE`."""
    if allocation_reason not in ALLOCATION_REASONS:
        raise ValueError(f"Invalid allocation_reason: {allocation_reason!r}")

    counter = await _lock_existing_counter(
        session,
        account_id=account_id,
        category_code=category_code,
    )
    account, profile = await _get_account_and_profile(
        session,
        account_id=account_id,
        category_code=category_code,
        populate_existing=True,
    )
    shop_code, cat_sku_code, _ = resolve_sku_prefix(account, profile)
    await _ensure_no_category_prefix_collision(
        session,
        account,
        profile,
        cat_sku_code,
        populate_existing=True,
    )

    pool_mode_enabled = counter.pool_mode_enabled if counter is not None else True
    cur_last = counter.last_number if counter is not None else 0
    cur_start = counter.pool_start if counter is not None else None
    cur_end = counter.pool_end if counter is not None else None

    if pool_mode_enabled:
        if cur_start is None or cur_end is None:
            raise SkuPoolNotConfiguredError(
                account_id=account_id,
                category_code=category_code,
            )
        next_number = max(cur_last + 1, cur_start)
        if next_number > cur_end:
            raise SkuPoolExhaustedError(
                account_id=account_id,
                category_code=category_code,
                pool_start=cur_start,
                pool_end=cur_end,
                last_number=cur_last,
            )
    else:
        floor_num = cur_start if cur_start is not None else 1
        next_number = max(cur_last + 1, floor_num)

    if next_number > MAX_SKU_NUMBER:
        raise SkuNumberOutOfBoundsError(next_number)

    offer_id = format_offer_id(shop_code, cat_sku_code, next_number)

    local_conflicts = await _find_local_conflicts(
        session,
        account_id=account_id,
        offer_ids=[offer_id],
        category_code=category_code,
        number_by_upper_offer={offer_id.upper(): next_number},
    )
    if local_conflicts:
        raise SkuConflictError(local_conflicts)

    now = utcnow()
    if counter is None:
        counter = SkuCounter(
            account_id=account_id,
            category_code=category_code,
            last_number=next_number,
            pool_mode_enabled=False,
            pool_start=None,
            pool_end=None,
            updated_at=now,
        )
        session.add(counter)
    else:
        counter.last_number = next_number
        counter.updated_at = now

    allocation = SkuAllocation(
        account_id=account_id,
        category_code=category_code,
        offer_id=offer_id,
        number=next_number,
        item_id=item_id,
        user_id=user_id,
        allocation_reason=allocation_reason,
        created_at=now,
    )
    session.add(allocation)
    await session.flush()

    pool_remaining = (
        max(0, counter.pool_end - counter.last_number)
        if (counter.pool_mode_enabled and counter.pool_end is not None)
        else None
    )
    return counter, account, profile, allocation, pool_remaining


async def allocate_next_sku(
    session: AsyncSession,
    *,
    account_id: int,
    category_code: str,
    item_id: str | None = None,
    user_id: int | None = None,
    allocation_reason: AllocationReason = "new",
    commit: bool = True,
) -> AllocatedSkuResult:
    """Atomically increment `(account_id, category_code)` counter and record `SkuAllocation`."""
    try:
        await begin_immediate_if_sqlite(session)
        _, _, _, allocation, pool_remaining = await _allocate_sku_under_lock(
            session,
            account_id=account_id,
            category_code=category_code,
            item_id=item_id,
            user_id=user_id,
            allocation_reason=allocation_reason,
        )
        if commit:
            await session.commit()
        return AllocatedSkuResult(
            account_id=account_id,
            category_code=category_code,
            offer_id=allocation.offer_id,
            number=allocation.number,
            allocation_reason=allocation_reason,
            already_assigned=False,
            pool_remaining=pool_remaining,
        )
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


async def _load_item_for_sku_write(
    session: AsyncSession,
    item_id: str,
) -> Item:
    stmt = (
        select(Item)
        .where(Item.id == item_id)
        .options(
            selectinload(Item.book_details),
            selectinload(Item.isbns),
            selectinload(Item.listings).selectinload(OzonListing.account),
        )
    )
    item = (await lock_for_write(session, stmt)).scalar_one_or_none()
    if item is None:
        raise ItemNotFoundError(item_id)
    if item.deleted_at is not None:
        raise ItemDeletedError(item_id)
    return item


async def _has_active_ozon_job(session: AsyncSession, item_id: str) -> bool:
    stmt = select(
        exists(
            select(1).where(
                BackgroundJob.item_id == item_id,
                BackgroundJob.job_type.in_(OZON_BLOCKING_JOB_TYPES),
                BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
    )
    return bool(await session.scalar(stmt))


async def assign_sku_to_listing(
    session: AsyncSession,
    *,
    item_id: str,
    account_id: int | None = None,
    user_id: int | None = None,
    commit: bool = True,
) -> AllocatedSkuResult:
    """Assign a new SKU to an item's `OzonListing` (idempotent if `offer_id` is already set).

    Enforces MVP single-cabinet invariant («1 экземпляр = 1 кабинет со старта», ADR-004):
    never creates a second `OzonListing` if the item is already attached to another cabinet
    (callers must use `transfer_draft_to_account` before first upload).
    """
    try:
        item = await _load_item_for_sku_write(session, item_id)

        target_listing: OzonListing | None = None
        resolved_account_id: int
        if account_id is not None:
            for lst in item.listings:
                if lst.account_id == account_id:
                    target_listing = lst
                else:
                    raise SkuInvalidStateError(
                        f"Item '{item.id}' is already bound to account_id={lst.account_id}; "
                        f"use transfer_draft_to_account to move it to account_id={account_id} before upload"
                    )
            resolved_account_id = account_id
        else:
            if not item.listings:
                raise SkuInvalidStateError(
                    f"Item '{item.id}' has no OzonListing; specify account_id explicitly"
                )
            if len(item.listings) > 1:
                raise SkuInvalidStateError(
                    f"Item '{item.id}' has multiple listings; specify account_id explicitly"
                )
            target_listing = item.listings[0]
            resolved_account_id = target_listing.account_id

        # Idempotent fast path if `offer_id` is already assigned on this listing
        if target_listing is not None and target_listing.offer_id:
            account, profile = await _get_account_and_profile(
                session,
                account_id=resolved_account_id,
                category_code=item.category_code,
                populate_existing=True,
            )
            existing_alloc = (
                await session.scalars(
                    select(SkuAllocation).where(
                        SkuAllocation.account_id == resolved_account_id,
                        func.upper(SkuAllocation.offer_id)
                        == _norm_offer_upper(target_listing.offer_id),
                    )
                )
            ).first()

            # Guard: if a pre-upload draft changed `category_code` while holding an old category's SKU,
            # detach the stale SKU (leaving it permanently burned in `sku_allocations`) and allocate fresh.
            category_mismatch_on_draft = (
                target_listing.ozon_product_id is None
                and (
                    (
                        existing_alloc is not None
                        and existing_alloc.category_code != item.category_code
                    )
                    or (
                        existing_alloc is None
                        and not is_standard_offer_id(
                            target_listing.offer_id,
                            account,
                            profile,
                        )
                    )
                )
            )
            if not category_mismatch_on_draft:
                parsed_num = (
                    existing_alloc.number
                    if existing_alloc is not None
                    else (
                        parse_standard_offer_id(
                            target_listing.offer_id,
                            account,
                            profile,
                        )
                        or 0
                    )
                )
                counter = await session.get(
                    SkuCounter,
                    (resolved_account_id, item.category_code),
                    populate_existing=True,
                )
                pool_state = _compute_pool_state(
                    account=account,
                    profile=profile,
                    last_number=counter.last_number if counter is not None else 0,
                    pool_mode_enabled=(
                        counter.pool_mode_enabled if counter is not None else True
                    ),
                    pool_start=counter.pool_start if counter is not None else None,
                    pool_end=counter.pool_end if counter is not None else None,
                )
                if commit:
                    await session.commit()
                return AllocatedSkuResult(
                    account_id=resolved_account_id,
                    category_code=item.category_code,
                    offer_id=target_listing.offer_id,
                    number=parsed_num,
                    allocation_reason="new",
                    already_assigned=True,
                    pool_remaining=pool_state.remaining_count,
                )

        if (
            item.workflow_status == "ozon_processing"
            or (target_listing is not None and target_listing.ozon_status == "processing")
            or await _has_active_ozon_job(session, item.id)
        ):
            raise SkuInvalidStateError(
                f"Cannot allocate a new SKU for item '{item.id}' while Ozon upload/restore is in flight"
            )

        # Allocate SKU BEFORE creating/flushing any missing `OzonListing` so errors leave 0 partial writes
        _, account, _, allocation, pool_remaining = await _allocate_sku_under_lock(
            session,
            account_id=resolved_account_id,
            category_code=item.category_code,
            item_id=item.id,
            user_id=user_id if user_id is not None else item.created_by,
            allocation_reason="new",
        )
        now = utcnow()
        if target_listing is None:
            target_listing = OzonListing(
                item_id=item.id,
                account_id=account.id,
                offer_id=allocation.offer_id,
                ozon_status="draft",
                created_at=now,
                updated_at=now,
            )
            target_listing.account = account
            item.listings.append(target_listing)
            session.add(target_listing)
        else:
            target_listing.offer_id = allocation.offer_id
            target_listing.updated_at = now

        item.updated_at = now
        await _refresh_item_search_text(session, item)

        await session.flush()
        if commit:
            await session.commit()
        return AllocatedSkuResult(
            account_id=resolved_account_id,
            category_code=item.category_code,
            offer_id=allocation.offer_id,
            number=allocation.number,
            allocation_reason="new",
            already_assigned=False,
            pool_remaining=pool_remaining,
        )
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


async def transfer_draft_to_account(
    session: AsyncSession,
    *,
    item_id: str,
    target_account_id: int,
    user_id: int | None = None,
    assign_new_sku: bool = False,
    commit: bool = True,
) -> DraftTransferResult:
    """Transfer a pre-upload draft to another Ozon cabinet without recycling its old SKU.

    Rules (SPEC.md §6, ARCHITECTURE.md §1, AGENTS.md invariant #3):
    - Allowed ONLY before the first upload to Ozon (`ozon_product_id IS NULL`, no active
      `ozon_upload`/`ozon_restore` job, no in-flight `last_task_id`, `ozon_status == 'draft'`
      or pre-creation `'error'`).
    - If `target_account_id` equals the draft's current `account_id`, acts as an idempotent
      no-op (preserving any assigned `offer_id`).
    - If the draft already had an `offer_id` in the old cabinet:
        * `SkuCounter.last_number` and `SkuAllocation` in the old cabinet are NEVER rolled back.
        * `listing.account_id` moves to `target_account_id` and `listing.offer_id` is cleared
          (or immediately replaced from the target cabinet's counter if `assign_new_sku=True`).
        * `item.old_price` is recalculated under the target cabinet's pricing thresholds
          (unless `old_price` is manually locked).
        * The old cabinet's Shift Summary automatically detects and flags the burned SKU.
    """
    try:
        item = await _load_item_for_sku_write(session, item_id)
        target_account = await session.get(
            OzonAccount,
            target_account_id,
            populate_existing=True,
        )
        if target_account is None:
            raise SkuAccountNotFoundError(target_account_id)
        profile = await session.get(
            CategoryProfile,
            item.category_code,
            populate_existing=True,
        )

        if not item.listings:
            raise SkuInvalidStateError(
                f"Item '{item.id}' has no OzonListing to transfer"
            )
        if len(item.listings) > 1:
            raise SkuInvalidStateError(
                f"Item '{item.id}' has multiple OzonListings; cannot transfer as MVP single-cabinet draft"
            )

        listing = item.listings[0]
        source_account = listing.account or await session.get(
            OzonAccount,
            listing.account_id,
        )
        if source_account is None:
            raise SkuAccountNotFoundError(listing.account_id)

        # Idempotent no-op when transferring to the same cabinet
        if listing.account_id == target_account.id:
            new_off = listing.offer_id
            if assign_new_sku and new_off is None:
                _, _, _, alloc, _ = await _allocate_sku_under_lock(
                    session,
                    account_id=target_account.id,
                    category_code=item.category_code,
                    item_id=item.id,
                    user_id=user_id if user_id is not None else item.created_by,
                    allocation_reason="new",
                )
                listing.offer_id = alloc.offer_id
                listing.updated_at = utcnow()
                new_off = alloc.offer_id
                await _refresh_item_search_text(session, item)
                await session.flush()

            if commit:
                await session.commit()
            return DraftTransferResult(
                item_id=item.id,
                from_account_id=source_account.id,
                from_account_code=source_account.code,
                to_account_id=target_account.id,
                to_account_code=target_account.code,
                burned_offer_id=None,
                new_offer_id=new_off,
                old_price=item.old_price,
            )

        if (
            listing.ozon_product_id is not None
            or listing.ozon_status in {"active", "archived", "processing"}
            or listing.last_task_id is not None
            or item.workflow_status in {"ozon_processing", "ozon_needs_photos", "ready", "archived"}
            or await _has_active_ozon_job(session, item.id)
        ):
            raise SkuInvalidStateError(
                f"Item '{item.id}' cannot be transferred to another cabinet after Ozon upload started "
                f"(ozon_product_id={listing.ozon_product_id}, ozon_status={listing.ozon_status!r})"
            )

        burned_offer_id = listing.offer_id
        now = utcnow()

        # Move listing to target cabinet; burned_offer_id stays permanently in `sku_allocations`
        # of `source_account` and is NEVER returned to `sku_counters`!
        listing.account_id = target_account.id
        listing.account = target_account
        listing.offer_id = None
        listing.pending_offer_id = None
        listing.ozon_status = "draft"
        listing.restore_stage = "none"
        listing.last_error_json = None
        listing.updated_at = now

        new_offer_id: str | None = None
        if assign_new_sku:
            _, _, _, alloc, _ = await _allocate_sku_under_lock(
                session,
                account_id=target_account.id,
                category_code=item.category_code,
                item_id=item.id,
                user_id=user_id if user_id is not None else item.created_by,
                allocation_reason="new",
            )
            listing.offer_id = alloc.offer_id
            new_offer_id = alloc.offer_id

        if "old_price" not in set(item.manual_locks_json or []):
            item.old_price = calculate_old_price(item.price, target_account)

        reevaluate_item_soft_validations(item, profile, target_account)

        item.updated_at = now
        item.version += 1
        await _refresh_item_search_text(session, item)

        await session.flush()
        if commit:
            await session.commit()

        return DraftTransferResult(
            item_id=item.id,
            from_account_id=source_account.id,
            from_account_code=source_account.code,
            to_account_id=target_account.id,
            to_account_code=target_account.code,
            burned_offer_id=burned_offer_id,
            new_offer_id=new_offer_id,
            old_price=item.old_price,
        )
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


# ============================================================================
# Two-Phase Archive SKU Rename (`pending_offer_id -> sku_history`, ADR-015)
# ============================================================================


async def prepare_pending_sku_rename(
    session: AsyncSession,
    *,
    item_id: str,
    account_id: int,
    user_id: int | None = None,
    force: bool = False,
    commit: bool = True,
) -> PendingRenamePreparation:
    """Phase 1 of archive SKU rename: stage `pending_offer_id` while keeping `offer_id` intact.

    - If `listing.offer_id` already matches the shop+category SKU standard (and `force=False`),
      returns `needs_rename=False` without consuming any number from the pool.
    - If `listing.pending_offer_id` is already staged (retry after network/power interruption),
      returns `already_staged=True` idempotently without allocating a second SKU.
    - Otherwise allocates the next SKU (`allocation_reason='restore_rename'`) and stores it in
      `listing.pending_offer_id` so `POST /v3/product/import` (under old `offer_id`) and
      `POST /v1/product/update/offer-id` (`old -> pending_offer_id`) can execute outside DB tx.
    """
    try:
        item = await _load_item_for_sku_write(session, item_id)
        account, profile = await _get_account_and_profile(
            session,
            account_id=account_id,
            category_code=item.category_code,
            populate_existing=True,
        )

        listing = next(
            (lst for lst in item.listings if lst.account_id == account_id),
            None,
        )
        if listing is None:
            raise SkuInvalidStateError(
                f"OzonListing not found for item_id='{item_id}', account_id={account_id}"
            )
        if listing.ozon_product_id is None:
            raise SkuInvalidStateError(
                f"OzonListing id={listing.id} has no ozon_product_id; two-phase rename applies only to existing Ozon cards"
            )
        if not listing.offer_id:
            raise SkuInvalidStateError(
                f"OzonListing id={listing.id} has no current offer_id for two-phase rename"
            )

        # Idempotent retry when `pending_offer_id` was already staged on a prior attempt
        if listing.pending_offer_id:
            existing_alloc = (
                await session.scalars(
                    select(SkuAllocation).where(
                        SkuAllocation.account_id == account_id,
                        func.upper(SkuAllocation.offer_id)
                        == _norm_offer_upper(listing.pending_offer_id),
                    )
                )
            ).first()
            staged_num = (
                existing_alloc.number
                if existing_alloc is not None
                else parse_standard_offer_id(listing.pending_offer_id, account, profile)
            )
            if commit:
                await session.commit()
            return PendingRenamePreparation(
                item_id=item.id,
                account_id=account_id,
                current_offer_id=listing.offer_id,
                pending_offer_id=listing.pending_offer_id,
                needs_rename=True,
                already_staged=True,
                allocated_number=staged_num,
            )

        # Standard SKU check: keep valid standard SKUs without consuming pool numbers
        if not force and is_standard_offer_id(listing.offer_id, account, profile):
            if commit:
                await session.commit()
            return PendingRenamePreparation(
                item_id=item.id,
                account_id=account_id,
                current_offer_id=listing.offer_id,
                pending_offer_id=None,
                needs_rename=False,
                already_staged=False,
                allocated_number=None,
            )

        _, _, _, allocation, _ = await _allocate_sku_under_lock(
            session,
            account_id=account_id,
            category_code=item.category_code,
            item_id=item.id,
            user_id=user_id if user_id is not None else item.created_by,
            allocation_reason="restore_rename",
        )
        now = utcnow()
        listing.pending_offer_id = allocation.offer_id
        listing.updated_at = now
        item.updated_at = now
        await _refresh_item_search_text(session, item)

        await session.flush()
        if commit:
            await session.commit()

        return PendingRenamePreparation(
            item_id=item.id,
            account_id=account_id,
            current_offer_id=listing.offer_id,
            pending_offer_id=allocation.offer_id,
            needs_rename=True,
            already_staged=False,
            allocated_number=allocation.number,
        )
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


async def commit_pending_sku_rename(
    session: AsyncSession,
    *,
    item_id: str,
    account_id: int,
    expected_new_offer_id: str | None = None,
    commit: bool = True,
) -> SkuRenameCommitResult:
    """Phase 2 of archive SKU rename: promote `pending_offer_id -> offer_id` and write `SkuHistory`.

    Called strictly AFTER `/v1/product/update/offer-id` succeeds with `errors == []` (or after
    `/v3/product/info/list` confirms Ozon already holds `pending_offer_id`).
    Idempotent if re-invoked after a crash once already committed.
    """
    try:
        item = await _load_item_for_sku_write(session, item_id)
        listing = next(
            (lst for lst in item.listings if lst.account_id == account_id),
            None,
        )
        if listing is None:
            raise SkuInvalidStateError(
                f"OzonListing not found for item_id='{item_id}', account_id={account_id}"
            )

        norm_expected_upper = (
            _norm_offer_upper(expected_new_offer_id)
            if expected_new_offer_id is not None
            else None
        )

        # Idempotent retry path when Phase 2 already committed on a prior attempt
        if listing.pending_offer_id is None:
            if (
                norm_expected_upper
                and listing.offer_id is not None
                and _norm_offer_upper(listing.offer_id) == norm_expected_upper
            ):
                prior_hist = (
                    await session.scalars(
                        select(SkuHistory)
                        .where(
                            SkuHistory.account_id == account_id,
                            SkuHistory.item_id == item.id,
                            func.upper(SkuHistory.new_offer_id) == norm_expected_upper,
                        )
                        .order_by(SkuHistory.id.desc())
                    )
                ).first()
                if commit:
                    await session.commit()
                return SkuRenameCommitResult(
                    item_id=item.id,
                    account_id=account_id,
                    old_offer_id=(
                        prior_hist.old_offer_id
                        if prior_hist is not None
                        else listing.offer_id
                    ),
                    new_offer_id=listing.offer_id,
                    history_id=prior_hist.id if prior_hist is not None else None,
                    already_committed=True,
                )
            raise SkuInvalidStateError(
                f"OzonListing id={listing.id} has no pending_offer_id to commit"
            )

        if not listing.offer_id:
            raise SkuInvalidStateError(
                f"OzonListing id={listing.id} has no old offer_id to move into sku_history"
            )

        if (
            norm_expected_upper is not None
            and _norm_offer_upper(listing.pending_offer_id) != norm_expected_upper
        ):
            raise SkuInvalidStateError(
                f"Pending offer_id mismatch on listing id={listing.id}: "
                f"expected {expected_new_offer_id!r}, found {listing.pending_offer_id!r}"
            )

        old_offer_id = listing.offer_id
        new_offer_id = listing.pending_offer_id
        now = utcnow()

        # Guard against another listing in the same account holding `new_offer_id`
        duplicate_listing = (
            await session.scalars(
                select(OzonListing.id).where(
                    OzonListing.account_id == account_id,
                    OzonListing.id != listing.id,
                    func.upper(OzonListing.offer_id) == new_offer_id.upper(),
                )
            )
        ).first()
        if duplicate_listing is not None:
            raise SkuConflictError(
                [
                    SkuOccupancyConflict(
                        offer_id=new_offer_id,
                        source="ozon_listings.offer_id",
                        details=f"occupied by listing_id={duplicate_listing}",
                    )
                ]
            )

        listing.offer_id = new_offer_id
        listing.pending_offer_id = None
        listing.updated_at = now

        history_id: int | None = None
        if old_offer_id != new_offer_id:
            history_row = SkuHistory(
                item_id=item.id,
                account_id=account_id,
                old_offer_id=old_offer_id,
                new_offer_id=new_offer_id,
                changed_at=now,
            )
            session.add(history_row)
            await session.flush()
            history_id = history_row.id

        item.updated_at = now
        await _refresh_item_search_text(session, item)
        await session.flush()

        if commit:
            await session.commit()

        return SkuRenameCommitResult(
            item_id=item.id,
            account_id=account_id,
            old_offer_id=old_offer_id,
            new_offer_id=new_offer_id,
            history_id=history_id,
            already_committed=False,
        )
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


async def abort_pending_sku_rename(
    session: AsyncSession,
    *,
    item_id: str,
    account_id: int,
    commit: bool = True,
) -> str | None:
    """Clear `pending_offer_id` when Ozon permanently rejects `/v1/product/update/offer-id`.

    Strictly obeys AGENTS.md invariant #3: `SkuCounter.last_number` and `SkuAllocation` are
    NEVER rolled back; the aborted `pending_offer_id` remains permanently burned and appears
    in the Shift Summary so colleagues in Excel see it was consumed.
    """
    try:
        item = await _load_item_for_sku_write(session, item_id)
        listing = next(
            (lst for lst in item.listings if lst.account_id == account_id),
            None,
        )
        if listing is None:
            raise SkuInvalidStateError(
                f"OzonListing not found for item_id='{item_id}', account_id={account_id}"
            )

        burned_pending = listing.pending_offer_id
        if burned_pending is not None:
            now = utcnow()
            listing.pending_offer_id = None
            listing.updated_at = now
            item.updated_at = now
            await _refresh_item_search_text(session, item)
            await session.flush()

        if commit:
            await session.commit()
        return burned_pending
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise


# ============================================================================
# Copyable Shift Summary for Excel («Сводка смены»)
# ============================================================================


def _group_contiguous_allocations(
    sorted_allocs: Sequence[SkuAllocation],
) -> list[tuple[str, str, int]]:
    """Group allocations sorted by `number` into exact contiguous `(start_offer_id, end_offer_id, count)` runs."""
    if not sorted_allocs:
        return []

    ranges: list[tuple[str, str, int]] = []
    run_start = sorted_allocs[0]
    run_prev = sorted_allocs[0]
    run_count = 1

    for alloc in sorted_allocs[1:]:
        prefix_start = run_start.offer_id[: len(run_start.offer_id) - SKU_COUNTER_DIGITS]
        prefix_curr = alloc.offer_id[: len(alloc.offer_id) - SKU_COUNTER_DIGITS]
        if alloc.number == run_prev.number + 1 and prefix_curr == prefix_start:
            run_prev = alloc
            run_count += 1
        else:
            ranges.append((run_start.offer_id, run_prev.offer_id, run_count))
            run_start = alloc
            run_prev = alloc
            run_count = 1

    ranges.append((run_start.offer_id, run_prev.offer_id, run_count))
    return ranges


def _format_range_tuple(start_offer: str, end_offer: str, count: int) -> str:
    if start_offer == end_offer or count == 1:
        return f"{start_offer} (1 шт.)"
    return f"{start_offer}–{end_offer} ({count} шт.)"


def _resolve_shift_window_utc(
    *,
    shift_date: date | None,
    since_utc: datetime | None,
    until_utc: datetime | None,
    timezone_name: str | None,
) -> tuple[date, str, datetime, datetime]:
    if (since_utc is None) != (until_utc is None):
        raise ValueError(
            "Both since_utc and until_utc must be provided together, or neither"
        )
    tz_str = (timezone_name or get_settings().app_timezone).strip() or "Europe/Moscow"
    tz = ZoneInfo(tz_str)

    if since_utc is not None and until_utc is not None:
        s_utc = since_utc.astimezone(UTC) if since_utc.tzinfo else since_utc.replace(tzinfo=UTC)
        u_utc = until_utc.astimezone(UTC) if until_utc.tzinfo else until_utc.replace(tzinfo=UTC)
        if u_utc <= s_utc:
            raise ValueError("until_utc must be strictly greater than since_utc")
        resolved_date = shift_date or s_utc.astimezone(tz).date()
        return resolved_date, tz_str, s_utc, u_utc

    target_date = shift_date or utcnow().astimezone(tz).date()
    local_start = datetime.combine(target_date, time(0, 0, 0), tzinfo=tz)
    local_end = local_start + timedelta(days=1)
    return (
        target_date,
        tz_str,
        local_start.astimezone(UTC),
        local_end.astimezone(UTC),
    )


def _render_shift_summary_text(
    *,
    account: OzonAccount,
    shift_date: date,
    timezone_name: str,
    user_label: str | None,
    categories: Sequence[CategoryShiftSummary],
    restored_kept_sku_offer_ids: Sequence[str],
) -> str:
    """Format clear, copy-paste-friendly Russian Shift Summary for colleagues in Excel."""
    header_parts = [
        f"📋 Сводка смены для Excel — {shift_date.isoformat()} ({timezone_name})",
        f"Магазин: {account.code} — {account.name}",
    ]
    if user_label:
        header_parts.append(f"Сотрудник: {user_label}")

    lines: list[str] = ["\n".join(header_parts), ""]

    if not categories:
        lines.append("Новые артикулы за смену: не выдавались (0 шт.)")
    else:
        for cat in categories:
            lines.append(
                f"▪ {cat.category_display_name} ({cat.category_code}, префикс {cat.prefix}):"
            )
            if cat.allocated_count == 0:
                lines.append("  • Занятый диапазон за смену: нет (0 шт.)")
            else:
                formatted_runs = ", ".join(
                    _format_range_tuple(s, e, cnt)
                    for s, e, cnt in cat.allocated_ranges
                )
                total_suffix = (
                    f" — всего {cat.allocated_count} шт."
                    if len(cat.allocated_ranges) > 1
                    else ""
                )
                lines.append(
                    f"  • Занятый диапазон за смену: {formatted_runs}{total_suffix}"
                )

            if cat.renamed_entries:
                ren_parts = [
                    (
                        f"{r.old_offer_id} → {r.new_offer_id} (ожидает Ozon)"
                        if r.is_pending
                        else f"{r.old_offer_id} → {r.new_offer_id}"
                    )
                    for r in cat.renamed_entries
                ]
                lines.append(
                    f"  • В т.ч. переименование при восстановлении ({len(cat.renamed_entries)} шт.): "
                    f"{', '.join(ren_parts)}"
                )

            for burned in cat.burned_notices:
                if burned.reason == "transferred_out":
                    target_desc = (
                        f"кабинет {burned.target_account_code} «{burned.target_account_name}»"
                        if burned.target_account_code and burned.target_account_name
                        else f"кабинет {burned.target_account_code or 'другой'}"
                    )
                    lines.append(
                        f"  • ⚠️ Не выгружен (сгорел — черновик перенесён в {target_desc}, "
                        f"в счётчик не возвращается): {burned.offer_id}"
                    )
                elif burned.reason == "trashed_draft":
                    lines.append(
                        f"  • ⚠️ Не выгружен (сгорел — черновик удалён в корзину, "
                        f"в счётчик не возвращается): {burned.offer_id}"
                    )
                else:
                    lines.append(
                        f"  • ⚠️ Не выгружен (сгорел — отменён до выгрузки, "
                        f"в счётчик не возвращается): {burned.offer_id}"
                    )

            if cat.pool_mode_enabled:
                if cat.pool_start is None or cat.pool_end is None:
                    lines.append("  • Остаток пула: пул не задан")
                elif (
                    cat.pool_remaining_count
                    and cat.pool_remaining_count > 0
                    and cat.pool_remainder_start_offer_id
                    and cat.pool_remainder_end_offer_id
                ):
                    rem_text = _format_range_tuple(
                        cat.pool_remainder_start_offer_id,
                        cat.pool_remainder_end_offer_id,
                        cat.pool_remaining_count,
                    )
                    lines.append(
                        f"  • Остаток пула (переносится на следующую смену): {rem_text}"
                    )
                else:
                    lines.append(
                        "  • Остаток пула: 0 шт. (пул исчерпан — требуется новая бронь)"
                    )
            else:
                lines.append(
                    f"  • Режим пула: отключён (последний номер счётчика: {cat.last_number})"
                )
            lines.append("")

    if restored_kept_sku_offer_ids:
        joined_kept = ", ".join(restored_kept_sku_offer_ids)
        lines.append(
            f"♻️ Восстановления со старым артикулом (пул не расходуется): "
            f"{len(restored_kept_sku_offer_ids)} шт. ({joined_kept})"
        )
    else:
        lines.append(
            "♻️ Восстановления со старым артикулом (пул не расходуется): 0 шт."
        )

    return "\n".join(lines).strip()


async def build_shift_sku_summary(
    session: AsyncSession,
    *,
    account_id: int,
    shift_date: date | None = None,
    since_utc: datetime | None = None,
    until_utc: datetime | None = None,
    timezone_name: str | None = None,
    user_id: int | None = None,
    include_empty_categories: bool = False,
) -> ShiftSkuSummary:
    """Generate structured + ready-to-copy Shift Summary («Сводка смены») for colleagues in Excel.

    Includes:
    1. Exact contiguous ranges of allocated SKUs per category (never claiming gaps owned by colleagues).
    2. Explicit notices for burned SKUs (especially drafts transferred to another cabinet before upload,
       soft-deleted drafts in Trash, or aborted pending renames).
    3. Remaining Excel pool (`pool_start..pool_end`) carried over to the next shift.
    4. Separate line for archive restorations that kept their existing standard `offer_id`
       (`work_log.operation_type == 'restore_kept_sku'`).
    """
    account = await session.get(OzonAccount, account_id)
    if account is None:
        raise SkuAccountNotFoundError(account_id)

    resolved_date, tz_str, start_utc, end_utc = _resolve_shift_window_utc(
        shift_date=shift_date,
        since_utc=since_utc,
        until_utc=until_utc,
        timezone_name=timezone_name,
    )

    user_label: str | None = None
    if user_id is not None:
        from backend.db.models import User

        user_obj = await session.get(User, user_id)
        user_label = user_obj.name if user_obj is not None else f"ID {user_id}"

    # Load all profiles & counters for this account
    profiles = list(
        (
            await session.scalars(
                select(CategoryProfile).order_by(CategoryProfile.category_code.asc())
            )
        ).all()
    )
    profiles_by_code = {p.category_code: p for p in profiles}

    counters = list(
        (
            await session.scalars(
                select(SkuCounter).where(SkuCounter.account_id == account_id)
            )
        ).all()
    )
    counters_by_code = {c.category_code: c for c in counters}

    # Load shift allocations
    alloc_stmt = select(SkuAllocation).where(
        SkuAllocation.account_id == account_id,
        SkuAllocation.created_at >= start_utc,
        SkuAllocation.created_at < end_utc,
    )
    if user_id is not None:
        alloc_stmt = alloc_stmt.where(SkuAllocation.user_id == user_id)
    alloc_stmt = alloc_stmt.order_by(
        SkuAllocation.category_code.asc(),
        SkuAllocation.number.asc(),
        SkuAllocation.id.asc(),
    )
    shift_allocs = list((await session.scalars(alloc_stmt)).all())

    # Batch-load items, their current listings across ALL cabinets, and `sku_history` for shift allocations
    item_ids = sorted({a.item_id for a in shift_allocs if a.item_id is not None})
    items_by_id: dict[str, Item] = {}
    if item_ids:
        loaded_items = (
            await session.scalars(
                select(Item)
                .where(Item.id.in_(item_ids))
                .options(
                    selectinload(Item.listings).selectinload(OzonListing.account)
                )
            )
        ).all()
        items_by_id = {it.id: it for it in loaded_items}

    alloc_offers_upper = [_norm_offer_upper(a.offer_id) for a in shift_allocs]
    hist_by_new_upper: dict[str, SkuHistory] = {}
    hist_old_uppers: set[str] = set()
    if alloc_offers_upper:
        for chunk in _chunked(alloc_offers_upper, LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE):
            h_rows = (
                await session.scalars(
                    select(SkuHistory).where(
                        SkuHistory.account_id == account_id,
                        or_(
                            func.upper(SkuHistory.new_offer_id).in_(chunk),
                            func.upper(SkuHistory.old_offer_id).in_(chunk),
                        ),
                    )
                )
            ).all()
            for hr in h_rows:
                hist_by_new_upper[_norm_offer_upper(hr.new_offer_id)] = hr
                hist_old_uppers.add(_norm_offer_upper(hr.old_offer_id))

    allocs_by_cat: dict[str, list[SkuAllocation]] = {}
    for alloc in shift_allocs:
        allocs_by_cat.setdefault(alloc.category_code, []).append(alloc)

    # Order categories deterministically: known `CategoryProfile`s (BK first, then alphabetical)
    ordered_cat_codes: list[str] = []
    if "BK" in profiles_by_code:
        ordered_cat_codes.append("BK")
    for code in sorted(profiles_by_code):
        if code != "BK":
            ordered_cat_codes.append(code)
    for extra_code in sorted(set(allocs_by_cat) | set(counters_by_code)):
        if extra_code not in ordered_cat_codes:
            ordered_cat_codes.append(extra_code)

    category_summaries: list[CategoryShiftSummary] = []
    total_allocated = 0
    total_burned = 0

    for cat_code in ordered_cat_codes:
        profile = profiles_by_code.get(cat_code)
        if profile is None:
            continue

        counter = counters_by_code.get(cat_code)
        cat_allocs = allocs_by_cat.get(cat_code, [])

        has_activity_or_pool = bool(
            cat_allocs
            or (
                counter is not None
                and (
                    counter.pool_start is not None
                    or counter.pool_end is not None
                    or counter.last_number > 0
                    or not counter.pool_mode_enabled
                )
            )
        )
        if not include_empty_categories and not has_activity_or_pool:
            continue

        pool_state = _compute_pool_state(
            account=account,
            profile=profile,
            last_number=counter.last_number if counter is not None else 0,
            pool_mode_enabled=counter.pool_mode_enabled if counter is not None else True,
            pool_start=counter.pool_start if counter is not None else None,
            pool_end=counter.pool_end if counter is not None else None,
        )

        sorted_cat_allocs = sorted(cat_allocs, key=lambda a: (a.number, a.id))
        ranges = _group_contiguous_allocations(sorted_cat_allocs)

        burned_notices: list[BurnedSkuNotice] = []
        renamed_entries: list[RenamedArchiveEntry] = []
        new_items_count = 0
        restore_renamed_count = 0

        for alloc in sorted_cat_allocs:
            if alloc.allocation_reason == "restore_rename":
                restore_renamed_count += 1
            else:
                new_items_count += 1

            up_offer = _norm_offer_upper(alloc.offer_id)
            item = items_by_id.get(alloc.item_id) if alloc.item_id else None

            listing_here: OzonListing | None = None
            listing_other: OzonListing | None = None
            if item is not None:
                for lst in item.listings:
                    if lst.account_id == account_id:
                        listing_here = lst
                    elif listing_other is None:
                        listing_other = lst

            is_uncommitted_pending_here = (
                listing_here is not None
                and listing_here.pending_offer_id is not None
                and _norm_offer_upper(listing_here.pending_offer_id) == up_offer
                and up_offer not in hist_by_new_upper
            )

            # Classify whether this issued number is active in this cabinet or burned
            is_trashed_draft = (
                item is not None
                and item.deleted_at is not None
                and listing_here is not None
                and (
                    listing_here.ozon_product_id is None
                    or is_uncommitted_pending_here
                )
            )

            # Record rename mapping if this allocation was for archive restoration rename
            if alloc.allocation_reason == "restore_rename":
                matched_hist = hist_by_new_upper.get(up_offer)
                if matched_hist is not None:
                    renamed_entries.append(
                        RenamedArchiveEntry(
                            old_offer_id=matched_hist.old_offer_id,
                            new_offer_id=alloc.offer_id,
                            is_pending=False,
                        )
                    )
                elif (
                    not is_trashed_draft
                    and is_uncommitted_pending_here
                    and listing_here is not None
                    and listing_here.offer_id
                ):
                    renamed_entries.append(
                        RenamedArchiveEntry(
                            old_offer_id=listing_here.offer_id,
                            new_offer_id=alloc.offer_id,
                            is_pending=True,
                        )
                    )

            is_active_here = (
                not is_trashed_draft
                and (
                    (
                        listing_here is not None
                        and (
                            (
                                listing_here.offer_id is not None
                                and _norm_offer_upper(listing_here.offer_id) == up_offer
                            )
                            or (
                                listing_here.pending_offer_id is not None
                                and _norm_offer_upper(listing_here.pending_offer_id) == up_offer
                            )
                        )
                    )
                    or up_offer in hist_old_uppers
                    or up_offer in hist_by_new_upper
                )
            )

            if not is_active_here:
                if listing_here is None and listing_other is not None:
                    other_acc = listing_other.account
                    burned_notices.append(
                        BurnedSkuNotice(
                            offer_id=alloc.offer_id,
                            number=alloc.number,
                            item_id=alloc.item_id,
                            reason="transferred_out",
                            target_account_code=(
                                other_acc.code if other_acc is not None else None
                            ),
                            target_account_name=(
                                other_acc.name if other_acc is not None else None
                            ),
                        )
                    )
                elif is_trashed_draft:
                    burned_notices.append(
                        BurnedSkuNotice(
                            offer_id=alloc.offer_id,
                            number=alloc.number,
                            item_id=alloc.item_id,
                            reason="trashed_draft",
                        )
                    )
                else:
                    burned_notices.append(
                        BurnedSkuNotice(
                            offer_id=alloc.offer_id,
                            number=alloc.number,
                            item_id=alloc.item_id,
                            reason="aborted_or_unassigned",
                        )
                    )

        total_allocated += len(sorted_cat_allocs)
        total_burned += len(burned_notices)

        category_summaries.append(
            CategoryShiftSummary(
                category_code=cat_code,
                category_display_name=profile.display_name,
                prefix=pool_state.prefix,
                allocated_count=len(sorted_cat_allocs),
                allocated_ranges=ranges,
                new_items_count=new_items_count,
                restore_renamed_count=restore_renamed_count,
                burned_notices=burned_notices,
                renamed_entries=renamed_entries,
                pool_mode_enabled=pool_state.pool_mode_enabled,
                pool_start=pool_state.pool_start,
                pool_end=pool_state.pool_end,
                pool_remaining_count=pool_state.remaining_count,
                pool_remainder_start_offer_id=pool_state.remainder_start_offer_id,
                pool_remainder_end_offer_id=pool_state.remainder_end_offer_id,
                last_number=pool_state.last_number,
            )
        )

    # Query `work_log` for archive restorations that kept their old SKU (`restore_kept_sku`)
    wlog_stmt = select(WorkLog.offer_id).where(
        WorkLog.account_id == account_id,
        WorkLog.operation_type == "restore_kept_sku",
        WorkLog.created_at >= start_utc,
        WorkLog.created_at < end_utc,
    )
    if user_id is not None:
        wlog_stmt = wlog_stmt.where(WorkLog.user_id == user_id)
    wlog_stmt = wlog_stmt.order_by(WorkLog.created_at.asc(), WorkLog.id.asc())

    kept_skus_raw = list((await session.scalars(wlog_stmt)).all())
    seen_kept: set[str] = set()
    restored_kept_skus: list[str] = []
    for off in kept_skus_raw:
        up = off.upper()
        if up not in seen_kept:
            seen_kept.add(up)
            restored_kept_skus.append(off)

    rendered_text = _render_shift_summary_text(
        account=account,
        shift_date=resolved_date,
        timezone_name=tz_str,
        user_label=user_label,
        categories=category_summaries,
        restored_kept_sku_offer_ids=restored_kept_skus,
    )

    return ShiftSkuSummary(
        account_id=account.id,
        account_code=account.code,
        account_name=account.name,
        shift_date=resolved_date,
        timezone_name=tz_str,
        shift_start_utc=start_utc,
        shift_end_utc=end_utc,
        categories=category_summaries,
        restored_kept_sku_offer_ids=restored_kept_skus,
        total_allocated=total_allocated,
        total_burned=total_burned,
        total_restored_kept_sku=len(restored_kept_skus),
        text=rendered_text,
    )
