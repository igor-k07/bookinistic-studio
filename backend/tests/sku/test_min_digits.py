"""Tests for shared per-category SKU minimum digit width, historical occupancy, boundaries, and migration 0013."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from alembic import command

from sqlalchemy import select

from backend.db.models import CategoryProfile, OzonAccount, SkuAllocation, User
from backend.db.session import create_db_engine, create_session_factory
from backend.services.sku import (
    MAX_SKU_COUNTER_DIGITS,
    MAX_SKU_NUMBER,
    MIN_SKU_COUNTER_DIGITS,
    allocate_next_sku,
    build_shift_sku_summary,
    check_sku_availability,
    format_offer_id,
    get_sku_pool_state,
    is_standard_offer_id,
    parse_standard_offer_id,
    prepare_pending_sku_rename,
    reserve_sku_pool,
)
from backend.services.sku.errors import InvalidSkuPrefixError, SkuConflictError
from backend.services.sku.types import RemoteSkuMatch
from backend.tests.factories import (
    DbEnv,
    create_item_with_listing,
    make_alembic_config,
    seed_accounts_and_profiles,
)


def test_min_digits_formatting_boundaries_and_50_char_limit() -> None:
    assert format_offer_id("TS", "BK", 42, min_digits=5) == "TSBK00042"
    assert format_offer_id("TS", "MC", 42, shop_separator="-", number_separator="_", min_digits=4) == "TS-MC_0042"

    # Growth past 9999 and 99999 without truncation
    assert format_offer_id("TS", "MC", 9_999, shop_separator="-", number_separator="_", min_digits=4) == "TS-MC_9999"
    assert format_offer_id("TS", "MC", 10_000, shop_separator="-", number_separator="_", min_digits=4) == "TS-MC_10000"
    assert format_offer_id("TS", "BK", 99_999, min_digits=5) == "TSBK99999"
    assert format_offer_id("TS", "BK", 100_000, min_digits=5) == "TSBK100000"

    # All supported widths (1..10) keep 40-char prefix + number within Ozon's 50-char limit
    max_cat = "C" * 36  # TS (2) + "-" (1) + 36 + "_" (1) = 40 chars
    for digits in range(MIN_SKU_COUNTER_DIGITS, MAX_SKU_COUNTER_DIGITS + 1):
        small = format_offer_id("TS", max_cat, 42, shop_separator="-", number_separator="_", min_digits=digits)
        large = format_offer_id("TS", max_cat, MAX_SKU_NUMBER, shop_separator="-", number_separator="_", min_digits=digits)
        assert len(small) <= 50
        assert len(large) == 50

    for bad_digits in (0, -1, 11, True, "4"):
        with pytest.raises(InvalidSkuPrefixError):
            format_offer_id("TS", "BK", 42, min_digits=bad_digits)  # type: ignore[arg-type]


def test_parse_recognizes_current_and_previous_digit_widths_and_rejects_unconfigured_widths() -> None:
    account = OzonAccount(
        code="TS",
        profile_overrides_json={
            "CS": {
                "sku_code": "MC",
                "sku_shop_separator": "-",
                "sku_number_separator": "_",
                "sku_previous_prefixes": ["TSCS"],
            },
        },
    )
    cs_profile = CategoryProfile(
        category_code="CS",
        sku_code="CS",
        sku_min_digits=4,
        sku_previous_min_digits_json=[5],
    )
    bk_profile = CategoryProfile(
        category_code="BK",
        sku_code="BK",
        sku_min_digits=5,
        sku_previous_min_digits_json=None,
    )

    # Current 4-digit and historical 5-digit (both current and previous prefix) are recognized
    for valid_offer, expected_num in [
        ("TS-MC_0042", 42),
        ("TS-MC_00042", 42),
        ("TSCS00042", 42),
        ("TSCS0042", 42),
        ("TS-MC_9999", 9_999),
        ("TS-MC_10000", 10_000),
        ("TS-MC_99999", 99_999),
        ("TS-MC_100000", 100_000),
    ]:
        assert parse_standard_offer_id(valid_offer, account, cs_profile) == expected_num
        assert is_standard_offer_id(valid_offer, account, cs_profile) is True

    # Unconfigured widths (6 digits with leading zeros, 3 digits, 0000) are rejected
    for invalid_offer in ("TS-MC_000042", "TS-MC_042", "TS-MC_0000", "TSBK00042"):
        assert parse_standard_offer_id(invalid_offer, account, cs_profile) is None

    # Books never had 4-digit format, so 4-digit TSBK0042 is rejected while 5-digit TSBK00042 passes
    assert parse_standard_offer_id("TSBK00042", account, bk_profile) == 42
    assert parse_standard_offer_id("TSBK0042", account, bk_profile) is None


async def test_legacy_five_digit_sku_blocks_four_digit_reissue_locally_and_in_ozon_archive(
    db_env: DbEnv,
) -> None:
    _, factory, _ = db_env
    async with factory() as session:
        user, ts_acc, _, profiles = await seed_accounts_and_profiles(session)
        profiles["CS"].sku_min_digits = 4
        profiles["CS"].sku_previous_min_digits_json = [5]
        ts_acc.profile_overrides_json = {
            "CS": {
                "sku_code": "MC",
                "sku_shop_separator": "-",
                "sku_number_separator": "_",
                "sku_previous_prefixes": ["TSCS"],
            }
        }
        await session.commit()

        # 1. Remote Ozon archive holds legacy 5-digit `TS-MC_00042` (not in local DB yet)
        class ArchiveChecker:
            async def find_existing_offer_ids(self, *, account, offer_ids):
                assert "TS-MC_0042" in offer_ids
                assert "TS-MC_00042" in offer_ids
                assert "TSCS00042" in offer_ids
                return [RemoteSkuMatch("TS-MC_00042", ozon_product_id=777001, is_archived=True)]

        with pytest.raises(SkuConflictError) as remote_exc:
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="CS",
                start_number=42,
                count=2,
                remote_checker=ArchiveChecker(),
            )
        assert [(c.offer_id, c.number, c.source, c.is_archived) for c in remote_exc.value.conflicts] == [
            ("TS-MC_0042", 42, "ozon_remote", True),
        ]
        assert "TS-MC_00042" in (remote_exc.value.conflicts[0].details or "")

        report_remote = await check_sku_availability(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            offer_ids=["TS-MC_0042"],
            remote_checker=ArchiveChecker(),
        )
        assert report_remote.is_free is False
        assert report_remote.conflicts[0].offer_id == "TS-MC_0042"
        assert report_remote.conflicts[0].number == 42

        # 2. Local imported Ozon card with 5-digit `TS-MC_00042` (no `sku_allocations` row!)
        imported_card = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            title="Архивная аудиокассета",
            created_by=user.id,
            ozon_product_id=777001,
            offer_id="TS-MC_00042",
            ozon_status="archived",
        )

        # Restoring it recognizes `TS-MC_00042` as valid and does NOT rename it
        prep = await prepare_pending_sku_rename(
            session,
            item_id=imported_card.id,
            account_id=ts_acc.id,
            user_id=user.id,
        )
        assert prep.needs_rename is False
        assert prep.pending_offer_id is None

        # Reserving pool 42..43 locally is blocked by imported `TS-MC_00042`
        with pytest.raises(SkuConflictError) as local_exc:
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="CS",
                start_number=42,
                count=2,
            )
        assert [(c.offer_id, c.number, c.source) for c in local_exc.value.conflicts] == [
            ("TS-MC_0042", 42, "ozon_listings.offer_id"),
        ]
        assert "TS-MC_00042" in (local_exc.value.conflicts[0].details or "")

        # Direct allocation of 42 (e.g. if imported after pool existed) is ALSO blocked
        await reserve_sku_pool(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            start_number=43,
            count=2,
        )
        alloc43 = await allocate_next_sku(session, account_id=ts_acc.id, category_code="CS", user_id=user.id)
        assert alloc43.offer_id == "TS-MC_0043"

        # Simulate imported legacy `TS-MC_00044` arriving while 44 is still in the pool
        await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            title="Вторая импортированная кассета",
            created_by=user.id,
            ozon_product_id=777002,
            offer_id="TS-MC_00044",
            ozon_status="active",
        )
        with pytest.raises(SkuConflictError) as alloc_exc:
            await allocate_next_sku(session, account_id=ts_acc.id, category_code="CS", user_id=user.id)
        assert alloc_exc.value.conflicts[0].offer_id == "TS-MC_0044"
        assert "TS-MC_00044" in (alloc_exc.value.conflicts[0].details or "")


async def test_summary_groups_overflow_across_9999_and_splits_width_change(db_env: DbEnv) -> None:
    _, factory, _ = db_env
    async with factory() as session:
        user, ts_acc, _, profiles = await seed_accounts_and_profiles(session)
        profiles["CS"].sku_min_digits = 4
        profiles["CS"].sku_previous_min_digits_json = [5]
        ts_acc.profile_overrides_json = {
            "CS": {"sku_code": "MC", "sku_shop_separator": "-", "sku_number_separator": "_"},
        }
        await session.commit()

        # Issue 9999 and 10000 across the 4->5 digit boundary
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="CS", start_number=9_999, count=4)
        a1 = await allocate_next_sku(session, account_id=ts_acc.id, category_code="CS", user_id=user.id)
        a2 = await allocate_next_sku(session, account_id=ts_acc.id, category_code="CS", user_id=user.id)
        assert (a1.offer_id, a2.offer_id) == ("TS-MC_9999", "TS-MC_10000")

        # Also check that a mid-shift padding width change (00042 -> 0043) is NOT merged into one run
        session.add_all([
            SkuAllocation(
                account_id=ts_acc.id, category_code="MG", offer_id="TSMG00042",
                number=42, user_id=user.id, allocation_reason="new",
            ),
            SkuAllocation(
                account_id=ts_acc.id, category_code="MG", offer_id="TSMG0043",
                number=43, user_id=user.id, allocation_reason="new",
            ),
        ])
        profiles["MG"].sku_min_digits = 4
        profiles["MG"].sku_previous_min_digits_json = [5]
        await session.commit()

        summary = await build_shift_sku_summary(session, account_id=ts_acc.id)
        cs_summary = next(c for c in summary.categories if c.category_code == "CS")
        mg_summary = next(c for c in summary.categories if c.category_code == "MG")
        assert cs_summary.allocated_ranges == [("TS-MC_9999", "TS-MC_10000", 2)]
        assert cs_summary.pool_remainder_start_offer_id == "TS-MC_10001"
        assert cs_summary.pool_remainder_end_offer_id == "TS-MC_10002"
        assert mg_summary.allocated_ranges == [("TSMG00042", "TSMG00042", 1), ("TSMG0043", "TSMG0043", 1)]
        assert "TS-MC_9999–TS-MC_10000 (2 шт.)" in summary.text
        assert "TSMG00042 (1 шт.), TSMG0043 (1 шт.)" in summary.text


def test_migration_0013_preserves_active_pools_in_old_five_digit_format(tmp_path: Path) -> None:
    db_file = tmp_path / "active_pools_copy.db"
    cfg = make_alembic_config(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    command.upgrade(cfg, "0012_old_price_default")

    with sqlite3.connect(db_file) as db:
        ts_id = db.execute("SELECT id FROM ozon_accounts WHERE code = 'TS'").fetchone()[0]
        # Active unspent pool in CS (5 digits) + exhausted pool in MG + active pool in BK
        db.execute(
            "INSERT INTO sku_counters (account_id, category_code, last_number, pool_mode_enabled, pool_start, pool_end) "
            "VALUES (?, 'CS', 5, 1, 1, 20), (?, 'MG', 10, 1, 1, 10), (?, 'BK', 4, 1, 1, 20)",
            (ts_id, ts_id, ts_id),
        )
        db.commit()

    command.upgrade(cfg, "head")

    with sqlite3.connect(db_file) as db:
        rows = {
            code: (digits, json.loads(prev) if prev is not None else None)
            for code, digits, prev in db.execute(
                "SELECT category_code, sku_min_digits, sku_previous_min_digits_json FROM category_profiles"
            ).fetchall()
        }
        cs_counter = db.execute(
            "SELECT last_number, pool_start, pool_end FROM sku_counters WHERE account_id = ? AND category_code = 'CS'",
            (ts_id,),
        ).fetchone()

    # BK stays 5; CS keeps 5 because it has an active unspent pool (with [4] history so legacy 4-digit SKUs stay recognized);
    # MG (exhausted), VN, CD switch to 4 with [5] history
    assert rows["BK"] == (5, None)
    assert rows["CS"] == (5, [4])
    assert rows["MG"] == (4, [5])
    assert rows["VN"] == (4, [5])
    assert rows["CD"] == (4, [5])
    assert cs_counter == (5, 1, 20)


def _migrate_cd_with_active_pool(tmp_path: Path, name: str) -> str:
    db_file = tmp_path / name
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = make_alembic_config(db_url)
    command.upgrade(cfg, "0012_old_price_default")

    with sqlite3.connect(db_file) as db:
        ts_id = db.execute("SELECT id FROM ozon_accounts WHERE code = 'TS'").fetchone()[0]
        db.execute(
            "INSERT INTO sku_counters (account_id, category_code, last_number, pool_mode_enabled, pool_start, pool_end) "
            "VALUES (?, 'CD', 39, 1, 40, 41)",
            (ts_id,),
        )
        db.commit()

    command.upgrade(cfg, "head")
    return db_url


async def test_migration_0013_active_pool_blocks_legacy_four_digit_extension(
    tmp_path: Path,
) -> None:
    db_url = _migrate_cd_with_active_pool(tmp_path, "cd_active_pool_extend.db")
    engine = create_db_engine(db_url)
    try:
        factory = create_session_factory(engine)
        async with factory() as session:
            ts_acc = (await session.scalars(select(OzonAccount).where(OzonAccount.code == "TS"))).one()

            pool_before = await get_sku_pool_state(session, account_id=ts_acc.id, category_code="CD")
            assert pool_before.min_digits == 5
            assert pool_before.remainder_start_offer_id == "TSCD00040"
            assert pool_before.remainder_end_offer_id == "TSCD00041"

            class ArchiveChecker:
                async def find_existing_offer_ids(self, *, account, offer_ids):
                    if "TSCD0042" in offer_ids:
                        return [RemoteSkuMatch("TSCD0042", ozon_product_id=888001, is_archived=True)]
                    return []

            with pytest.raises(SkuConflictError) as exc_info:
                await reserve_sku_pool(
                    session,
                    account_id=ts_acc.id,
                    category_code="CD",
                    start_number=None,
                    count=1,
                    remote_checker=ArchiveChecker(),
                )
            assert [
                (c.offer_id, c.number, c.source, c.is_archived)
                for c in exc_info.value.conflicts
            ] == [("TSCD00042", 42, "ozon_remote", True)]
            assert "TSCD0042" in (exc_info.value.conflicts[0].details or "")

            pool_after = await get_sku_pool_state(session, account_id=ts_acc.id, category_code="CD")
            assert pool_after.min_digits == 5
            assert pool_after.last_number == 39
            assert pool_after.remainder_start_offer_id == "TSCD00040"
            assert pool_after.remainder_end_offer_id == "TSCD00041"
    finally:
        await engine.dispose()


async def test_migration_0013_active_pool_restore_keeps_legacy_four_digit_sku(
    tmp_path: Path,
) -> None:
    db_url = _migrate_cd_with_active_pool(tmp_path, "cd_active_pool_restore.db")
    engine = create_db_engine(db_url)
    try:
        factory = create_session_factory(engine)
        async with factory() as session:
            ts_acc = (await session.scalars(select(OzonAccount).where(OzonAccount.code == "TS"))).one()
            user = (await session.scalars(select(User).order_by(User.id))).first()
            assert user is not None

            imported_card = await create_item_with_listing(
                session,
                account_id=ts_acc.id,
                category_code="CD",
                title="Архивный CD",
                created_by=user.id,
                ozon_product_id=888001,
                offer_id="TSCD0042",
                ozon_status="archived",
            )
            prep = await prepare_pending_sku_rename(
                session,
                item_id=imported_card.id,
                account_id=ts_acc.id,
                user_id=user.id,
            )
            assert prep.needs_rename is False
            assert prep.pending_offer_id is None
            assert prep.current_offer_id == "TSCD0042"

            pool_after = await get_sku_pool_state(session, account_id=ts_acc.id, category_code="CD")
            assert pool_after.min_digits == 5
            assert pool_after.last_number == 39
            assert pool_after.remainder_start_offer_id == "TSCD00040"
            assert pool_after.remainder_end_offer_id == "TSCD00041"
    finally:
        await engine.dispose()


