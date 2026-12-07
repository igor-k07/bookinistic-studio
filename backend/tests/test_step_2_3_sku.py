"""Comprehensive pytest suite for Step 2.3: `backend/services/sku.py` & Excel pools.

Covers:
1. Prefix resolution (`ozon_accounts.profile_overrides_json` -> `category_profiles.sku_code`),
   Cyrillic/Latin prefixes, 5-digit bounds (`1..99999`), standard SKU recognition, and
   same-cabinet duplicate prefix protection.
2. Excel pool reservation (`pool_start..pool_end`), unspent remainder carry-over without gaps,
   protection against non-contiguous remainder loss, hard stop on `pool_end`, monotonic
   non-return invariant (#3), and v3 `pool_mode_enabled=False` toggle.
3. Local occupancy check across all 4 SKU-bearing tables (`ozon_listings` `offer_id` &
   `pending_offer_id` including Trash, `sku_allocations` `offer_id` & `number`,
   `sku_history` `old_offer_id` & `new_offer_id`, `work_log` `offer_id`).
4. `RemoteSkuChecker` protocol against real Ozon fixture `docs/ozon-samples/03_offer_id_check.json`,
   `<= 1000` batch chunking, and strict enforcement of zero open DB transactions during network I/O
   (AGENTS.md invariant #10).
5. High-concurrency `asyncio.gather` parallel SKU allocation on SQLite WAL (`BEGIN IMMEDIATE`),
   exact pool-boundary race serialization, multi-(account, category) independence, and PostgreSQL
   `FOR UPDATE` DDL/DML compilation (AGENTS.md invariant #11).
6. Idempotent `assign_sku_to_listing` and pre-upload `transfer_draft_to_account`: old SKU never
   returns to counter, target cabinet recalculates `old_price`, post-upload transfer is blocked.
7. Crash-safe, idempotent two-phase archive rename (`pending_offer_id -> sku_history`),
   `SearchRepository` synchronization across old & new SKUs, and burned `abort_pending_sku_rename`.
8. Realistic copy-pasteable Shift Summary («Сводка смены») for colleagues in Excel, including
   `APP_TIMEZONE` midnight boundaries, non-contiguous runs, transferred/trashed burned SKU markers,
   archive renames, pool remainders, and `restore_kept_sku` lines.
"""

from __future__ import annotations

import asyncio
import json
import unicodedata
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend.config import PROJECT_ROOT
from backend.db import (
    BackgroundJob,
    BookDetails,
    CategoryProfile,
    Item,
    OzonAccount,
    OzonListing,
    SearchRepository,
    SkuAllocation,
    SkuCounter,
    SkuHistory,
    User,
    WorkLog,
    create_db_engine,
    create_session_factory,
    for_update_if_supported,
)
from backend.services import (
    MAX_SKU_NUMBER,
    OZON_INFO_LIST_BATCH_LIMIT,
    InvalidPatchFieldError,
    InvalidSkuPrefixError,
    RemoteSkuChecker,
    RemoteSkuMatch,
    SkuAccountNotFoundError,
    SkuCategoryNotFoundError,
    SkuConflictError,
    SkuInvalidStateError,
    SkuNumberOutOfBoundsError,
    SkuPoolExhaustedError,
    SkuPoolInvalidBoundsError,
    SkuPoolNotConfiguredError,
    SkuPoolRemainderExistsError,
    abort_pending_sku_rename,
    allocate_next_sku,
    assign_sku_to_listing,
    build_shift_sku_summary,
    check_sku_availability,
    commit_pending_sku_rename,
    format_offer_id,
    get_sku_pool_state,
    is_standard_offer_id,
    parse_ozon_info_list_matches,
    parse_standard_offer_id,
    patch_item,
    prepare_pending_sku_rename,
    reserve_sku_pool,
    resolve_category_sku_code,
    resolve_sku_prefix,
    set_pool_mode,
    soft_delete_item,
    transfer_draft_to_account,
)


