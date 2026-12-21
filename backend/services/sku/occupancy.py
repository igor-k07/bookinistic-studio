"""SKU occupancy verification across 4 local tables and `RemoteSkuChecker`."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import (
    CategoryProfile,
    Item,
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
    expand_equivalent_offer_ids,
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


def _build_occupancy_lookup(
    *,
    account: OzonAccount | None,
    profile: CategoryProfile | None,
    offer_ids: Sequence[str],
    number_by_upper_offer: Mapping[str, int] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Expand requested `offer_ids` with equivalent historical variants sharing the same counter number."""
    query_offers: list[str] = []
    seen_query: set[str] = set()
    targets_by_query_upper: dict[str, list[str]] = defaultdict(list)

    def _add_query(candidate: str, target_upper: str) -> None:
        up = candidate.upper()
        if up not in seen_query:
            seen_query.add(up)
            query_offers.append(candidate)
        if target_upper not in targets_by_query_upper[up]:
            targets_by_query_upper[up].append(target_upper)

    requested_pairs: list[tuple[str, str]] = []
    seen_req: set[str] = set()
    for raw in offer_ids:
        clean = _norm_nfc_strip(raw)
        if not clean:
            continue
        up = clean.upper()
        if up not in seen_req:
            seen_req.add(up)
            requested_pairs.append((clean, up))
            _add_query(clean, up)

    if account is not None and profile is not None:
        for clean, up in requested_pairs:
            number = (
                number_by_upper_offer.get(up)
                if number_by_upper_offer
                else parse_standard_offer_id(clean, account, profile)
            )
            if number is None:
                continue
            for variant in expand_equivalent_offer_ids(account, profile, number):
                _add_query(variant, up)

    return query_offers, dict(targets_by_query_upper)


