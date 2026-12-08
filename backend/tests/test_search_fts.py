"""Tests for SearchRepository: Exact (ISBN/SKU/history), SQLite FTS5 (`ё -> е`, NFD), PostgreSQL tsquery, and RapidFuzz."""

from __future__ import annotations

import unicodedata

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from backend.db import (
    BookDetails,
    Item,
    ItemIsbn,
    OzonAccount,
    OzonListing,
    SearchRepository,
    SkuHistory,
    build_fts5_match_query,
    compose_item_search_text,
)
from backend.db.search import build_postgres_tsquery
from backend.tests.factories import DbEnv, seed_test_account_and_bk_profile


@pytest.mark.parametrize("legacy_objects", [False, True])
async def test_search_book_people_in_both_stored_formats(db_env: DbEnv, legacy_objects: bool) -> None:
    _, factory, _ = db_env
    names = {
        "authors_json": "Фёдоров Пётр",
        "translators_json": "Лунгина Лилианна",
        "illustrators_json": "Билибин Иван",
    }
    value_id = 10911922
    people = {
        field: [{"value": name, "dictionary_value_id": value_id}] if legacy_objects else [name]
        for field, name in names.items()
    }
    async with factory() as session:
        _, account, _ = await seed_test_account_and_bk_profile(session)
        book = BookDetails(**people)
        item = Item(
            category_code="BK", title="Сказки", book_details=book,
            listings=[OzonListing(account_id=account.id, ozon_status="draft")],
        )
        item.search_text = compose_item_search_text(item, book_details=book)
        session.add(item)
        await session.commit()

        repo = SearchRepository(session)
        for name in names.values():
            hits = await repo.search(name.lower().replace("ё", "е"), enable_fuzzy=False)
            assert [(hit.item_id, hit.match_tier) for hit in hits] == [(item.id, "fts")]
        assert await repo.search(str(value_id), enable_fuzzy=False) == []


