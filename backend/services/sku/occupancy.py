"""SKU occupancy verification across 4 local tables and `RemoteSkuChecker`."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import (
    CategoryProfile,
    OzonAccount,
    OzonListing,
    SkuAllocation,
    SkuHistory,
    WorkLog,
)
from backend.db.session import has_uncommitted_writes
from backend.services.sku.errors import (
    SkuAccountNotFoundError,
    SkuCategoryNotFoundError,
    SkuInvalidStateError,
)
from backend.services.sku.formatting import (
    _chunked,
    _chunked_ints,
    _norm_nfc_strip,
    _norm_offer_upper,
    parse_standard_offer_id,
)
from backend.services.sku.types import (
    LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE,
    OZON_INFO_LIST_BATCH_LIMIT,
    CollisionSource,
    RemoteSkuChecker,
    RemoteSkuMatch,
    SkuAvailabilityReport,
    SkuOccupancyConflict,
)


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
            else (
                number_by_upper_offer.get(upper_offer)
                if number_by_upper_offer
                else None
            )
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
        offers_by_number: dict[int, list[str]] = defaultdict(list)
        for offer, number in number_by_upper_offer.items():
            offers_by_number[number].append(offer)
        for num_chunk in _chunked_ints(list(offers_by_number), LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE):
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
                for target_upper in offers_by_number[num]:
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
    all_conflicts.sort(
        key=lambda c: (order_map.get(c.offer_id.upper(), 10**9), c.source)
    )

    return SkuAvailabilityReport(
        checked_count=len(clean_offers),
        is_free=(len(all_conflicts) == 0),
        conflicts=all_conflicts,
    )

