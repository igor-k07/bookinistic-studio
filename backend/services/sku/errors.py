"""Domain exceptions for SKU numbering, Excel pools, and two-phase renames."""

from __future__ import annotations

from collections.abc import Sequence

from backend.services.sku.types import (
    MAX_SKU_NUMBER,
    MIN_SKU_NUMBER,
    SKU_COUNTER_DIGITS,
    SkuOccupancyConflict,
)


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

