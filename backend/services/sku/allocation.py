"""Transactional SKU counter increment, draft assignment, and cross-cabinet transfer."""

from __future__ import annotations

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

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
    utcnow,
)
from backend.db.search import compose_item_search_text
from backend.db.session import begin_immediate_if_sqlite, lock_for_write
from backend.services.item_patch import (
    ACTIVE_JOB_STATUSES,
    OZON_BLOCKING_JOB_TYPES,
    ItemDeletedError,
    ItemNotFoundError,
    calculate_old_price,
    reevaluate_item_soft_validations,
)
from backend.services.templates import invalidate_dictionaries
from backend.services.sku.errors import (
    SkuAccountNotFoundError,
    SkuConflictError,
    SkuInvalidStateError,
    SkuNumberOutOfBoundsError,
    SkuPoolExhaustedError,
    SkuPoolNotConfiguredError,
)
from backend.services.sku.formatting import (
    _norm_offer_upper,
    format_sku_number,
    is_standard_offer_id,
    parse_standard_offer_id,
    resolve_sku_min_digits,
    resolve_sku_prefix,
)
from backend.services.sku.occupancy import (
    _build_occupancy_lookup,
    _find_local_conflicts,
)
from backend.services.sku.pool import (
    _abort_write_safely,
    _compute_pool_state,
    _ensure_no_category_prefix_collision,
    _get_account_and_profile,
    _lock_existing_counter,
)
from backend.services.sku.types import (
    MAX_SKU_NUMBER,
    AllocatedSkuResult,
    AllocationReason,
    DraftTransferResult,
)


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


async def _has_active_ozon_job(session: AsyncSession, item_id: str, *, except_job_id: int | None = None) -> bool:
    stmt = select(
        exists(
            select(1).where(
                BackgroundJob.item_id == item_id,
                BackgroundJob.id != except_job_id,
                BackgroundJob.job_type.in_(OZON_BLOCKING_JOB_TYPES),
                BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
    )
    return bool(await session.scalar(stmt))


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
    _, cat_sku_code, prefix = resolve_sku_prefix(account, profile)
    min_digits = resolve_sku_min_digits(profile)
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

    offer_id = format_sku_number(prefix, next_number, min_digits=min_digits)
    num_by_upper = {offer_id.upper(): next_number}
    query_offers, targets_by_query_upper = _build_occupancy_lookup(
        account=account,
        profile=profile,
        offer_ids=[offer_id],
        number_by_upper_offer=num_by_upper,
    )

    local_conflicts = await _find_local_conflicts(
        session,
        account_id=account_id,
        offer_ids=[offer_id],
        category_code=category_code,
        number_by_upper_offer=num_by_upper,
        query_offer_ids=query_offers,
        targets_by_query_upper=targets_by_query_upper,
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


async def assign_sku_to_listing(
    session: AsyncSession,
    *,
    item_id: str,
    account_id: int | None = None,
    user_id: int | None = None,
    commit: bool = True,
    publishing_job_id: int | None = None,
    draft_only: bool = False,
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

        if draft_only and (
            target_listing is None
            or target_listing.ozon_status != "draft"
            or target_listing.ozon_product_id is not None
            or item.field_meta_json.get("restoration")
        ):
            raise SkuInvalidStateError("Артикул можно присвоить только черновику до выгрузки")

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
            or await _has_active_ozon_job(session, item.id, except_job_id=publishing_job_id)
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
        item.shift_activity_at = now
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
                now = utcnow()
                listing.offer_id = alloc.offer_id
                listing.updated_at = now
                item.updated_at = now
                item.shift_activity_at = now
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
            or item.workflow_status
            in {"ozon_processing", "ozon_needs_photos", "ready", "archived"}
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

        meta = dict(item.field_meta_json or {})
        invalidate_dictionaries(item, meta, {"account_id"}, item.manual_locks_json or [])
        item.field_meta_json = meta
        reevaluate_item_soft_validations(item, profile, target_account)

        item.updated_at = now
        item.shift_activity_at = now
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

