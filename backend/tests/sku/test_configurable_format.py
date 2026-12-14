"""Generation, recognition and occupancy of configured SKU formats."""

from itertools import product

import pytest

from backend.db.models import CategoryProfile, OzonAccount
from backend.services.sku import (
    allocate_next_sku,
    check_sku_availability,
    format_offer_id,
    parse_standard_offer_id,
    reserve_sku_pool,
)
from backend.services.sku.errors import InvalidSkuPrefixError, SkuConflictError
from backend.services.sku.types import MAX_SKU_NUMBER, RemoteSkuMatch
from backend.tests.factories import seed_accounts_and_profiles

SEPARATOR_PAIRS = tuple(product(("", "-", "_"), repeat=2))


@pytest.mark.parametrize(("shop_separator", "number_separator"), SEPARATOR_PAIRS)
def test_generate_and_recognize_all_separator_pairs(shop_separator, number_separator):
    account = OzonAccount(code="TS", profile_overrides_json={"CS": {
        "sku_code": "MC",
        "sku_shop_separator": shop_separator,
        "sku_number_separator": number_separator,
    }})
    profile = CategoryProfile(category_code="CS", sku_code="CS")
    prefix = f"TS{shop_separator}MC{number_separator}"
    for number, digits in [(42, "00042"), (99_999, "99999"), (100_000, "100000")]:
        offer = format_offer_id("TS", "MC", number, shop_separator=shop_separator, number_separator=number_separator)
        assert offer == f"{prefix}{digits}"
        assert parse_standard_offer_id(offer, account, profile) == number
    assert parse_standard_offer_id(f"{prefix}000042", account, profile) is None
    assert parse_standard_offer_id(f"{prefix}00000", account, profile) is None
    assert parse_standard_offer_id(f"{prefix}.00042", account, profile) is None
    assert parse_standard_offer_id(f"TS{shop_separator}BK{number_separator}00042", account, profile) is None


@pytest.mark.parametrize(("shop_separator", "number_separator"), SEPARATOR_PAIRS)
def test_maximum_length_includes_separators_and_ten_digit_number(shop_separator, number_separator):
    code = "C" * (38 - len(shop_separator) - len(number_separator))
    options = {"shop_separator": shop_separator, "number_separator": number_separator}
    assert len(format_offer_id("TS", code, MAX_SKU_NUMBER, **options)) == 50
    with pytest.raises(InvalidSkuPrefixError):
        format_offer_id("TS", code + "C", 1, **options)


async def test_remote_pool_conflict_preserves_mixed_offer_and_number(db_env):
    _, factory, _ = db_env
    async with factory() as session:
        _, account, _, _ = await seed_accounts_and_profiles(session)
        account.profile_overrides_json = {"CS": {
            "sku_code": "MC", "sku_shop_separator": "-", "sku_number_separator": "_",
        }}
        await session.commit()

        class Checker:
            async def find_existing_offer_ids(self, *, account, offer_ids):
                assert account.is_test
                assert not session.in_transaction()
                assert offer_ids == ["TS-MC_99999", "TS-MC_100000"]
                return [RemoteSkuMatch("TS-MC_100000", is_archived=True)]

        with pytest.raises(SkuConflictError) as caught:
            await reserve_sku_pool(
                session, account_id=account.id, category_code="CS", start_number=99_999, count=2,
                remote_checker=Checker(),
            )
        assert [(c.offer_id, c.number) for c in caught.value.conflicts] == [("TS-MC_100000", 100_000)]

        report = await check_sku_availability(
            session, account_id=account.id, category_code="CS",
            offer_ids=["TS-MC_99999", "TS-MC_100000"], remote_checker=Checker(),
        )
        assert [(c.offer_id, c.number) for c in report.conflicts] == [("TS-MC_100000", 100_000)]


async def test_availability_reports_both_formats_for_an_already_issued_number(db_env):
    _, factory, _ = db_env
    async with factory() as session:
        _, account, _, _ = await seed_accounts_and_profiles(session)
        await reserve_sku_pool(session, account_id=account.id, category_code="CS", start_number=42, count=1)
        await allocate_next_sku(session, account_id=account.id, category_code="CS")
        account.profile_overrides_json = {"CS": {
            "sku_code": "MC", "sku_shop_separator": "-", "sku_number_separator": "_",
            "sku_previous_prefixes": ["TSCS"],
        }}
        await session.commit()
        report = await check_sku_availability(
            session, account_id=account.id, category_code="CS", offer_ids=["TS-MC_00042", "TSCS00042"],
        )
        assert [(row.offer_id, row.number) for row in report.conflicts] == [
            ("TS-MC_00042", 42), ("TSCS00042", 42),
        ]
