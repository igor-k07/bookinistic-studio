"""Tests for local 4-table SKU occupancy, RemoteSkuChecker Ozon fixture, transaction guards, and Cyrillic/NFD checks."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from backend.config import PROJECT_ROOT
from backend.db import (
    Item,
    OzonAccount,
    OzonListing,
    SkuAllocation,
    SkuHistory,
    WorkLog,
)
from backend.services import (
    OZON_INFO_LIST_BATCH_LIMIT,
    RemoteSkuChecker,
    RemoteSkuMatch,
    SkuConflictError,
    SkuInvalidStateError,
    SkuPoolInvalidBoundsError,
    SkuPoolNotConfiguredError,
    allocate_next_sku,
    assign_sku_to_listing,
    check_sku_availability,
    format_offer_id,
    parse_ozon_info_list_matches,
    parse_standard_offer_id,
    reserve_sku_pool,
    resolve_sku_prefix,
)
from backend.tests.factories import DbEnv, create_item_with_listing, seed_accounts_and_profiles


async def test_occupancy_check_across_all_4_local_tables_and_prefix_rename_number_guard(
    db_env: DbEnv,
) -> None:
    """Every one of the 4 local tables (`ozon_listings`, `sku_allocations`, `sku_history`, `work_log`) blocks reuse."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, mn_acc, profiles = await seed_accounts_and_profiles(session)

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


async def test_remote_sku_checker_real_ozon_fixture_batch_chunking_and_zero_open_db_tx(
    db_env: DbEnv,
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
        _, ts_acc, _, _ = await seed_accounts_and_profiles(session)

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


async def test_flushed_uncommitted_writes_never_leak_or_commit_on_error_or_before_http(
    db_env: DbEnv,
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
        user, ts_acc, _, _ = await seed_accounts_and_profiles(session)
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
    db_env: DbEnv,
) -> None:
    """Phase 3 of `reserve_sku_pool` refreshes `expire_on_commit=False` identity map after Phase 2 HTTP."""
    _, factory, _ = db_env

    async with factory() as session:
        user, ts_acc, _, _ = await seed_accounts_and_profiles(session)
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
    db_env: DbEnv,
) -> None:
    """SQLite Unicode `upper`/`lower` hooks and `NFC` normalization catch lowercase Cyrillic & NFD collisions."""
    _, factory, _ = db_env

    async with factory() as session:
        user, _, _, profiles = await seed_accounts_and_profiles(session)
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