async def _find_local_conflicts(
    session: AsyncSession,
    *,
    account_id: int,
    offer_ids: Sequence[str],
    category_code: str | None = None,
    number_by_upper_offer: Mapping[str, int] | None = None,
    query_offer_ids: Sequence[str] | None = None,
    targets_by_query_upper: Mapping[str, Sequence[str]] | None = None,
    foreign_offer_ids_upper: set[str] | None = None,
) -> list[SkuOccupancyConflict]:
    """Check candidate `offer_ids` (and counter numbers) across all 4 local SKU-bearing tables:
    1. `ozon_listings` (`offer_id` and `pending_offer_id`, including Trash items)
    2. `sku_allocations` (`offer_id` + `(account_id, category_code, number)`)
    3. `sku_history` (`old_offer_id` and `new_offer_id`)
    4. `work_log` (`offer_id`)

    Exact full-string collisions always block regardless of category (enforcing cabinet-wide
    `UNIQUE (account_id, offer_id)`). Expanded historical variants (e.g. a former prefix reused
    by another category) only block when the local row belongs to the same category or has an
    unknown category (`item_id IS NULL`).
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

    query_uppers: list[str] = []
    seen_query: set[str] = set()
    for raw in (query_offer_ids if query_offer_ids is not None else offer_ids):
        clean = _norm_nfc_strip(raw)
        if not clean:
            continue
        up = clean.upper()
        if up not in seen_query:
            seen_query.add(up)
            query_uppers.append(up)

    conflicts_by_key: dict[tuple[str, CollisionSource], SkuOccupancyConflict] = {}
    same_or_unknown_uppers: set[str] = set()
    foreign_uppers: set[str] = set()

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

    def _record_match(
        found_raw: str | None,
        source: CollisionSource,
        *,
        row_category: str | None = None,
        number: int | None = None,
        ozon_product_id: int | None = None,
        is_archived: bool = False,
        details: str | None = None,
    ) -> None:
        found_clean = _norm_nfc_strip(found_raw)
        found_up = found_clean.upper()
        if not found_up:
            return
        if category_code is not None:
            if row_category is None or row_category == category_code:
                same_or_unknown_uppers.add(found_up)
            else:
                foreign_uppers.add(found_up)
        targets = (
            list(targets_by_query_upper.get(found_up, ()))
            if targets_by_query_upper is not None
            else ([found_up] if found_up in canonical_by_upper else [])
        )
        if found_up in canonical_by_upper and found_up not in targets:
            targets.insert(0, found_up)
        for target_up in targets:
            if (
                category_code is not None
                and target_up != found_up
                and row_category is not None
                and row_category != category_code
            ):
                continue
            match_details = (
                details
                if target_up == found_up
                else (f"matches {found_clean} ({details})" if details else f"matches {found_clean}")
            )
            _record(
                target_up,
                source,
                number=number,
                ozon_product_id=ozon_product_id,
                is_archived=is_archived,
                details=match_details,
            )

    for chunk in _chunked(query_uppers, LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE):
        # 1. `ozon_listings` (`offer_id` and `pending_offer_id`)
        listing_rows = (
            await session.execute(
                select(
                    OzonListing.offer_id,
                    OzonListing.pending_offer_id,
                    OzonListing.ozon_product_id,
                    OzonListing.ozon_status,
                    Item.category_code,
                )
                .join(Item, Item.id == OzonListing.item_id)
                .where(
                    OzonListing.account_id == account_id,
                    or_(
                        func.upper(OzonListing.offer_id).in_(chunk),
                        func.upper(OzonListing.pending_offer_id).in_(chunk),
                    ),
                )
            )
        ).all()
        chunk_set = set(chunk)
        for off, pend, prod_id, oz_status, item_cat in listing_rows:
            off_up = _norm_offer_upper(off)
            if off_up and off_up in chunk_set:
                _record_match(
                    off,
                    "ozon_listings.offer_id",
                    row_category=item_cat,
                    ozon_product_id=prod_id,
                    is_archived=(oz_status == "archived"),
                    details=f"ozon_status={oz_status}",
                )
            pend_up = _norm_offer_upper(pend)
            if pend_up and pend_up in chunk_set:
                _record_match(
                    pend,
                    "ozon_listings.pending_offer_id",
                    row_category=item_cat,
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
                    SkuAllocation.category_code,
                ).where(
                    SkuAllocation.account_id == account_id,
                    func.upper(SkuAllocation.offer_id).in_(chunk),
                )
            )
        ).all()
        for off, num, reason, alloc_cat in alloc_rows:
            _record_match(
                off,
                "sku_allocations",
                row_category=alloc_cat,
                number=num,
                details=f"allocation_reason={reason}",
            )

        # 3. `sku_history` (`old_offer_id` and `new_offer_id`)
        hist_rows = (
            await session.execute(
                select(
                    SkuHistory.old_offer_id,
                    SkuHistory.new_offer_id,
                    Item.category_code,
                )
                .outerjoin(Item, Item.id == SkuHistory.item_id)
                .where(
                    SkuHistory.account_id == account_id,
                    or_(
                        func.upper(SkuHistory.old_offer_id).in_(chunk),
                        func.upper(SkuHistory.new_offer_id).in_(chunk),
                    ),
                )
            )
        ).all()
        for old_off, new_off, item_cat in hist_rows:
            old_up = _norm_offer_upper(old_off)
            if old_up and old_up in chunk_set:
                _record_match(
                    old_off,
                    "sku_history.old_offer_id",
                    row_category=item_cat,
                    details=f"renamed to {new_off}",
                )
            new_up = _norm_offer_upper(new_off)
            if new_up and new_up in chunk_set:
                _record_match(
                    new_off,
                    "sku_history.new_offer_id",
                    row_category=item_cat,
                    details=f"renamed from {old_off}",
                )

        # 4. `work_log` (`offer_id`)
        wlog_rows = (
            await session.execute(
                select(
                    WorkLog.offer_id,
                    WorkLog.operation_type,
                    Item.category_code,
                )
                .outerjoin(Item, Item.id == WorkLog.item_id)
                .where(
                    WorkLog.account_id == account_id,
                    func.upper(WorkLog.offer_id).in_(chunk),
                )
            )
        ).all()
        for off, op_type, item_cat in wlog_rows:
            _record_match(
                off,
                "work_log",
                row_category=item_cat,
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

    if foreign_offer_ids_upper is not None and category_code is not None:
        foreign_offer_ids_upper.update(foreign_uppers - same_or_unknown_uppers)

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
    query_offer_ids: Sequence[str] | None = None,
    targets_by_query_upper: Mapping[str, Sequence[str]] | None = None,
    foreign_query_uppers: set[str] | frozenset[str] | None = None,
) -> list[SkuOccupancyConflict]:
    """Query `RemoteSkuChecker` in batches of `<= 1000` items strictly outside any DB transaction."""
    if not offer_ids:
        return []

    canonical_by_upper: dict[str, str] = {}
    deduped_requested: list[str] = []
    for raw in offer_ids:
        clean = _norm_nfc_strip(raw)
        if not clean:
            continue
        up = clean.upper()
        if up not in canonical_by_upper:
            canonical_by_upper[up] = clean
            deduped_requested.append(clean)

    deduped_queries: list[str] = []
    seen_queries: set[str] = set()
    for raw in (query_offer_ids if query_offer_ids is not None else offer_ids):
        clean = _norm_nfc_strip(raw)
        if not clean:
            continue
        up = clean.upper()
        if up not in seen_queries:
            seen_queries.add(up)
            deduped_queries.append(clean)

    remote_conflicts: dict[str, SkuOccupancyConflict] = {}
    for batch in _chunked(deduped_queries, OZON_INFO_LIST_BATCH_LIMIT):
        found = await remote_checker.find_existing_offer_ids(
            account=account,
            offer_ids=list(batch),
        )
        for item in found:
            if isinstance(item, RemoteSkuMatch):
                found_clean = _norm_nfc_strip(item.offer_id)
                up = found_clean.upper()
                targets = (
                    list(targets_by_query_upper.get(up, ()))
                    if targets_by_query_upper is not None
                    else ([up] if up in canonical_by_upper else [])
                )
                if up in canonical_by_upper and up not in targets:
                    targets.insert(0, up)
                state_label = (
                    "autoarchived"
                    if item.is_autoarchived
                    else ("archived" if item.is_archived else "active")
                )
                for target_up in targets:
                    if target_up not in canonical_by_upper:
                        continue
                    if (
                        foreign_query_uppers is not None
                        and target_up != up
                        and up in foreign_query_uppers
                    ):
                        continue
                    if target_up in remote_conflicts and target_up != up:
                        continue
                    details = state_label if target_up == up else f"matches {found_clean} ({state_label})"
                    remote_conflicts[target_up] = SkuOccupancyConflict(
                        offer_id=canonical_by_upper[target_up],
                        source="ozon_remote",
                        number=(
                            number_by_upper_offer.get(target_up)
                            if number_by_upper_offer
                            else None
                        ),
                        ozon_product_id=item.ozon_product_id,
                        is_archived=item.is_archived or item.is_autoarchived,
                        details=details,
                    )
            elif isinstance(item, str) and item.strip():
                found_clean = _norm_nfc_strip(item)
                up = found_clean.upper()
                targets = (
                    list(targets_by_query_upper.get(up, ()))
                    if targets_by_query_upper is not None
                    else ([up] if up in canonical_by_upper else [])
                )
                if up in canonical_by_upper and up not in targets:
                    targets.insert(0, up)
                for target_up in targets:
                    if target_up not in canonical_by_upper:
                        continue
                    if (
                        foreign_query_uppers is not None
                        and target_up != up
                        and up in foreign_query_uppers
                    ):
                        continue
                    if target_up in remote_conflicts and target_up != up:
                        continue
                    remote_conflicts[target_up] = SkuOccupancyConflict(
                        offer_id=canonical_by_upper[target_up],
                        source="ozon_remote",
                        number=(
                            number_by_upper_offer.get(target_up)
                            if number_by_upper_offer
                            else None
                        ),
                        details=None if target_up == up else f"matches {found_clean}",
                    )

    order_index = {off.upper(): idx for idx, off in enumerate(deduped_requested)}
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

    query_offers, targets_by_query_upper = _build_occupancy_lookup(
        account=account,
        profile=profile,
        offer_ids=clean_offers,
        number_by_upper_offer=num_by_upper,
    )

    foreign_uppers: set[str] = set()
    local_conflicts = await _find_local_conflicts(
        session,
        account_id=account_id,
        offer_ids=clean_offers,
        category_code=category_code,
        number_by_upper_offer=num_by_upper,
        query_offer_ids=query_offers,
        targets_by_query_upper=targets_by_query_upper,
        foreign_offer_ids_upper=foreign_uppers,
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
            query_offer_ids=query_offers,
            targets_by_query_upper=targets_by_query_upper,
            foreign_query_uppers=foreign_uppers,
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