async def test_fts5_yo_ye_normalization_nfd_unicode_and_y_kratkoye_preservation(
    db_env: DbEnv,
) -> None:
    """FTS5 matches all combinations of `ё`/`е` and macOS NFD Unicode while keeping `й` != `и`."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)

        item_yo = Item(
            category_code="BK",
            title="Пётр Фёдоров — Зелёная ёлка",
            created_by=user.id,
        )
        item_ye = Item(
            category_code="BK",
            title="Федоров Евграф — Каменный пояс",
            created_by=user.id,
        )
        nfd_title = unicodedata.normalize(
            "NFD",
            "Лев Толстой — Крейцерова соната и ёжик",
        )
        item_nfd = Item(
            category_code="BK",
            title=nfd_title,
            created_by=user.id,
        )
        session.add_all([item_yo, item_ye, item_nfd])
        await session.flush()

        for it in (item_yo, item_ye, item_nfd):
            session.add(OzonListing(item_id=it.id, account_id=account.id, ozon_status="draft"))
            it.search_text = compose_item_search_text(it)

        await session.commit()

        repo = SearchRepository(session)

        # Querying with `е` finds both `Фёдоров` and `Федоров`; querying with `ё` ALSO finds both!
        hits_ye = await repo.search("федоров")
        hits_yo = await repo.search("ФЁДОРОВ")
        assert {h.item_id for h in hits_ye} == {item_yo.id, item_ye.id}
        assert {h.item_id for h in hits_yo} == {item_yo.id, item_ye.id}

        # Uppercase `ЁЛКА` vs lowercase `елка` and `Пётр` vs `петр` (in reversed word order!)
        hits_elka = await repo.search("ЕЛКА петр")
        assert [h.item_id for h in hits_elka] == [item_yo.id]
        assert hits_elka[0].match_tier == "fts"

        # macOS NFD decomposed `ё` (`е\u0308`) and `й` (`и\u0306`) match NFC queries cleanly
        hits_nfd_e = await repo.search("ежик толстой")
        hits_nfd_query = await repo.search(unicodedata.normalize("NFD", "Толстой крейцерова"))
        assert [h.item_id for h in hits_nfd_e] == [item_nfd.id]
        assert [h.item_id for h in hits_nfd_query] == [item_nfd.id]

        # Exact FTS5 token check (`enable_fuzzy=False`): `толстои` does NOT match `толстой` (`й` preserved!)
        hits_wrong_i = await repo.search("толстои", enable_fuzzy=False)
        assert hits_wrong_i == []


async def test_search_tiers_exact_bundle_isbn_offer_sku_history_hostile_queries_and_fuzzy(
    db_env: DbEnv,
) -> None:
    """SearchRepository prioritizes Exact (bundle ISBNs / offer_id / sku_history) -> FTS5 -> RapidFuzz."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account_ts, _ = await seed_test_account_and_bk_profile(session)
        account_other = OzonAccount(
            code="MN",
            name="Другой кабинет",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
        )
        session.add(account_other)
        await session.flush()

        # 1. Two-volume bundle in TS cabinet
        bundle_item = Item(
            category_code="BK",
            title="Собрание сочинений в 2 томах (дефект)",
            base_title="Собрание сочинений в 2 томах",
            is_bundle=True,
            bundle_count=2,
            workflow_status="ready",
            created_by=user.id,
        )
        # 2. Archived card restored/imported with legacy SKU history in TS cabinet
        archived_item = Item(
            category_code="BK",
            title="Архивный редкий альманах C++ & Python",
            workflow_status="archived",
            created_by=user.id,
        )
        # 3. Item in a DIFFERENT cabinet (`MN`)
        other_acct_item = Item(
            category_code="BK",
            title="Собрание сочинений в другом магазине",
            workflow_status="ready",
            created_by=user.id,
        )
        session.add_all([bundle_item, archived_item, other_acct_item])
        await session.flush()

        bd_bundle = BookDetails(
            item_id=bundle_item.id,
            authors_json=["Булгаков Михаил Афанасьевич"],
            isbn_clean="9785280015005",
            pages_breakdown_json=[544, 576],
            pages=1120,
        )
        isbn_vol1 = ItemIsbn(
            item_id=bundle_item.id,
            isbn_clean="9785280015005",
            isbn_formatted="978-5-280-01500-5",
            is_primary=True,
            source="barcode",
        )
        isbn_vol2 = ItemIsbn(
            item_id=bundle_item.id,
            isbn_clean="9785280015012",
            isbn_formatted="978-5-280-01501-2",
            is_primary=False,
            source="barcode",
        )
        lst_bundle = OzonListing(
            item_id=bundle_item.id,
            account_id=account_ts.id,
            offer_id="TSBK00101",
            ozon_status="active",
        )

        lst_arch = OzonListing(
            item_id=archived_item.id,
            account_id=account_ts.id,
            offer_id="TSBK00055",
            ozon_status="archived",
        )
        hist_arch = SkuHistory(
            item_id=archived_item.id,
            account_id=account_ts.id,
            old_offer_id="LEGACY-BOOK-99",
            new_offer_id="TSBK00055",
        )

        lst_other = OzonListing(
            item_id=other_acct_item.id,
            account_id=account_other.id,
            offer_id="MNBK00001",
            ozon_status="active",
        )

        session.add_all(
            [bd_bundle, isbn_vol1, isbn_vol2, lst_bundle, lst_arch, hist_arch, lst_other]
        )
        await session.flush()

        repo = SearchRepository(session)
        rebuilt_count = await repo.rebuild_index()
        assert rebuilt_count == 3
        await session.commit()

        # Tier 1: Find multi-volume bundle by its 2nd non-primary volume ISBN with hyphens!
        vol2_hits = await repo.search("ISBN: 978-5-280-01501-2", account_id=account_ts.id)
        assert len(vol2_hits) == 1
        assert vol2_hits[0].item_id == bundle_item.id
        assert vol2_hits[0].match_tier == "exact"

        # Tier 1: Find restored/archived item by old `sku_history.old_offer_id` (case-insensitive)
        hist_hits = await repo.search("legacy-book-99", account_id=account_ts.id)
        assert len(hist_hits) == 1
        assert hist_hits[0].item_id == archived_item.id
        assert hist_hits[0].match_tier == "exact"

        # Account isolation + `only_archived=True` («Только архив») filter
        ts_hits = await repo.search("собрание сочинений", account_id=account_ts.id)
        assert [h.item_id for h in ts_hits] == [bundle_item.id]

        arch_only_hits = await repo.search(
            "альманах",
            account_id=account_ts.id,
            only_archived=True,
        )
        assert [h.item_id for h in arch_only_hits] == [archived_item.id]
        assert (
            await repo.search("Булгаков", account_id=account_ts.id, only_archived=True)
            == []
        )

        # Hostile punctuation & reserved FTS5 keywords never cause SQLite syntax errors
        for hostile_q in (
            "AND OR NOT NEAR",
            'C++ "альманах" (дефект) 978-5-280: * ^ / \\',
            "   ",
            "--- ??? !!!",
        ):
            _ = await repo.search(hostile_q, enable_fuzzy=False)

        assert build_fts5_match_query("AND NEAR Фёдоров-1985") == (
            'search_text : ("and"* "near"* "федоров"* "1985"*)'
        )
        pg_tsq = build_postgres_tsquery("Фёдоров Пётр")
        assert pg_tsq == "федоров:* & петр:*"

        # Verify PostgreSQL full-text SQL compilation (`to_tsvector('simple', ...)` @@ `to_tsquery('simple', ...)`)
        pg_tsvec = sa.func.to_tsvector("simple", Item.search_text)
        pg_tsquery = sa.func.to_tsquery("simple", pg_tsq)
        pg_fts_stmt = (
            sa.select(Item.id, sa.func.ts_rank_cd(pg_tsvec, pg_tsquery).label("rank"))
            .where(pg_tsvec.op("@@")(pg_tsquery), Item.deleted_at.is_(None))
            .order_by(sa.desc("rank"))
        )
        compiled_pg_fts = str(pg_fts_stmt.compile(dialect=postgresql.dialect()))
        assert "to_tsvector" in compiled_pg_fts
        assert "to_tsquery" in compiled_pg_fts
        assert "@@" in compiled_pg_fts

        # Tier 3: RapidFuzz typo fallback (`"Булгакво"` -> matches `Булгаков` off event loop)
        typo_hits = await repo.search("Булгакво", account_id=account_ts.id)
        assert len(typo_hits) == 1
        assert typo_hits[0].item_id == bundle_item.id
        assert typo_hits[0].match_tier == "fuzzy"

