"""Tests for two-phase archive SKU rename (`pending_offer_id -> sku_history`), Shift Summary, and hardening cases."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
import sqlalchemy as sa

from backend.db import (
    Item,
    OzonListing,
    SearchRepository,
    SkuAllocation,
    SkuHistory,
    WorkLog,
)
from backend.services import (
    InvalidSkuPrefixError,
    SkuInvalidStateError,
    SkuNumberOutOfBoundsError,
    abort_pending_sku_rename,
    allocate_next_sku,
    assign_sku_to_listing,
    build_shift_sku_summary,
    check_sku_availability,
    commit_pending_sku_rename,
    get_sku_pool_state,
    prepare_pending_sku_rename,
    reserve_sku_pool,
    resolve_category_sku_code,
    set_pool_mode,
    soft_delete_item,
    transfer_draft_to_account,
)
from backend.tests.factories import (
    DbEnv,
    create_item_with_listing,
    seed_accounts_and_profiles,
)


async def test_two_phase_pending_offer_id_to_sku_history_idempotency_search_and_abort(
    db_env: DbEnv,
) -> None:
    """Verify two-phase archive SKU rename (`pending_offer_id -> sku_history`), standard SKU keep, and abort."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, _ = await seed_accounts_and_profiles(session)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=201, count=5)

        # Card A: Archive card whose SKU (`TSBK00012`) ALREADY matches shop standard -> `needs_rename=False`
        std_card = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Уже стандартный артикул",
            created_by=user.id,
            ozon_product_id=1001,
            offer_id="TSBK00012",
            ozon_status="archived",
            commit=False,
        )
        # Card B: Archive card with legacy Excel SKU (`DP-B-00001-30`) -> two-phase rename
        leg_card = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Superполиглот",
            created_by=user.id,
            ozon_product_id=4876339819,
            offer_id="DP-B-00001-30",
            ozon_status="archived",
            commit=False,
        )
        # Card C: Ancient archive card where Ozon rejects `/v1/product/update/offer-id` -> abort
        anc_card = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Древняя категория 2019",
            created_by=user.id,
            ozon_product_id=1003,
            offer_id="ANCIENT-99",
            ozon_status="archived",
            commit=True,
        )

        # 1. Standard SKU card consumes 0 numbers from pool
        prep_std = await prepare_pending_sku_rename(
            session,
            item_id=std_card.id,
            account_id=ts_acc.id,
            user_id=user.id,
        )
        assert prep_std.needs_rename is False
        assert prep_std.pending_offer_id is None
        pool_after_std = await get_sku_pool_state(session, account_id=ts_acc.id, category_code="BK")
        assert pool_after_std.remaining_count == 5

        # 2. Legacy SKU card Phase 1: stages `pending_offer_id='TSBK00201'` while keeping `offer_id='DP-B-00001-30'`
        prep1 = await prepare_pending_sku_rename(
            session,
            item_id=leg_card.id,
            account_id=ts_acc.id,
            user_id=user.id,
        )
        assert prep1.needs_rename is True
        assert prep1.already_staged is False
        assert prep1.current_offer_id == "DP-B-00001-30"
        assert prep1.pending_offer_id == "TSBK00201"
        assert prep1.allocated_number == 201

        # Idempotent Phase 1 retry (e.g. after network timeout during `restore_stage`) does NOT burn `202`!
        prep1_retry = await prepare_pending_sku_rename(
            session,
            item_id=leg_card.id,
            account_id=ts_acc.id,
            user_id=user.id,
        )
        assert prep1_retry.already_staged is True
        assert prep1_retry.pending_offer_id == "TSBK00201"

        # While staged in Phase 1, card is searchable by BOTH old and pending SKU
        repo = SearchRepository(session)
        assert [h.item_id for h in await repo.search("DP-B-00001-30")] == [leg_card.id]
        assert [h.item_id for h in await repo.search("TSBK00201")] == [leg_card.id]

        # Phase 2: Ozon `/v1/product/update/offer-id` succeeded -> commit `pending_offer_id -> sku_history`
        commit_res = await commit_pending_sku_rename(
            session,
            item_id=leg_card.id,
            account_id=ts_acc.id,
            expected_new_offer_id="TSBK00201",
        )
        assert commit_res.old_offer_id == "DP-B-00001-30"
        assert commit_res.new_offer_id == "TSBK00201"
        assert commit_res.history_id is not None
        assert commit_res.already_committed is False

        # Idempotent Phase 2 retry after crash does not duplicate `SkuHistory`
        commit_retry = await commit_pending_sku_rename(
            session,
            item_id=leg_card.id,
            account_id=ts_acc.id,
            expected_new_offer_id="TSBK00201",
        )
        assert commit_retry.already_committed is True
        assert commit_retry.history_id == commit_res.history_id

        hist_rows = list(
            (
                await session.scalars(
                    sa.select(SkuHistory).where(SkuHistory.item_id == leg_card.id)
                )
            ).all()
        )
        assert len(hist_rows) == 1
        assert (hist_rows[0].old_offer_id, hist_rows[0].new_offer_id) == (
            "DP-B-00001-30",
            "TSBK00201",
        )

        # Card remains searchable by BOTH historical `DP-B-00001-30` and current `TSBK00201`
        assert [h.item_id for h in await repo.search("DP-B-00001-30")] == [leg_card.id]
        assert [h.item_id for h in await repo.search("TSBK00201")] == [leg_card.id]

        # 3. Aborted rename on ancient card clears `pending_offer_id` without returning `202` to counter (#3)
        prep_anc = await prepare_pending_sku_rename(
            session,
            item_id=anc_card.id,
            account_id=ts_acc.id,
            user_id=user.id,
        )
        assert prep_anc.pending_offer_id == "TSBK00202"

        aborted_sku = await abort_pending_sku_rename(
            session,
            item_id=anc_card.id,
            account_id=ts_acc.id,
        )
        assert aborted_sku == "TSBK00202"

        next_alloc = await allocate_next_sku(
            session,
            account_id=ts_acc.id,
            category_code="BK",
            user_id=user.id,
        )
        assert next_alloc.offer_id == "TSBK00203"


