"""Tests for concurrent SKU allocation, idempotent listing assignment, and cross-cabinet draft transfer."""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from backend.db import (
    BackgroundJob,
    SearchRepository,
    SkuCounter,
    for_update_if_supported,
)
from backend.services import (
    InvalidPatchFieldError,
    SkuInvalidStateError,
    SkuPoolExhaustedError,
    allocate_next_sku,
    assign_sku_to_listing,
    patch_item,
    reserve_sku_pool,
    transfer_draft_to_account,
)
from backend.tests.factories import (
    DbEnv,
    create_item_with_listing,
    seed_accounts_and_profiles,
)


async def test_parallel_concurrent_sku_allocation_pool_boundary_race_and_pg_for_update(
    db_env: DbEnv,
) -> None:
    """20 concurrent tasks racing for a 12-item pool produce 12 unique SKUs + 8 clean exhaustion errors."""
    _, factory, _ = db_env

    async with factory() as setup_session:
        user, ts_acc, mn_acc, _ = await seed_accounts_and_profiles(setup_session)
        await reserve_sku_pool(
            setup_session,
            account_id=ts_acc.id,
            category_code="BK",
            start_number=1,
            count=12,
        )
        await reserve_sku_pool(
            setup_session,
            account_id=ts_acc.id,
            category_code="VN",
            start_number=1,
            count=8,
        )
        await reserve_sku_pool(
            setup_session,
            account_id=mn_acc.id,
            category_code="BK",
            start_number=1,
            count=8,
        )
        ts_id, mn_id, user_id = ts_acc.id, mn_acc.id, user.id

    async def _worker(acc_id: int, cat_code: str) -> str:
        async with factory() as s:
            res = await allocate_next_sku(
                s,
                account_id=acc_id,
                category_code=cat_code,
                user_id=user_id,
            )
            return res.offer_id

    ts_bk_outcomes, ts_vn_outcomes, mn_bk_outcomes = await asyncio.gather(
        asyncio.gather(*(_worker(ts_id, "BK") for _ in range(20)), return_exceptions=True),
        asyncio.gather(*(_worker(ts_id, "VN") for _ in range(8))),
        asyncio.gather(*(_worker(mn_id, "BK") for _ in range(8))),
    )

    ts_bk_skus = sorted(r for r in ts_bk_outcomes if isinstance(r, str))
    ts_bk_errors = [r for r in ts_bk_outcomes if isinstance(r, BaseException)]

    assert ts_bk_skus == [f"TSBK{n:05d}" for n in range(1, 13)]
    assert len(ts_bk_errors) == 8
    assert all(isinstance(err, SkuPoolExhaustedError) for err in ts_bk_errors)

    assert sorted(ts_vn_outcomes) == [f"TSVN{n:05d}" for n in range(1, 9)]
    assert sorted(mn_bk_outcomes) == [f"MNBK{n:05d}" for n in range(1, 9)]

    # Verify DB counter states match exact upper bounds
    async with factory() as check_session:
        c_ts_bk = await check_session.get(SkuCounter, (ts_id, "BK"))
        c_ts_vn = await check_session.get(SkuCounter, (ts_id, "VN"))
        c_mn_bk = await check_session.get(SkuCounter, (mn_id, "BK"))
        assert c_ts_bk is not None and c_ts_bk.last_number == 12
        assert c_ts_vn is not None and c_ts_vn.last_number == 8
        assert c_mn_bk is not None and c_mn_bk.last_number == 8

    # Verify PostgreSQL dialect attaches `FOR UPDATE` on `SkuCounter` lock query (Invariant #11)
    pg_stmt = for_update_if_supported(
        sa.select(SkuCounter).where(
            SkuCounter.account_id == 1,
            SkuCounter.category_code == "BK",
        ),
        postgresql.dialect(),
    )
    compiled_pg = str(pg_stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in compiled_pg


async def test_assign_sku_idempotency_and_draft_transfer_across_cabinets_burns_old_sku(
    db_env: DbEnv,
) -> None:
    """Transferring a draft that already received a SKU never recycles the old number and recalculates old_price."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, _ = await seed_accounts_and_profiles(session)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=1, count=10)
        await reserve_sku_pool(session, account_id=mn_acc.id, category_code="BK", start_number=51, count=10)

        # Create draft book in `TS` (price=504, 25% markup -> old_price=630)
        draft = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Братья Карамазовы",
            price=504,
            old_price=630,
            created_by=user.id,
        )

        # 1. Assign SKU in `TS` -> `TSBK00001`; repeated call is idempotent!
        first_assign = await assign_sku_to_listing(
            session,
            item_id=draft.id,
            user_id=user.id,
        )
        assert first_assign.offer_id == "TSBK00001"
        assert first_assign.already_assigned is False
        assert first_assign.pool_remaining == 9

        second_assign = await assign_sku_to_listing(
            session,
            item_id=draft.id,
            user_id=user.id,
        )
        assert second_assign.offer_id == "TSBK00001"
        assert second_assign.already_assigned is True
        assert second_assign.pool_remaining == 9

        # Same-cabinet transfer is a safe no-op that does NOT burn `TSBK00001`
        noop_transfer = await transfer_draft_to_account(
            session,
            item_id=draft.id,
            target_account_id=ts_acc.id,
        )
        assert noop_transfer.burned_offer_id is None
        assert noop_transfer.new_offer_id == "TSBK00001"

        # 2. Transfer draft to `MN` BEFORE upload (`assign_new_sku=False`)
        transfer_res = await transfer_draft_to_account(
            session,
            item_id=draft.id,
            target_account_id=mn_acc.id,
            user_id=user.id,
            assign_new_sku=False,
        )
        assert transfer_res.from_account_code == "TS"
        assert transfer_res.to_account_code == "MN"
        assert transfer_res.burned_offer_id == "TSBK00001"
        assert transfer_res.new_offer_id is None
        # `MN` has `old_price_markup_pct=40` -> `round(504 * 1.40) = 706`
        assert transfer_res.old_price == 706

        # Old SKU `TSBK00001` is NEVER returned to `TS` counter: next book in `TS` gets `TSBK00002`!
        next_in_ts = await allocate_next_sku(
            session,
            account_id=ts_acc.id,
            category_code="BK",
            user_id=user.id,
        )
        assert next_in_ts.offer_id == "TSBK00002"

        # Now assign SKU in `MN` -> gets `MNBK00051` from `MN`'s independent pool!
        mn_assign = await assign_sku_to_listing(
            session,
            item_id=draft.id,
            user_id=user.id,
        )
        assert mn_assign.offer_id == "MNBK00051"

        # SearchRepository reflects the cabinet move and new SKU immediately
        repo = SearchRepository(session)
        assert await repo.search("TSBK00001", account_id=ts_acc.id) == []
        mn_hits = await repo.search("MNBK00051", account_id=mn_acc.id)
        assert [h.item_id for h in mn_hits] == [draft.id]

        # 3. Once upload is queued/running or `ozon_product_id` exists, cross-cabinet transfer is blocked!
        upload_job = BackgroundJob(
            job_type="ozon_upload",
            item_id=draft.id,
            account_id=mn_acc.id,
            status="queued",
        )
        session.add(upload_job)
        await session.commit()

        with pytest.raises(SkuInvalidStateError, match="cannot be transferred"):
            await transfer_draft_to_account(
                session,
                item_id=draft.id,
                target_account_id=ts_acc.id,
            )


async def test_single_cabinet_rule_draft_category_change_and_roundtrip_transfer_soft_validation(
    db_env: DbEnv,
) -> None:
    """Verify MVP 1-item-1-cabinet rule, pre-upload draft category switch SKU burn, and transfer soft-rule reset."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, profiles = await seed_accounts_and_profiles(session)
        profiles["BK"].price_min = 150
        profiles["BK"].price_must_end_with = "4"
        # `MN` requires higher `price_min=500` for `BK` via `profile_overrides_json`
        mn_acc.profile_overrides_json = {"BK": {"price_min": 500}}
        await session.commit()

        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=1, count=5)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="MG", start_number=1, count=5)
        await reserve_sku_pool(session, account_id=mn_acc.id, category_code="BK", start_number=1, count=5)

        draft = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            title="Редкий альманах",
            created_by=user.id,
        )

        # Enter valid `TS` price `254` (`>= 150`, ends with `4`) and confirm review
        await patch_item(
            session,
            draft.id,
            base_version=draft.version,
            dirty_fields={"price": 254, "review_confirmed": True},
        )
        assert draft.review_confirmed is True

        # 1. Assign `TSBK00001` in `TS`
        r_bk = await assign_sku_to_listing(session, item_id=draft.id, user_id=user.id)
        assert r_bk.offer_id == "TSBK00001"

        # Attempting `assign_sku_to_listing` directly on `MN` (without `transfer_draft_to_account`) is blocked (#7)
        with pytest.raises(SkuInvalidStateError, match="already bound to account_id"):
            await assign_sku_to_listing(session, item_id=draft.id, account_id=mn_acc.id)

        # 2. Employee changes draft category `BK -> MG` before upload:
        #    `TSBK00001` detaches from listing (staying burned in `BK`), and `assign_sku_to_listing` issues `TSMG00001`!
        patched_mg = await patch_item(
            session,
            draft.id,
            base_version=draft.version,
            dirty_fields={"category_code": "MG"},
        )
        assert patched_mg.item.listings[0].offer_id is None

        r_mg = await assign_sku_to_listing(session, item_id=draft.id, user_id=user.id)
        assert r_mg.offer_id == "TSMG00001"

        # Switch back `MG -> BK` and transfer `TS -> MN`:
        # `MN` has `price_min=500`, so `price=254` turns yellow and resets `review_confirmed = False`!
        await patch_item(
            session,
            draft.id,
            base_version=draft.version,
            dirty_fields={"category_code": "BK", "review_confirmed": True},
        )
        assert draft.review_confirmed is True

        await transfer_draft_to_account(
            session,
            item_id=draft.id,
            target_account_id=mn_acc.id,
            user_id=user.id,
            assign_new_sku=True,
        )
        assert draft.listings[0].offer_id == "MNBK00001"
        assert draft.field_meta_json["price"]["status"] == "yellow"
        assert draft.review_confirmed is False

        # Round-trip transfer `MN -> TS` burns `MNBK00001` in `MN` and issues `TSBK00002` in `TS`!
        back_to_ts = await transfer_draft_to_account(
            session,
            item_id=draft.id,
            target_account_id=ts_acc.id,
            user_id=user.id,
            assign_new_sku=True,
        )
        assert back_to_ts.burned_offer_id == "MNBK00001"
        assert back_to_ts.new_offer_id == "TSBK00002"

        # Once `ozon_product_id` is set, changing `category_code` via `patch_item` is blocked
        draft.listings[0].ozon_product_id = 999001
        await session.commit()
        with pytest.raises(InvalidPatchFieldError):
            await patch_item(
                session,
                draft.id,
                base_version=draft.version,
                dirty_fields={"category_code": "MG"},
            )

