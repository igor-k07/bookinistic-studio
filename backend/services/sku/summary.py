"""Copyable Shift Summary («Сводка смены») for colleagues working in Excel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.config import get_settings
from backend.db.models import (
    CategoryProfile,
    Item,
    OzonAccount,
    OzonListing,
    SkuAllocation,
    SkuCounter,
    SkuHistory,
    User,
    WorkLog,
    utcnow,
)
from backend.services.sku.errors import SkuAccountNotFoundError
from backend.services.sku.formatting import _chunked, _norm_offer_upper
from backend.services.sku.pool import _compute_pool_state
from backend.services.sku.types import (
    LOCAL_OCCUPANCY_QUERY_CHUNK_SIZE,
    BurnedSkuNotice,
    CategoryShiftSummary,
    RenamedArchiveEntry,
    ShiftSkuSummary,
)


def _group_contiguous_allocations(
    sorted_allocs: Sequence[SkuAllocation],
) -> list[tuple[str, str, int]]:
    """Group allocations sorted by `number` into exact contiguous `(start_offer_id, end_offer_id, count)` runs."""
    if not sorted_allocs:
        return []

    ranges: list[tuple[str, str, int]] = []
    run_start = sorted_allocs[0]
    run_prev = run_start
    run_prefix = run_start.offer_id.rstrip("0123456789")
    prev_digits = run_start.offer_id[len(run_prefix) :]
    run_count = 1

    for alloc in sorted_allocs[1:]:
        prefix = alloc.offer_id.rstrip("0123456789")
        digits = alloc.offer_id[len(prefix) :]
        # Keep natural overflow (e.g. 9999 -> 10000) in one run, but split when padding width changed.
        same_padding_run = (
            len(digits) == len(prev_digits)
            or (len(digits) > len(prev_digits) and not digits.startswith("0"))
        )
        if alloc.number == run_prev.number + 1 and prefix == run_prefix and same_padding_run:
            run_prev = alloc
            prev_digits = digits
            run_count += 1
        else:
            ranges.append((run_start.offer_id, run_prev.offer_id, run_count))
            run_start = alloc
            run_prev = alloc
            run_prefix = prefix
            prev_digits = digits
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
        s_utc = (
            since_utc.astimezone(UTC)
            if since_utc.tzinfo
            else since_utc.replace(tzinfo=UTC)
        )
        u_utc = (
            until_utc.astimezone(UTC)
            if until_utc.tzinfo
            else until_utc.replace(tzinfo=UTC)
        )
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


def _order_summary_category_codes(
    profiles_by_code: Mapping[str, CategoryProfile],
    allocs_by_cat: Mapping[str, Sequence[SkuAllocation]],
    counters_by_code: Mapping[str, SkuCounter],
) -> list[str]:
    """Order categories deterministically: `BK` first, then alphabetical `CategoryProfile`s, then extras."""
    ordered: list[str] = []
    if "BK" in profiles_by_code:
        ordered.append("BK")
    for code in sorted(profiles_by_code):
        if code != "BK":
            ordered.append(code)
    for extra_code in sorted(set(allocs_by_cat) | set(counters_by_code)):
        if extra_code not in ordered:
            ordered.append(extra_code)
    return ordered


def _classify_allocation_for_summary(
    alloc: SkuAllocation,
    *,
    account_id: int,
    items_by_id: Mapping[str, Item],
    hist_by_new_upper: Mapping[str, SkuHistory],
    hist_old_uppers: set[str],
) -> tuple[RenamedArchiveEntry | None, BurnedSkuNotice | None]:
    """Classify one shift `SkuAllocation` into optional rename record and/or burned-SKU notice."""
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
        and (listing_here.ozon_product_id is None or is_uncommitted_pending_here)
    )

    renamed_entry: RenamedArchiveEntry | None = None
    if alloc.allocation_reason == "restore_rename":
        matched_hist = hist_by_new_upper.get(up_offer)
        if matched_hist is not None:
            renamed_entry = RenamedArchiveEntry(
                old_offer_id=matched_hist.old_offer_id,
                new_offer_id=alloc.offer_id,
                is_pending=False,
            )
        elif (
            not is_trashed_draft
            and is_uncommitted_pending_here
            and listing_here is not None
            and listing_here.offer_id
        ):
            renamed_entry = RenamedArchiveEntry(
                old_offer_id=listing_here.offer_id,
                new_offer_id=alloc.offer_id,
                is_pending=True,
            )

    is_active_here = not is_trashed_draft and (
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

    burned_notice: BurnedSkuNotice | None = None
    if not is_active_here:
        if listing_here is None and listing_other is not None:
            other_acc = listing_other.account
            burned_notice = BurnedSkuNotice(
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
        elif is_trashed_draft:
            burned_notice = BurnedSkuNotice(
                offer_id=alloc.offer_id,
                number=alloc.number,
                item_id=alloc.item_id,
                reason="trashed_draft",
            )
        else:
            burned_notice = BurnedSkuNotice(
                offer_id=alloc.offer_id,
                number=alloc.number,
                item_id=alloc.item_id,
                reason="aborted_or_unassigned",
            )

    return renamed_entry, burned_notice


def _build_category_shift_summary(
    *,
    account: OzonAccount,
    profile: CategoryProfile,
    counter: SkuCounter | None,
    cat_allocs: Sequence[SkuAllocation],
    items_by_id: Mapping[str, Item],
    hist_by_new_upper: Mapping[str, SkuHistory],
    hist_old_uppers: set[str],
) -> CategoryShiftSummary:
    """Assemble contiguous ranges, renames, burned notices, and pool remainder for one category."""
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

        renamed_entry, burned_notice = _classify_allocation_for_summary(
            alloc,
            account_id=account.id,
            items_by_id=items_by_id,
            hist_by_new_upper=hist_by_new_upper,
            hist_old_uppers=hist_old_uppers,
        )
        if renamed_entry is not None:
            renamed_entries.append(renamed_entry)
        if burned_notice is not None:
            burned_notices.append(burned_notice)

    return CategoryShiftSummary(
        category_code=profile.category_code,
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


async def _load_shift_allocations_context(
    session: AsyncSession,
    *,
    account_id: int,
    start_utc: datetime,
    end_utc: datetime,
    user_id: int | None,
) -> tuple[
    dict[str, CategoryProfile],
    dict[str, SkuCounter],
    dict[str, list[SkuAllocation]],
    dict[str, Item],
    dict[str, SkuHistory],
    set[str],
]:
    """Batch-load profiles, counters, shift allocations, related items/listings, and `sku_history`."""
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

    return (
        profiles_by_code,
        counters_by_code,
        allocs_by_cat,
        items_by_id,
        hist_by_new_upper,
        hist_old_uppers,
    )


async def _load_restored_kept_skus(
    session: AsyncSession,
    *,
    account_id: int,
    start_utc: datetime,
    end_utc: datetime,
    user_id: int | None,
) -> list[str]:
    """Query `work_log` for archive restorations that kept their old SKU (`restore_kept_sku`)."""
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
    return restored_kept_skus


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
        user_obj = await session.get(User, user_id)
        user_label = user_obj.name if user_obj is not None else f"ID {user_id}"

    (
        profiles_by_code,
        counters_by_code,
        allocs_by_cat,
        items_by_id,
        hist_by_new_upper,
        hist_old_uppers,
    ) = await _load_shift_allocations_context(
        session,
        account_id=account_id,
        start_utc=start_utc,
        end_utc=end_utc,
        user_id=user_id,
    )

    ordered_cat_codes = _order_summary_category_codes(
        profiles_by_code,
        allocs_by_cat,
        counters_by_code,
    )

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

        cat_summary = _build_category_shift_summary(
            account=account,
            profile=profile,
            counter=counter,
            cat_allocs=cat_allocs,
            items_by_id=items_by_id,
            hist_by_new_upper=hist_by_new_upper,
            hist_old_uppers=hist_old_uppers,
        )
        total_allocated += cat_summary.allocated_count
        total_burned += len(cat_summary.burned_notices)
        category_summaries.append(cat_summary)

    restored_kept_skus = await _load_restored_kept_skus(
        session,
        account_id=account_id,
        start_utc=start_utc,
        end_utc=end_utc,
        user_id=user_id,
    )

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

