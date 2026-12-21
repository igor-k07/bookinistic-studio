"""Excel SKU pool planning, reservation, counter locking, and pool mode toggling."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import CategoryProfile, OzonAccount, SkuCounter, utcnow
from backend.db.session import has_uncommitted_writes, lock_for_write
from backend.services.sku.errors import (
    InvalidSkuPrefixError,
    SkuAccountNotFoundError,
    SkuCategoryNotFoundError,
    SkuConflictError,
    SkuNumberOutOfBoundsError,
    SkuPoolInvalidBoundsError,
    SkuPoolRemainderExistsError,
)
from backend.services.sku.formatting import (
    format_sku_number,
    resolve_category_sku_code,
    resolve_sku_min_digits,
    resolve_sku_prefix,
)
from backend.services.sku.occupancy import (
    _build_occupancy_lookup,
    _find_local_conflicts,
    _query_remote_conflicts,
    _release_clean_read_tx_before_network,
)
from backend.services.sku.types import (
    MAX_SKU_NUMBER,
    MAX_SKU_POOL_SIZE,
    MIN_SKU_NUMBER,
    RemoteSkuChecker,
    SkuPoolState,
)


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
    min_digits = resolve_sku_min_digits(profile)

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
                min_digits=min_digits,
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
                remainder_start_offer_id=format_sku_number(
                    prefix,
                    rem_start,
                    min_digits=min_digits,
                ),
                remainder_end_offer_id=format_sku_number(
                    prefix,
                    rem_end,
                    min_digits=min_digits,
                ),
                carried_over_count=carried_over_count,
                newly_added_count=newly_added_count,
                min_digits=min_digits,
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
            min_digits=min_digits,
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
        min_digits=min_digits,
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

    _, _, prefix = resolve_sku_prefix(account, profile)
    min_digits = resolve_sku_min_digits(profile)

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
                        remainder_start_offer_id=format_sku_number(
                            prefix,
                            rem_start,
                            min_digits=min_digits,
                        ),
                        remainder_end_offer_id=format_sku_number(
                            prefix,
                            rem_end,
                            min_digits=min_digits,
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

    if new_pool_end - new_pool_start + 1 > MAX_SKU_POOL_SIZE:
        raise SkuPoolInvalidBoundsError(f"Pool cannot exceed {MAX_SKU_POOL_SIZE} reserved offers")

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
        _, cat_sku_code, prefix = resolve_sku_prefix(account, profile)
        min_digits = resolve_sku_min_digits(profile)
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
            off = format_sku_number(prefix, num, min_digits=min_digits)
            candidate_offers.append(off)
            num_by_upper[off.upper()] = num

        candidate_queries, candidate_targets = _build_occupancy_lookup(
            account=account,
            profile=profile,
            offer_ids=candidate_offers,
            number_by_upper_offer=num_by_upper,
        )

        initial_foreign_uppers: set[str] = set()
        initial_local_conflicts = await _find_local_conflicts(
            session,
            account_id=account_id,
            offer_ids=candidate_offers,
            category_code=category_code,
            number_by_upper_offer=num_by_upper,
            query_offer_ids=candidate_queries,
            targets_by_query_upper=candidate_targets,
            foreign_offer_ids_upper=initial_foreign_uppers,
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
            query_offer_ids=candidate_queries,
            targets_by_query_upper=candidate_targets,
            foreign_query_uppers=initial_foreign_uppers,
        )
        if remote_conflicts:
            raise SkuConflictError(remote_conflicts)

    # Phase 3: Atomic write lock (`BEGIN IMMEDIATE` / `FOR UPDATE`) + fresh re-verification
    try:
        # Match the settings write lock order so an effective prefix or digit width cannot
        # change while the verified range is being committed.
        profile_stmt = select(CategoryProfile).where(CategoryProfile.category_code == category_code)
        locked_prof = (await lock_for_write(session, profile_stmt)).scalar_one_or_none()
        if locked_prof is None:
            raise SkuCategoryNotFoundError(category_code)
        account_stmt = select(OzonAccount).where(OzonAccount.id == account_id)
        locked_acc = (await lock_for_write(session, account_stmt)).scalar_one_or_none()
        if locked_acc is None:
            raise SkuAccountNotFoundError(account_id)
        counter = await _lock_existing_counter(
            session,
            account_id=account_id,
            category_code=category_code,
        )
        _, locked_cat, locked_prefix = resolve_sku_prefix(locked_acc, locked_prof)
        locked_min_digits = resolve_sku_min_digits(locked_prof)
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
            off = format_sku_number(locked_prefix, num, min_digits=locked_min_digits)
            final_offers.append(off)
            final_num_by_upper[off.upper()] = num

        final_queries, final_targets = _build_occupancy_lookup(
            account=locked_acc,
            profile=locked_prof,
            offer_ids=final_offers,
            number_by_upper_offer=final_num_by_upper,
        )

        # If concurrent activity shifted `final_offers` or format beyond what `remote_checker` just verified,
        # require a clean retry rather than accepting unverified remote SKUs.
        if remote_checker is not None:
            verified_set = {o.upper() for o in candidate_queries}
            if (
                prefix != locked_prefix
                or min_digits != locked_min_digits
                or any(o.upper() not in verified_set for o in final_queries)
            ):
                raise SkuPoolInvalidBoundsError(
                    "Concurrent pool mutation occurred during remote Ozon verification; please retry"
                )

        locked_local_conflicts = await _find_local_conflicts(
            session,
            account_id=account_id,
            offer_ids=final_offers,
            category_code=category_code,
            number_by_upper_offer=final_num_by_upper,
            query_offer_ids=final_queries,
            targets_by_query_upper=final_targets,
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

