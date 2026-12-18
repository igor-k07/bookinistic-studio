"""Crash-safe, idempotent two-phase archive SKU rename (`pending_offer_id -> sku_history`, ADR-015)."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import OzonListing, SkuAllocation, SkuHistory, utcnow
from backend.services.sku.allocation import (
    _allocate_sku_under_lock,
    _load_item_for_sku_write,
    _refresh_item_search_text,
)
from backend.services.sku.errors import SkuConflictError, SkuInvalidStateError
from backend.services.sku.formatting import (
    _norm_offer_upper,
    is_standard_offer_id,
    parse_standard_offer_id,
)
from backend.services.sku.pool import _abort_write_safely, _get_account_and_profile
from backend.services.sku.types import (
    PendingRenamePreparation,
    SkuOccupancyConflict,
    SkuRenameCommitResult,
)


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

        # The allocation ledger also covers prefixes changed before format history was recorded.
        keep_offer = not force and is_standard_offer_id(listing.offer_id, account, profile)
        if not force and not keep_offer:
            keep_offer = (await session.scalar(
                select(SkuAllocation.id).where(
                    SkuAllocation.account_id == account_id,
                    SkuAllocation.category_code == item.category_code,
                    SkuAllocation.item_id == item.id,
                    func.upper(SkuAllocation.offer_id) == _norm_offer_upper(listing.offer_id),
                )
            )) is not None
        if keep_offer:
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
        item.shift_activity_at = now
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
        item.shift_activity_at = now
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
            item.shift_activity_at = now
            await _refresh_item_search_text(session, item)
            await session.flush()

        if commit:
            await session.commit()
        return burned_pending
    except Exception:
        await _abort_write_safely(session, commit=commit)
        raise