def _alembic_cfg(db_url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option(
        "script_location",
        str(PROJECT_ROOT / "backend" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


@pytest.fixture()
async def db_env(
    tmp_path: Path,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path]]:
    """Provision an isolated Alembic-migrated file-backed SQLite WAL database."""
    db_file = tmp_path / "step_2_3" / "app.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    command.upgrade(_alembic_cfg(db_url), "head")

    engine = create_db_engine(db_url)
    factory = create_session_factory(engine)
    try:
        yield engine, factory, db_file
    finally:
        await engine.dispose()


async def _seed_accounts_and_profiles(
    session: AsyncSession,
) -> tuple[User, OzonAccount, OzonAccount, dict[str, CategoryProfile]]:
    """Seed employee, 2 Ozon accounts (`TS` test + `MN` second shop with override), and 5 categories."""
    user = User(name="Анна", role="manager")
    ts_account = OzonAccount(
        code="TS",
        name="Тестовый кабинет",
        color_hex="#2563EB",
        is_test=True,
        client_id_env="OZON_TEST_CLIENT_ID",
        api_key_env="OZON_TEST_API_KEY",
        vat_rate="0",
        auto_action_enabled="DISABLED",
        old_price_enabled=True,
        old_price_markup_pct=25,
    )
    mn_account = OzonAccount(
        code="MN",
        name="Основной магазин",
        color_hex="#16A34A",
        is_test=False,
        client_id_env="OZON_MAIN_CLIENT_ID",
        api_key_env="OZON_MAIN_API_KEY",
        vat_rate="0",
        auto_action_enabled="DISABLED",
        old_price_enabled=True,
        old_price_markup_pct=40,
        profile_overrides_json={
            "CS": {"sku_code": "MC"},
        },
    )
    profiles = {
        "BK": CategoryProfile(
            category_code="BK",
            sku_code="BK",
            display_name="Книги",
            ozon_category_id=200001485,
            ozon_type_id=971445087,
        ),
        "MG": CategoryProfile(
            category_code="MG",
            sku_code="MG",
            display_name="Журналы",
            ozon_category_id=200001485,
            ozon_type_id=971445088,
        ),
        "VN": CategoryProfile(
            category_code="VN",
            sku_code="VN",
            display_name="Винил",
            ozon_category_id=46590429,
            ozon_type_id=971888493,
        ),
        "CS": CategoryProfile(
            category_code="CS",
            sku_code="CS",
            display_name="Аудиокассеты",
            ozon_category_id=46590429,
            ozon_type_id=392547272,
        ),
        "CD": CategoryProfile(
            category_code="CD",
            sku_code="CD",
            display_name="Диски",
            ozon_category_id=46590429,
            ozon_type_id=392547272,
        ),
    }
    session.add_all([user, ts_account, mn_account, *profiles.values()])
    await session.commit()
    return user, ts_account, mn_account, profiles


# ============================================================================
# 1. Prefix Resolution, Formatting, Bounds & Duplicate Category Prefix Guard
# ============================================================================


async def test_prefix_resolution_overrides_cyrillic_bounds_and_duplicate_prefix_guard(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Verify `profile_overrides_json -> sku_code` fallback, Cyrillic letters, 5-digit bounds, and collision guard."""
    _, factory, _ = db_env

    async with factory() as session:
        _, ts_acc, mn_acc, profiles = await _seed_accounts_and_profiles(session)

        # Fallback to `category_profiles.sku_code` when no override exists
        assert resolve_category_sku_code(ts_acc, profiles["CS"]) == "CS"
        assert resolve_sku_prefix(ts_acc, profiles["BK"]) == ("TS", "BK", "TSBK")

        # Per-account override `CS -> MC` in `mn_acc.profile_overrides_json`
        assert resolve_category_sku_code(mn_acc, profiles["CS"]) == "MC"
        assert resolve_sku_prefix(mn_acc, profiles["CS"]) == ("MN", "MC", "MNMC")

        # Cyrillic 2-letter shop + 1-letter category code (`ДК` + `К` -> `ДКК00007`)
        cyr_acc = OzonAccount(
            code="дк",
            name="Дом книги",
            client_id_env="OZON_OWNER1_CLIENT_ID",
            api_key_env="OZON_OWNER1_API_KEY",
            profile_overrides_json={"BK": {"sku_code": "к"}},
        )
        assert resolve_sku_prefix(cyr_acc, profiles["BK"]) == ("ДК", "К", "ДКК")
        assert format_offer_id("дк", "к", 7) == "ДКК00007"

        # 5-digit bounds `1..99999`
        assert format_offer_id("TS", "BK", 1) == "TSBK00001"
        assert format_offer_id("TS", "BK", MAX_SKU_NUMBER) == "TSBK99999"
        for bad_num in (0, -1, MAX_SKU_NUMBER + 1, True):
            with pytest.raises(SkuNumberOutOfBoundsError):
                format_offer_id("TS", "BK", bad_num)  # type: ignore[arg-type]

        for bad_shop in ("", "T", "TSX", "T1", "12"):
            with pytest.raises(InvalidSkuPrefixError):
                format_offer_id(bad_shop, "BK", 1)
        for bad_cat in ("", "BKM", "1", "B2"):
            with pytest.raises(InvalidSkuPrefixError):
                format_offer_id("TS", bad_cat, 1)

        # Standard SKU parser distinguishes valid shop+category SKUs from legacy archive SKUs
        assert parse_standard_offer_id("TSBK00042", ts_acc, profiles["BK"]) == 42
        assert is_standard_offer_id("TSBK00042", ts_acc, profiles["BK"]) is True
        assert is_standard_offer_id("MNMC00105", mn_acc, profiles["CS"]) is True
        for non_standard in (
            None,
            "",
            "DP-B-00001-30",
            "TSBK42",
            "TSBK00000",
            "TSBK00042R",
            "TSMG00042",
            "MNBK00042",
            "TSCS00105",
        ):
            target_acc = mn_acc if non_standard == "TSCS00105" else ts_acc
            target_prof = profiles["CS"] if non_standard == "TSCS00105" else profiles["BK"]
            assert is_standard_offer_id(non_standard, target_acc, target_prof) is False

        # Misconfiguring `profile_overrides_json` so `CS` collides with `BK` in the same cabinet is blocked
        mn_acc.profile_overrides_json = {"CS": {"sku_code": "BK"}}
        await session.commit()

        with pytest.raises(InvalidSkuPrefixError, match="Duplicate category SKU prefix 'BK'"):
            await reserve_sku_pool(
                session,
                account_id=mn_acc.id,
                category_code="CS",
                start_number=1,
                count=5,
            )


# ============================================================================
# 2. Excel Pool Lifecycle, Carry-Over Remainder, Hard Boundary Stop & v3 Mode
# ============================================================================


async def test_pool_lifecycle_remainder_carryover_hard_boundary_stop_and_v3_toggle(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Test full Excel pool lifecycle: unconfigured stop, carry-over without holes, boundary stop, jump, v3."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, _ = await _seed_accounts_and_profiles(session)

        # Unknown account / category errors
        with pytest.raises(SkuAccountNotFoundError):
            await get_sku_pool_state(session, account_id=9999, category_code="BK")
        with pytest.raises(SkuCategoryNotFoundError):
            await get_sku_pool_state(session, account_id=ts_acc.id, category_code="NOPE")

        # 1. Pool mode is enabled by default, so allocating before reserving a pool is blocked
        initial_state = await get_sku_pool_state(
            session,
            account_id=ts_acc.id,
            category_code="BK",
        )
        assert initial_state.pool_mode_enabled is True
        assert initial_state.remaining_count == 0
        assert initial_state.next_number is None

        with pytest.raises(SkuPoolNotConfiguredError):
            await allocate_next_sku(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                user_id=user.id,
            )

        # 2. Reserve initial Shift 1 pool `101..105` (5 numbers)
        p1 = await reserve_sku_pool(
            session,
            account_id=ts_acc.id,
            category_code="BK",
            start_number=101,
            count=5,
        )
        assert (p1.pool_start, p1.pool_end) == (101, 105)
        assert p1.remaining_count == 5
        assert p1.next_number == 101
        assert (p1.remainder_start_offer_id, p1.remainder_end_offer_id) == (
            "TSBK00101",
            "TSBK00105",
        )

        # Issue 3 SKUs (`101, 102, 103`) -> 2 remain (`104..105`)
        issued_shift_1 = [
            await allocate_next_sku(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                user_id=user.id,
            )
            for _ in range(3)
        ]
        assert [r.offer_id for r in issued_shift_1] == [
            "TSBK00101",
            "TSBK00102",
            "TSBK00103",
        ]
        assert issued_shift_1[-1].pool_remaining == 2

        # 3. Attempting a non-contiguous jump (`151..160`) while remainder `104..105` exists is blocked!
        with pytest.raises(SkuPoolRemainderExistsError) as rem_exc:
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                start_number=151,
                count=10,
            )
        assert rem_exc.value.remainder_start_offer_id == "TSBK00104"
        assert rem_exc.value.remainder_end_offer_id == "TSBK00105"
        assert rem_exc.value.remainder_count == 2

        # 4. Quick button `+3` (`start_number=None, count=3`) carries over `104..105` + adds `106..108`!
        p2 = await reserve_sku_pool(
            session,
            account_id=ts_acc.id,
            category_code="BK",
            count=3,
        )
        assert (p2.pool_start, p2.pool_end) == (104, 108)
        assert p2.carried_over_count == 2
        assert p2.newly_added_count == 3
        assert p2.remaining_count == 5
        assert p2.next_number == 104

        # Spend all 5 (`104..108`) without any holes!
        issued_shift_2 = [
            await allocate_next_sku(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                user_id=user.id,
            )
            for _ in range(5)
        ]
        assert [r.offer_id for r in issued_shift_2] == [
            "TSBK00104",
            "TSBK00105",
            "TSBK00106",
            "TSBK00107",
            "TSBK00108",
        ]
        assert issued_shift_2[-1].pool_remaining == 0

        # 5. Hard boundary stop at `108`!
        with pytest.raises(SkuPoolExhaustedError) as exh_exc:
            await allocate_next_sku(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                user_id=user.id,
            )
        assert exh_exc.value.pool_end == 108
        assert exh_exc.value.last_number == 108

        # 6. Now that remainder is 0, jumping over colleagues' Excel range (`109..150`) to `151..152` succeeds!
        p3 = await reserve_sku_pool(
            session,
            account_id=ts_acc.id,
            category_code="BK",
            start_number=151,
            count=2,
        )
        assert (p3.pool_start, p3.pool_end) == (151, 152)
        assert p3.carried_over_count == 0
        assert p3.newly_added_count == 2

        r151 = await allocate_next_sku(session, account_id=ts_acc.id, category_code="BK")
        r152 = await allocate_next_sku(session, account_id=ts_acc.id, category_code="BK")
        assert (r151.offer_id, r152.offer_id) == ("TSBK00151", "TSBK00152")

        # 7. Monotonic invariant (#3): rewinding `start_number <= last_number` (`152`) is strictly forbidden
        with pytest.raises(SkuPoolInvalidBoundsError):
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                start_number=130,
                count=5,
            )

        # 8. Toggle v3 mode (`pool_mode_enabled=False`) -> continues monotonically at `153`, `154` without upper stop
        with pytest.raises(SkuPoolInvalidBoundsError):
            await set_pool_mode(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                enabled=False,
                initial_last_number=100,
            )
        v3_state = await set_pool_mode(
            session,
            account_id=ts_acc.id,
            category_code="BK",
            enabled=False,
        )
        assert v3_state.pool_mode_enabled is False
        assert v3_state.next_number == 153
        assert v3_state.remaining_count is None

        r153 = await allocate_next_sku(session, account_id=ts_acc.id, category_code="BK")
        assert r153.offer_id == "TSBK00153"
        assert r153.pool_remaining is None


# ============================================================================
# 3. Local Occupancy Checks Across All 4 Tables + Prefix-Rename Number Guard
# ============================================================================


async def test_occupancy_check_across_all_4_local_tables_and_prefix_rename_number_guard(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Every one of the 4 local tables (`ozon_listings`, `sku_allocations`, `sku_history`, `work_log`) blocks reuse."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, profiles = await _seed_accounts_and_profiles(session)

        # Table 1a: `ozon_listings.offer_id` on a soft-deleted card in Trash (MUST still block reuse!)
        trashed_item = Item(
            category_code="BK",
            title="Удалённый черновик",
            deleted_at=datetime.now(UTC),
            created_by=user.id,
        )
        # Table 1b: `ozon_listings.pending_offer_id` on an archive card being restored
        restoring_item = Item(
            category_code="BK",
            title="Архивная в процессе переименования",
            created_by=user.id,
        )
        session.add_all([trashed_item, restoring_item])
        await session.flush()

        session.add_all(
            [
                OzonListing(
                    item_id=trashed_item.id,
                    account_id=ts_acc.id,
                    offer_id="TSBK00201",
                    ozon_status="draft",
                ),
                OzonListing(
                    item_id=restoring_item.id,
                    account_id=ts_acc.id,
                    ozon_product_id=4876339819,
                    offer_id="LEGACY-OLD-1",
                    pending_offer_id="TSBK00202",
                    ozon_status="active",
                ),
                # Table 2: `sku_allocations` (burned orphan SKU where item was detached)
                SkuAllocation(
                    account_id=ts_acc.id,
                    category_code="BK",
                    offer_id="TSBK00203",
                    number=203,
                    item_id=None,
                    user_id=user.id,
                    allocation_reason="new",
                ),
                # Table 3: `sku_history` (`old_offer_id` and `new_offer_id`)
                SkuHistory(
                    item_id=restoring_item.id,
                    account_id=ts_acc.id,
                    old_offer_id="TSBK00204",
                    new_offer_id="TSBK00205",
                ),
                # Table 4: `work_log` (`offer_id`)
                WorkLog(
                    user_id=user.id,
                    item_id=None,
                    account_id=ts_acc.id,
                    operation_type="create",
                    offer_id="TSBK00206",
                ),
            ]
        )
        await session.commit()

        candidates = [f"TSBK{n:05d}" for n in range(200, 208)]
        report = await check_sku_availability(
            session,
            account_id=ts_acc.id,
            offer_ids=candidates,
            category_code="BK",
        )
        assert report.checked_count == 8
        assert report.is_free is False

        sources_by_offer = {c.offer_id: c.source for c in report.conflicts}
        assert sources_by_offer == {
            "TSBK00201": "ozon_listings.offer_id",
            "TSBK00202": "ozon_listings.pending_offer_id",
            "TSBK00203": "sku_allocations",
            "TSBK00204": "sku_history.old_offer_id",
            "TSBK00205": "sku_history.new_offer_id",
            "TSBK00206": "work_log",
        }

        # Attempting to reserve `200..207` in `ts_acc` fails with `SkuConflictError` listing all 6 collisions
        with pytest.raises(SkuConflictError) as exc_info:
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                start_number=200,
                count=8,
            )
        assert len(exc_info.value.conflicts) == 6

        # Isolation check: those `TS` records do NOT block `mn_acc` from reserving `200..207` (`MNBK00200..207`)!
        mn_pool = await reserve_sku_pool(
            session,
            account_id=mn_acc.id,
            category_code="BK",
            start_number=200,
            count=8,
        )
        assert (mn_pool.pool_start, mn_pool.pool_end) == (200, 207)

        # Prefix-edit number guard: `TS` had `CS` number 12 allocated as `TSCS00012`,
        # then admin changed `CS.sku_code` to `MC`. Reserving `10..15` (`TSMC00010..15`) catches `number=12`!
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

        with pytest.raises(SkuConflictError) as num_exc:
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="CS",
                start_number=10,
                count=6,
            )
        assert [c.offer_id for c in num_exc.value.conflicts] == ["TSMC00012"]
        assert num_exc.value.conflicts[0].number == 12


# ============================================================================
# 4. RemoteSkuChecker, Real Ozon Fixture & Short DB Transaction Invariant (#10)
# ============================================================================


async def test_remote_sku_checker_real_ozon_fixture_batch_chunking_and_zero_open_db_tx(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Verify `parse_ozon_info_list_matches` on real Ozon JSON fixture, batch chunking <=1000, and Invariant #10."""
    _, factory, _ = db_env

    # 1. Parse real anonymized Ozon fixture `docs/ozon-samples/03_offer_id_check.json`
    fixture_path = PROJECT_ROOT / "docs" / "ozon-samples" / "03_offer_id_check.json"
    fixture_data = json.loads(fixture_path.read_text(encoding="utf-8"))
    info_list_resp = fixture_data["checks"]["v3_info_list_by_offer_id"]["response"]

    parsed_matches = parse_ozon_info_list_matches(info_list_resp)
    by_offer = {m.offer_id: m for m in parsed_matches}
    assert set(by_offer) == {
        "DP-B-00001",
        "DP-B-00001-30",
        "TEST-BOOK-002",
        "TSBK99002",
    }
    assert by_offer["DP-B-00001"].is_archived is False
    assert by_offer["DP-B-00001-30"].is_archived is True
    assert by_offer["DP-B-00001-30"].ozon_product_id == 4876339819
    # Freshly archived `sku=0` card is also captured by `/v3/product/info/list`!
    assert by_offer["TSBK99002"].is_archived is True
    assert by_offer["TSBK99002"].ozon_product_id == 7260026149

    async with factory() as session:
        _, ts_acc, _, _ = await _seed_accounts_and_profiles(session)

        observed_batches: list[int] = []
        tx_states_during_http: list[bool] = []

        class FixtureBackedRemoteChecker:
            async def find_existing_offer_ids(
                self,
                *,
                account: OzonAccount,
                offer_ids: Sequence[str],
            ) -> list[RemoteSkuMatch]:
                # Invariant #10: SQLite transaction MUST NOT be open while waiting for Ozon HTTP!
                tx_states_during_http.append(session.in_transaction())
                # Invariants #1 & #2: detached `account` holds env names, never raw keys, on test cabinet
                assert account.is_test is True
                assert account.client_id_env == "OZON_TEST_CLIENT_ID"
                assert account.api_key_env == "OZON_TEST_API_KEY"
                assert len(offer_ids) <= OZON_INFO_LIST_BATCH_LIMIT
                observed_batches.append(len(offer_ids))

                requested = {o.upper() for o in offer_ids}
                return [m for m in parsed_matches if m.offer_id.upper() in requested]

        checker = FixtureBackedRemoteChecker()
        assert isinstance(checker, RemoteSkuChecker)

        # 2. Range `99001..99005` hits `TSBK99002` (archived on Ozon) -> rejected!
        with pytest.raises(SkuConflictError) as remote_exc:
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="BK",
                start_number=99001,
                count=5,
                remote_checker=checker,
            )
        assert len(remote_exc.value.conflicts) == 1
        c0 = remote_exc.value.conflicts[0]
        assert c0.offer_id == "TSBK99002"
        assert c0.source == "ozon_remote"
        assert c0.is_archived is True
        assert c0.ozon_product_id == 7260026149
        assert tx_states_during_http == [False]

        # 3. Large reservation of `1250` numbers chunks cleanly into `[1000, 250]` with 0 open DB tx
        observed_batches.clear()
        tx_states_during_http.clear()
        big_pool = await reserve_sku_pool(
            session,
            account_id=ts_acc.id,
            category_code="BK",
            start_number=1,
            count=1250,
            remote_checker=checker,
        )
        assert (big_pool.pool_start, big_pool.pool_end) == (1, 1250)
        assert observed_batches == [1000, 250]
        assert tx_states_during_http == [False, False]

        # 4. Calling `RemoteSkuChecker` while `session` has uncommitted dirty writes is strictly forbidden (#10)
        session.add(Item(category_code="BK", title="Грязная транзакция"))
        with pytest.raises(SkuInvalidStateError, match="uncommitted writes"):
            await check_sku_availability(
                session,
                account_id=ts_acc.id,
                offer_ids=["TSBK02000"],
                remote_checker=checker,
            )
        await session.rollback()


# ============================================================================
# 5. Parallel Concurrent SKU Issuance & Pool Boundary Race + PG `FOR UPDATE`
# ============================================================================


async def test_parallel_concurrent_sku_allocation_pool_boundary_race_and_pg_for_update(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """20 concurrent tasks racing for a 12-item pool produce 12 unique SKUs + 8 clean exhaustion errors."""
    _, factory, _ = db_env

    async with factory() as setup_session:
        user, ts_acc, mn_acc, _ = await _seed_accounts_and_profiles(setup_session)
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


# ============================================================================
# 6. Draft SKU Assignment Idempotency & Cross-Cabinet Transfer Edge Case
# ============================================================================


async def test_assign_sku_idempotency_and_draft_transfer_across_cabinets_burns_old_sku(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Transferring a draft that already received a SKU never recycles the old number and recalculates old_price."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, _ = await _seed_accounts_and_profiles(session)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=1, count=10)
        await reserve_sku_pool(session, account_id=mn_acc.id, category_code="BK", start_number=51, count=10)

        # Create draft book in `TS` (price=504, 25% markup -> old_price=630)
        draft = Item(
            category_code="BK",
            title="Братья Карамазовы",
            price=504,
            old_price=630,
            created_by=user.id,
        )
        session.add(draft)
        await session.flush()
        session.add(OzonListing(item_id=draft.id, account_id=ts_acc.id, ozon_status="draft"))
        await session.commit()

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


# ============================================================================
# 7. Two-Phase `pending_offer_id -> sku_history` Rename, Idempotency & Abort
# ============================================================================


async def test_two_phase_pending_offer_id_to_sku_history_idempotency_search_and_abort(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Verify two-phase archive SKU rename (`pending_offer_id -> sku_history`), standard SKU keep, and abort."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, _ = await _seed_accounts_and_profiles(session)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=201, count=5)

        # Card A: Archive card whose SKU (`TSBK00012`) ALREADY matches shop standard -> `needs_rename=False`
        std_card = Item(category_code="BK", title="Уже стандартный артикул", created_by=user.id)
        # Card B: Archive card with legacy Excel SKU (`DP-B-00001-30`) -> two-phase rename
        leg_card = Item(category_code="BK", title="Superполиглот", created_by=user.id)
        # Card C: Ancient archive card where Ozon rejects `/v1/product/update/offer-id` -> abort
        anc_card = Item(category_code="BK", title="Древняя категория 2019", created_by=user.id)
        session.add_all([std_card, leg_card, anc_card])
        await session.flush()

        session.add_all(
            [
                OzonListing(
                    item_id=std_card.id,
                    account_id=ts_acc.id,
                    ozon_product_id=1001,
                    offer_id="TSBK00012",
                    ozon_status="archived",
                ),
                OzonListing(
                    item_id=leg_card.id,
                    account_id=ts_acc.id,
                    ozon_product_id=4876339819,
                    offer_id="DP-B-00001-30",
                    ozon_status="archived",
                ),
                OzonListing(
                    item_id=anc_card.id,
                    account_id=ts_acc.id,
                    ozon_product_id=1003,
                    offer_id="ANCIENT-99",
                    ozon_status="archived",
                ),
            ]
        )
        await session.commit()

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


# ============================================================================
# 8. Copyable Shift Summary for Excel («Сводка смены») & Timezone Boundaries
# ============================================================================


async def test_realistic_shift_summary_for_excel_with_gaps_transfers_trash_renames_and_timezone(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Verify real-world Shift Summary formatting: Moscow midnight, disjoint runs, burned transfers, renames, kept SKUs."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, profiles = await _seed_accounts_and_profiles(session)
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
            it = Item(category_code="BK", title=f"Книга смены #{idx}", price=504, created_by=user.id)
            session.add(it)
            await session.flush()
            session.add(
                OzonListing(
                    item_id=it.id,
                    account_id=ts_acc.id,
                    ozon_product_id=(4876339819 if idx == 5 else None),
                    offer_id=("DP-B-00001-30" if idx == 5 else None),
                    ozon_status=("archived" if idx == 5 else "draft"),
                )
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
            it = Item(category_code="BK", title=f"Вечерняя книга #{aft_idx}", created_by=user.id)
            session.add(it)
            await session.flush()
            session.add(OzonListing(item_id=it.id, account_id=ts_acc.id, ozon_status="draft"))
            await session.commit()
            await assign_sku_to_listing(session, item_id=it.id, user_id=user.id)

        # 2. Category `CS` (`TSMC`): pool `1..5`, 1 cassette issued (`TSMC00001`), 4 remaining (`TSMC00002..05`)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="CS", start_number=1, count=5)
        cassette = Item(category_code="CS", title="Кино — Группа крови", created_by=user.id)
        session.add(cassette)
        await session.flush()
        session.add(OzonListing(item_id=cassette.id, account_id=ts_acc.id, ozon_status="draft"))
        await session.commit()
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


# ============================================================================
# 9. `/boost` QA Hardening Regression Tests (Flushed Rollbacks, Identity Map,
#    Cyrillic SQLite UPPER/NFD, Draft Category Change & Round-Trip Transfers)
# ============================================================================


async def test_flushed_uncommitted_writes_never_leak_or_commit_on_error_or_before_http(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Flushed-but-uncommitted writes are never committed on error or before RemoteSkuChecker HTTP (#10)."""
    _, factory, _ = db_env

    class EmptyRemoteChecker:
        async def find_existing_offer_ids(
            self,
            *,
            account: OzonAccount,
            offer_ids: Sequence[str],
        ) -> list[str]:
            return []

    checker = EmptyRemoteChecker()

    async with factory() as session:
        user, ts_acc, _, _ = await _seed_accounts_and_profiles(session)
        ts_id = ts_acc.id

        # 1. Item without listing when no pool is reserved -> `assign_sku_to_listing` fails and
        #    MUST NOT persist an orphaned `OzonListing` row!
        bare_item = Item(category_code="BK", title="Без листинга", created_by=user.id)
        session.add(bare_item)
        await session.commit()
        bare_id = bare_item.id

        with pytest.raises(SkuPoolNotConfiguredError):
            await assign_sku_to_listing(session, item_id=bare_id, account_id=ts_id)

        listings_count = await session.scalar(
            sa.select(sa.func.count()).select_from(OzonListing).where(OzonListing.item_id == bare_id)
        )
        assert listings_count == 0

        # 2. Flushed uncommitted write (`await session.flush()`) MUST block `RemoteSkuChecker` and
        #    MUST NOT be silently committed!
        ghost_item = Item(category_code="BK", title="Ghost uncommitted flush")
        session.add(ghost_item)
        await session.flush()
        ghost_id = ghost_item.id

        with pytest.raises(SkuInvalidStateError, match="uncommitted"):
            await check_sku_availability(
                session,
                account_id=ts_id,
                offer_ids=["TSBK00001"],
                remote_checker=checker,
            )
        await session.rollback()

    async with factory() as verify_session:
        assert await verify_session.get(Item, ghost_id) is None


async def test_concurrent_counter_advance_during_remote_sku_checker_http_refreshes_identity_map(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Phase 3 of `reserve_sku_pool` refreshes `expire_on_commit=False` identity map after Phase 2 HTTP."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, _ = await _seed_accounts_and_profiles(session)
        ts_id, user_id = ts_acc.id, user.id
        await reserve_sku_pool(session, account_id=ts_id, category_code="BK", start_number=101, count=5)
        # Allocate `101..103` (`last_number = 103`, remainder `104..105`)
        for _ in range(3):
            await allocate_next_sku(session, account_id=ts_id, category_code="BK", user_id=user_id)

        class ConcurrentAllocatingRemoteChecker:
            async def find_existing_offer_ids(
                self,
                *,
                account: OzonAccount,
                offer_ids: Sequence[str],
            ) -> list[str]:
                # Simulate another request finishing `104` and `105` while Ozon HTTP is in flight!
                async with factory() as concurrent_sess:
                    await allocate_next_sku(concurrent_sess, account_id=ts_id, category_code="BK", user_id=user_id)
                    await allocate_next_sku(concurrent_sess, account_id=ts_id, category_code="BK", user_id=user_id)
                return []

        # Attempt `allow_discard_remainder=True` jump to `start_number=105` (which was > `103` in Phase 1,
        # but became `<= 105` during Phase 2 HTTP!). Phase 3 MUST reload `last_number=105` and reject rewind!
        with pytest.raises(SkuPoolInvalidBoundsError, match="cannot be <= last_number"):
            await reserve_sku_pool(
                session,
                account_id=ts_id,
                category_code="BK",
                start_number=105,
                count=5,
                allow_discard_remainder=True,
                remote_checker=ConcurrentAllocatingRemoteChecker(),
            )


async def test_cyrillic_lowercase_mixed_case_and_macos_nfd_sku_occupancy_on_sqlite(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """SQLite Unicode `upper`/`lower` hooks and `NFC` normalization catch lowercase Cyrillic & NFD collisions."""
    _, factory, _ = db_env

    async with factory() as session:
        user, _, _, profiles = await _seed_accounts_and_profiles(session)
        # macOS NFD decomposed Cyrillic `'дй'` (`'д'` + `'и\u0306'`) and `'ё'` (`'е\u0308'`)
        nfd_shop = unicodedata.normalize("NFD", "дй")
        nfd_cat = unicodedata.normalize("NFD", "ё")
        assert format_offer_id(nfd_shop, nfd_cat, 7) == "ДЙЁ00007"

        cyr_acc = OzonAccount(
            code="дй",
            name="Дом Йоги и Книг",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
            profile_overrides_json={"BK": {"sku_code": nfd_cat}},
        )
        session.add(cyr_acc)
        await session.commit()

        assert resolve_sku_prefix(cyr_acc, profiles["BK"]) == ("ДЙ", "Ё", "ДЙЁ")
        assert parse_standard_offer_id(unicodedata.normalize("NFD", "ДЙЁ00007"), cyr_acc, profiles["BK"]) == 7

        # Seed macOS NFD lowercase Cyrillic `'дйё00007'` in `work_log`
        session.add(
            WorkLog(
                user_id=user.id,
                item_id=None,
                account_id=cyr_acc.id,
                operation_type="create",
                offer_id=unicodedata.normalize("NFD", "дйё00007"),
            )
        )
        await session.commit()

        report = await check_sku_availability(
            session,
            account_id=cyr_acc.id,
            offer_ids=["ДЙЁ00007"],
            category_code="BK",
        )
        assert report.is_free is False
        assert report.conflicts[0].source == "work_log"

        with pytest.raises(SkuConflictError):
            await reserve_sku_pool(
                session,
                account_id=cyr_acc.id,
                category_code="BK",
                start_number=5,
                count=5,
            )


async def test_single_cabinet_rule_draft_category_change_and_roundtrip_transfer_soft_validation(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Verify MVP 1-item-1-cabinet rule, pre-upload draft category switch SKU burn, and transfer soft-rule reset."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, profiles = await _seed_accounts_and_profiles(session)
        profiles["BK"].price_min = 150
        profiles["BK"].price_must_end_with = "4"
        # `MN` requires higher `price_min=500` for `BK` via `profile_overrides_json`
        mn_acc.profile_overrides_json = {"BK": {"price_min": 500}}
        await session.commit()

        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="BK", start_number=1, count=5)
        await reserve_sku_pool(session, account_id=ts_acc.id, category_code="MG", start_number=1, count=5)
        await reserve_sku_pool(session, account_id=mn_acc.id, category_code="BK", start_number=1, count=5)

        draft = Item(category_code="BK", title="Редкий альманах", created_by=user.id)
        session.add(draft)
        await session.flush()
        session.add(OzonListing(item_id=draft.id, account_id=ts_acc.id, ozon_status="draft"))
        await session.commit()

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


async def test_availability_number_derivation_v3_initial_number_and_rename_summary_hardening(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Verify `check_sku_availability` number derivation, `set_pool_mode` floor, draft rename block, and trashed pending SKU."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, profiles = await _seed_accounts_and_profiles(session)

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
        local_draft = Item(category_code="BK", title="Локальный черновик", created_by=user.id)
        session.add(local_draft)
        await session.flush()
        session.add(
            OzonListing(
                item_id=local_draft.id,
                account_id=ts_acc.id,
                ozon_product_id=None,
                offer_id="OLD-DRAFT-1",
                ozon_status="draft",
            )
        )
        # Archive card that stages Phase-1 `pending_offer_id` and is then soft-deleted to Trash
        arch_trashed = Item(category_code="BK", title="Архив удалён после Фазы 1", created_by=user.id)
        # Archive card with case/whitespace-varied `expected_new_offer_id`
        arch_case = Item(category_code="BK", title="Архив регистр", created_by=user.id)
        session.add_all([arch_trashed, arch_case])
        await session.flush()
        session.add_all(
            [
                OzonListing(
                    item_id=arch_trashed.id,
                    account_id=ts_acc.id,
                    ozon_product_id=777001,
                    offer_id="OLD-ARCH-1",
                    ozon_status="archived",
                ),
                OzonListing(
                    item_id=arch_case.id,
                    account_id=ts_acc.id,
                    ozon_product_id=777002,
                    offer_id="OLD-ARCH-2",
                    ozon_status="archived",
                ),
            ]
        )
        await session.commit()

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