async def test_reused_prefix_other_category_does_not_block_locally_or_remotely(
    db_env: DbEnv,
) -> None:
    """Reusing CS's former prefix `TSCS` for `MG` must not block `CS` number 42 (`TSMC0042`).

    Exact full-string collisions in the cabinet and historical variants belonging to `CS`
    (locally or in Ozon) must still block reservation.
    """
    _, factory, _ = db_env
    async with factory() as session:
        user, ts_acc, _, profiles = await seed_accounts_and_profiles(session)
        profiles["CS"].sku_min_digits = 4
        profiles["CS"].sku_previous_min_digits_json = [5]
        profiles["MG"].sku_min_digits = 4
        profiles["MG"].sku_previous_min_digits_json = [5]
        ts_acc.profile_overrides_json = {
            "CS": {"sku_code": "MC", "sku_previous_prefixes": ["TSCS"]},
            "MG": {"sku_code": "CS", "sku_previous_prefixes": ["TSMG"]},
        }
        await session.commit()

        # Magazine `MG` owns `TSCS0042` across all 4 local SKU-bearing tables.
        mg_item = await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            category_code="MG",
            title="Журнал с переиспользованным префиксом",
            created_by=user.id,
            ozon_product_id=900042,
            offer_id="TSCS0042",
            ozon_status="active",
        )
        session.add_all([
            SkuAllocation(
                account_id=ts_acc.id,
                category_code="MG",
                offer_id="TSCS0042",
                number=42,
                item_id=mg_item.id,
                user_id=user.id,
                allocation_reason="new",
            ),
            SkuHistory(
                item_id=mg_item.id,
                account_id=ts_acc.id,
                old_offer_id="TSCS0042",
                new_offer_id="TSCS0042",
            ),
            WorkLog(
                user_id=user.id,
                item_id=mg_item.id,
                account_id=ts_acc.id,
                operation_type="create",
                offer_id="TSCS0042",
            ),
        ])
        await session.commit()

        class MgRemoteChecker:
            async def find_existing_offer_ids(
                self, *, account: OzonAccount, offer_ids: Sequence[str],
            ) -> list[RemoteSkuMatch]:
                if "TSCS0042" in offer_ids:
                    return [RemoteSkuMatch("TSCS0042", ozon_product_id=900042, is_archived=False)]
                return []

        # 1. Cassette `CS` number 42 (`TSMC0042`) is FREE locally and remotely despite MG's `TSCS0042`.
        report_cs = await check_sku_availability(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            offer_ids=["TSMC0042"],
            remote_checker=MgRemoteChecker(),
        )
        assert report_cs.is_free is True
        assert report_cs.conflicts == []

        cs_pool = await reserve_sku_pool(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            start_number=42,
            count=1,
            remote_checker=MgRemoteChecker(),
        )
        assert cs_pool.remainder_start_offer_id == "TSMC0042"
        cs_alloc = await allocate_next_sku(
            session, account_id=ts_acc.id, category_code="CS", user_id=user.id,
        )
        assert cs_alloc.offer_id == "TSMC0042"

        # 2. Exact full-string match in the cabinet STILL blocks regardless of category.
        for cat in ("CS", "MG"):
            exact_report = await check_sku_availability(
                session,
                account_id=ts_acc.id,
                category_code=cat,
                offer_ids=["TSCS0042"],
                remote_checker=MgRemoteChecker(),
            )
            assert exact_report.is_free is False
            assert any(c.offer_id == "TSCS0042" for c in exact_report.conflicts)

        with pytest.raises(SkuConflictError):
            await reserve_sku_pool(
                session, account_id=ts_acc.id, category_code="MG", start_number=42, count=1,
            )

        # 3. Historical variant of the SAME category (`CS`) still blocks:
        #    (a) remote-only archived `TSCS00043`
        class LegacyCsRemoteChecker:
            async def find_existing_offer_ids(
                self, *, account: OzonAccount, offer_ids: Sequence[str],
            ) -> list[RemoteSkuMatch]:
                if "TSCS00043" in offer_ids:
                    return [RemoteSkuMatch("TSCS00043", ozon_product_id=900043, is_archived=True)]
                return []

        with pytest.raises(SkuConflictError) as remote_exc:
            await reserve_sku_pool(
                session,
                account_id=ts_acc.id,
                category_code="CS",
                start_number=43,
                count=1,
                remote_checker=LegacyCsRemoteChecker(),
            )
        assert [(c.offer_id, c.number, c.source) for c in remote_exc.value.conflicts] == [
            ("TSMC0043", 43, "ozon_remote"),
        ]
        assert "TSCS00043" in (remote_exc.value.conflicts[0].details or "")

        #    (b) imported local `CS` card `TSCS0044` (without `sku_allocations`)
        await create_item_with_listing(
            session,
            account_id=ts_acc.id,
            category_code="CS",
            title="Старая архивная кассета",
            created_by=user.id,
            ozon_product_id=900044,
            offer_id="TSCS0044",
            ozon_status="archived",
        )
        with pytest.raises(SkuConflictError) as local_exc:
            await reserve_sku_pool(
                session, account_id=ts_acc.id, category_code="CS", start_number=44, count=1,
            )
        assert [(c.offer_id, c.number, c.source) for c in local_exc.value.conflicts] == [
            ("TSMC0044", 44, "ozon_listings.offer_id"),
        ]
        assert "TSCS0044" in (local_exc.value.conflicts[0].details or "")


