"""Tests for SKU prefix resolution, formatting bounds, duplicate prefix guard, and Excel pool lifecycle."""

from __future__ import annotations

import pytest

from backend.db import OzonAccount
from backend.services import (
    MAX_SKU_NUMBER,
    InvalidSkuPrefixError,
    SkuAccountNotFoundError,
    SkuCategoryNotFoundError,
    SkuNumberOutOfBoundsError,
    SkuPoolExhaustedError,
    SkuPoolInvalidBoundsError,
    SkuPoolNotConfiguredError,
    SkuPoolRemainderExistsError,
    allocate_next_sku,
    format_offer_id,
    get_sku_pool_state,
    is_standard_offer_id,
    parse_standard_offer_id,
    reserve_sku_pool,
    resolve_category_sku_code,
    resolve_sku_prefix,
    set_pool_mode,
)
from backend.tests.factories import DbEnv, seed_accounts_and_profiles


async def test_prefix_resolution_overrides_cyrillic_bounds_and_duplicate_prefix_guard(
    db_env: DbEnv,
) -> None:
    """Verify `profile_overrides_json -> sku_code` fallback, Cyrillic letters, variable-width numbering, and collision guard."""
    _, factory, _ = db_env

    async with factory() as session:
        _, ts_acc, mn_acc, profiles = await seed_accounts_and_profiles(session)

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

        assert format_offer_id("TS", "BK", 1) == "TSBK00001"
        assert format_offer_id("TS", "BK", 99_999) == "TSBK99999"
        assert format_offer_id("SHOP", "BOOKS", 100_000) == "SHOPBOOKS100000"
        assert format_offer_id("T", "BK", MAX_SKU_NUMBER) == f"TBK{MAX_SKU_NUMBER}"
        with pytest.raises(InvalidSkuPrefixError):
            format_offer_id("A" * 39, "BK", 1)
        for bad_num in (0, -1, MAX_SKU_NUMBER + 1, True):
            with pytest.raises(SkuNumberOutOfBoundsError):
                format_offer_id("TS", "BK", bad_num)  # type: ignore[arg-type]

        for bad_shop in ("", "T1", "12"):
            with pytest.raises(InvalidSkuPrefixError):
                format_offer_id(bad_shop, "BK", 1)
        for bad_cat in ("", "1", "B2"):
            with pytest.raises(InvalidSkuPrefixError):
                format_offer_id("TS", bad_cat, 1)

        # Standard SKU parser distinguishes valid shop+category SKUs from legacy archive SKUs
        assert parse_standard_offer_id("TSBK00042", ts_acc, profiles["BK"]) == 42
        assert parse_standard_offer_id("TSBK100000", ts_acc, profiles["BK"]) == 100_000
        assert is_standard_offer_id("TSBK00042", ts_acc, profiles["BK"]) is True
        assert is_standard_offer_id("MNMC00105", mn_acc, profiles["CS"]) is True
        for non_standard in (
            None,
            "",
            "DP-B-00001-30",
            "TSBK42",
            "TSBK00000",
            "TSBK00042R",
            "TSBK000042",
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


async def test_pool_lifecycle_remainder_carryover_hard_boundary_stop_and_v3_toggle(
    db_env: DbEnv,
) -> None:
    """Test full Excel pool lifecycle: unconfigured stop, carry-over without holes, boundary stop, jump, v3."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, _ = await seed_accounts_and_profiles(session)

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