async def test_realistic_shift_summary_for_excel_with_gaps_transfers_trash_renames_and_timezone(
    db_env: DbEnv,
) -> None:
    """Verify real-world Shift Summary formatting: Moscow midnight, disjoint runs, burned transfers, renames, kept SKUs."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, _ = await seed_accounts_and_profiles(session)
        # Override `CS -> MC` on `TS` as well to demonstrate custom category prefix in summary
        ts_acc.profile_overrides_json = {"CS": {"sku_code": "MC"}}
        await session.commit()

        # 1. Book morning `BK` pool `101..106` (6 numbers)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=101, count=6)

        # Create 6 items in `TS`:
        # - 101, 102, 103: normal new books
        # - 104: draft assigned `TSBK00104`, then transferred to `MN` («Основной магазин») before upload!
        # - 105: archive book `DP-B-00001-30` restored & renamed -> `TSBK00105`
        # - 106: draft assigned `TSBK00106`, then soft-deleted to Trash
        books: list[Item] = []
        for idx in range(1, 7):
            it = await create_item_with_listing(
                session,
                account_id=ts_acc.id,
                title=f"Книга смены #{idx}",
                price=504,
                created_by=user.id,
                ozon_product_id=(4876339819 if idx == 5 else None),
                offer_id=("DP-B-00001-30" if idx == 5 else None),
                ozon_status=("archived" if idx == 5 else "draft"),
                commit=False,
            )
            books.append(it)
        await session.commit()

        for idx, it in enumerate(books, start=1):
            if idx == 5:
                await prepare_pending_sku_rename(session, item_id=it.id, account_id=ts_acc.id, user_id=user.id)
                await commit_pending_sku_rename(
                    session,
                    item_id=it.id,
                    account_id=ts_acc.id,
                    expected_new_offer_id="TSBK00105",
                )
            else:
                await assign_sku_to_listing(session, item_id=it.id, user_id=user.id)

        # Transfer book #4 (`TSBK00104`) to `MN` before upload, and move book #6 (`TSBK00106`) to Trash
        await transfer_draft_to_account(
            session,
            item_id=books[3].id,
            target_account_id=mn_acc.id,
            user_id=user.id,
        )
        await soft_delete_item(session, books[5].id)

        # Colleagues in Excel took `107..150`; afternoon pool `151..160` is booked and 2 books (`151, 152`) issued
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=151, count=10)
        for aft_idx in (151, 152):
            it = await create_item_with_listing(
                session,
                account_id=ts_acc.id,
                title=f"Вечерняя книга #{aft_idx}",
                created_by=user.id,
            )
            await assign_sku_to_listing(session, item_id=it.id, user_id=user.id)

        # 2. Category `CS` (`TSMC`): pool `1..5`, 1 cassette issued (`TSMC00001`), 4 remaining (`TSMC00002..05`)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="CS", start_number=1, count=5)
        cassette = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            title="Кино — Группа крови",
            created_by=user.id,
        )
        await assign_sku_to_listing(session, item_id=cassette.id, user_id=user.id)

        # 3. Category `VN` (`TSVN`): carried-over pool `5..10` with 0 items issued today
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="VN", start_number=5, count=6)

        # 4. Force `TSBK00101` allocation timestamp to `2026-12-07 00:30:00 Europe/Moscow`
        #    (`2026-12-06 21:30:00 UTC` — previous UTC calendar date!) to verify `APP_TIMEZONE` shift window!
        target_shift_date = date(2026, 12, 7)
        moscow_0030_in_utc = datetime(2026, 12, 6, 21, 30, 0, tzinfo=UTC)
        moscow_1400_in_utc = datetime(2026, 12, 7, 11, 0, 0, tzinfo=UTC)

        all_ts_allocs = list(
            (
                await session.scalars(
                    sa.select(SkuAllocation).where(SkuAllocation.account_id == ts_acc.id)
                )
            ).all()
        )
        for a in all_ts_allocs:
            a.created_at = (
                moscow_0030_in_utc if a.offer_id == "TSBK00101" else moscow_1400_in_utc
            )

        # 5. Record 2 restorations that kept their old standard SKU (`restore_kept_sku`)
        session.add_all(
            [
                WorkLog(
                    user_id=user.id,
                    item_id=None,
                    account_id=ts_acc.id,
                    operation_type="restore_kept_sku",
                    offer_id="TSBK00012",
                    created_at=moscow_0030_in_utc,
                ),
                WorkLog(
                    user_id=user.id,
                    item_id=None,
                    account_id=ts_acc.id,
                    operation_type="restore_kept_sku",
                    offer_id="TSBK00045",
                    created_at=moscow_1400_in_utc,
                ),
            ]
        )
        await session.commit()

        summary = await build_shift_sku_summary(
            session,
            account_id=ts_acc.id,
            shift_date=target_shift_date,
            timezone_name="Europe/Moscow",
            user_id=user.id,
        )

        # Structured assertions
        assert summary.shift_date == date(2026, 12, 7)
        assert summary.total_allocated == 9  # 8 BK + 1 CS
        assert summary.total_burned == 2     # TSBK00104 (transferred) + TSBK00106 (trashed)
        assert summary.total_restored_kept_sku == 2
        assert summary.restored_kept_sku_offer_ids == ["TSBK00012", "TSBK00045"]

        # Untouched `MG` and `CD` are omitted from noise; active `BK`, `CS`, `VN` are present
        assert [c.category_code for c in summary.categories] == ["BK", "CS", "VN"]

        bk_cat = summary.categories[0]
        # Disjoint runs `101..106` and `151..152` NEVER falsely claim colleagues' `107..150`!
        assert bk_cat.allocated_ranges == [
            ("TSBK00101", "TSBK00106", 6),
            ("TSBK00151", "TSBK00152", 2),
        ]
        assert (
            bk_cat.pool_remainder_start_offer_id,
            bk_cat.pool_remainder_end_offer_id,
            bk_cat.pool_remaining_count,
        ) == ("TSBK00153", "TSBK00160", 8)

        # Copyable plain-text assertions for colleagues in Excel
        text = summary.text
        assert "Сводка смены для Excel — 2026-12-07 (Europe/Moscow)" in text
        assert "Магазин: TS — Тестовый кабинет" in text
        assert "Сотрудник: Анна" in text
        assert (
            "Занятый диапазон за смену: TSBK00101–TSBK00106 (6 шт.), TSBK00151–TSBK00152 (2 шт.) — всего 8 шт."
            in text
        )
        assert "DP-B-00001-30 → TSBK00105" in text
        assert (
            "черновик перенесён в кабинет MN «Основной магазин», в счётчик не возвращается): TSBK00104"
            in text
        )
        assert (
            "черновик удалён в корзину, в счётчик не возвращается): TSBK00106"
            in text
        )
        assert "Остаток пула (переносится на следующую смену): TSBK00153–TSBK00160 (8 шт.)" in text
        assert "Аудиокассеты (CS, префикс TSMC):" in text
        assert "Занятый диапазон за смену: TSMC00001 (1 шт.)" in text
        assert "Остаток пула (переносится на следующую смену): TSMC00002–TSMC00005 (4 шт.)" in text
        assert "Винил (VN, префикс TSVN):" in text
        assert "Остаток пула (переносится на следующую смену): TSVN00005–TSVN00010 (6 шт.)" in text
        assert (
            "Восстановления со старым артикулом (пул не расходуется): 2 шт. (TSBK00012, TSBK00045)"
            in text
        )


async def test_availability_number_derivation_v3_initial_number_and_rename_summary_hardening(
    db_env: DbEnv,
) -> None:
    """Verify `check_sku_availability` number derivation, `set_pool_mode` floor, draft rename block, and trashed pending SKU."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, profiles = await seed_accounts_and_profiles(session)

        # 1. Invalid non-string `sku_code` override raises `InvalidSkuPrefixError` instead of silent fallback
        ts_acc.profile_overrides_json = {"CS": {"sku_code": 12}}
        with pytest.raises(InvalidSkuPrefixError):
            resolve_category_sku_code(ts_acc, profiles["CS"])
        ts_acc.profile_overrides_json = None
        await session.commit()

        # 2. `check_sku_availability(..., category_code="CS")` automatically derives counter numbers
        session.add(
            SkuAllocation(
                account_id=ts_acc.id,
                category_code="CS",
                offer_id="TSCS00012",
                number=12,
                item_id=None,
                user_id=user.id,
                allocation_reason="new",
            )
        )
        profiles["CS"].sku_code = "MC"
        await session.commit()

        avail = await check_sku_availability(
            session,
            account_id=ts_acc.id,
            offer_ids=["TSMC00012"],
            category_code="CS",
        )
        assert avail.is_free is False
        assert avail.conflicts[0].number == 12

        # 3. `set_pool_mode(enabled=False, initial_last_number=50)` clears unspent `101..105` floor so next is `51`
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="VN", start_number=101, count=5)
        with pytest.raises(SkuNumberOutOfBoundsError):
            await set_pool_mode(
                session,
                account_id=ts_acc.id,
                category_code="VN",
                enabled=False,
                initial_last_number=True,  # type: ignore[arg-type]
            )
        v3_vn = await set_pool_mode(
            session,
            account_id=ts_acc.id,
            category_code="VN",
            enabled=False,
            initial_last_number=50,
        )
        assert v3_vn.next_number == 51
        vn_alloc = await allocate_next_sku(session, account_id=ts_acc.id, category_code="VN", user_id=user.id)
        assert vn_alloc.offer_id == "TSVN00051"

        # 4. `prepare_pending_sku_rename` rejects local unuploaded drafts (`ozon_product_id is None`)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=1, count=5)
        local_draft = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Локальный черновик",
            created_by=user.id,
            ozon_product_id=None,
            offer_id="OLD-DRAFT-1",
            ozon_status="draft",
            commit=False,
        )
        # Archive card that stages Phase-1 `pending_offer_id` and is then soft-deleted to Trash
        arch_trashed = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Архив удалён после Фазы 1",
            created_by=user.id,
            ozon_product_id=777001,
            offer_id="OLD-ARCH-1",
            ozon_status="archived",
            commit=False,
        )
        # Archive card with case/whitespace-varied `expected_new_offer_id`
        arch_case = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Архив регистр",
            created_by=user.id,
            ozon_product_id=777002,
            offer_id="OLD-ARCH-2",
            ozon_status="archived",
            commit=True,
        )

        with pytest.raises(SkuInvalidStateError, match="no ozon_product_id"):
            await prepare_pending_sku_rename(session, item_id=local_draft.id, account_id=ts_acc.id)

        p_trash = await prepare_pending_sku_rename(
            session,
            item_id=arch_trashed.id,
            account_id=ts_acc.id,
            user_id=user.id,
        )
        assert p_trash.pending_offer_id == "TSBK00001"
        await soft_delete_item(session, arch_trashed.id)

        p_case = await prepare_pending_sku_rename(
            session,
            item_id=arch_case.id,
            account_id=ts_acc.id,
            user_id=user.id,
        )
        assert p_case.pending_offer_id == "TSBK00002"
        c_case = await commit_pending_sku_rename(
            session,
            item_id=arch_case.id,
            account_id=ts_acc.id,
            expected_new_offer_id="  tsbk00002  ",
        )
        assert c_case.new_offer_id == "TSBK00002"
        c_case_retry = await commit_pending_sku_rename(
            session,
            item_id=arch_case.id,
            account_id=ts_acc.id,
            expected_new_offer_id="tsbk00002",
        )
        assert c_case_retry.already_committed is True
        assert c_case_retry.new_offer_id == "TSBK00002"

        # Summary marks `TSBK00001` (soft-deleted archive card with uncommitted pending rename) as burned!
        with pytest.raises(ValueError, match="since_utc and until_utc"):
            await build_shift_sku_summary(
                session,
                account_id=ts_acc.id,
                since_utc=datetime.now(UTC),
            )

        summary = await build_shift_sku_summary(session, account_id=ts_acc.id)
        bk_summary = next(c for c in summary.categories if c.category_code == "BK")
        assert [b.offer_id for b in bk_summary.burned_notices] == ["TSBK00001"]
        assert bk_summary.burned_notices[0].reason == "trashed_draft"
        assert [r.new_offer_id for r in bk_summary.renamed_entries] == ["TSBK00002"]



async def test_excel_summary_groups_a_range_across_five_digit_boundary(db_env: DbEnv) -> None:
    _, factory, _ = db_env
    async with factory() as session:
        _, account, _, _ = await seed_accounts_and_profiles(session)
        await reserve_sku_pool(session, account_id=account.id, category_code="BK", start_number=99_999, count=3)
        await allocate_next_sku(session, account_id=account.id, category_code="BK")
        await allocate_next_sku(session, account_id=account.id, category_code="BK")
        summary = await build_shift_sku_summary(session, account_id=account.id)
        assert "TSBK99999–TSBK100000 (2 шт.)" in summary.text
        assert "TSBK100001" in summary.text
