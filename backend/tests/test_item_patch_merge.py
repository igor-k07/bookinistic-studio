"""Tests for soft delete (`deleted_at`), field-level PATCH merge, manual locks, and review_confirmed resets."""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa

from backend.db import (
    BackgroundJob,
    BookDetails,
    Item,
    ItemIsbn,
    OzonListing,
    SearchRepository,
    SkuAllocation,
    compose_item_search_text,
)
from backend.services import (
    ItemConflictError,
    ItemDeletedError,
    ItemNotFoundError,
    apply_soft_delete_filter,
    apply_worker_fields,
    patch_item,
    restore_deleted_item,
    soft_delete_item,
)
from backend.tests.factories import (
    DbEnv,
    create_item_with_listing,
    seed_test_account_and_bk_profile,
)


# ============================================================================
# 1. Soft Delete (`deleted_at`), Trash Restore & Burned SKU Protection
# ============================================================================


async def test_soft_delete_cancels_ai_job_hides_from_search_preserves_sku_and_restores(
    db_env: DbEnv,
) -> None:
    """Soft delete moves item to Trash without losing fields or recycling issued SKUs."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)

        item = Item(
            category_code="BK",
            title="Мастер и Маргарита",
            price=654,
            workflow_status="recognizing",
            created_by=user.id,
        )
        session.add(item)
        await session.flush()

        bd = BookDetails(
            item_id=item.id,
            authors_json=["Булгаков Михаил Афанасьевич"],
            isbn_clean="9785170123456",
        )
        isbn = ItemIsbn(
            item_id=item.id,
            isbn_clean="9785170123456",
            is_primary=True,
            source="barcode",
        )
        listing = OzonListing(
            item_id=item.id,
            account_id=account.id,
            offer_id="TSBK00007",
            ozon_status="draft",
        )
        alloc = SkuAllocation(
            account_id=account.id,
            category_code="BK",
            offer_id="TSBK00007",
            number=7,
            item_id=item.id,
            user_id=user.id,
            allocation_reason="new",
        )
        ai_job = BackgroundJob(
            job_type="recognize_item",
            item_id=item.id,
            account_id=account.id,
            triggered_by_user_id=user.id,
            status="running",
        )
        item.search_text = compose_item_search_text(
            item,
            book_details=bd,
            isbns=[isbn],
            listings=[listing],
        )
        session.add_all([bd, isbn, listing, alloc, ai_job])
        await session.commit()
        item_id = item.id
        job_id = ai_job.id

    # Move item to Trash
    async with factory() as session:
        trashed = await soft_delete_item(session, item_id)
        assert trashed.deleted_at is not None
        assert trashed.workflow_status == "draft"
        assert trashed.price == 654

        # Idempotent second call keeps original deleted_at
        first_deleted_at = trashed.deleted_at
        trashed_again = await soft_delete_item(session, item_id)
        assert trashed_again.deleted_at == first_deleted_at

        # Active `recognize_item` job was cancelled
        cancelled_job = await session.get(BackgroundJob, job_id)
        assert cancelled_job is not None
        assert cancelled_job.status == "cancelled"
        assert cancelled_job.finished_at is not None

        # Issued SKU in `ozon_listings` and `sku_allocations` is NEVER cleared or recycled (#3)
        kept_listing = (
            await session.scalars(
                sa.select(OzonListing).where(OzonListing.item_id == item_id)
            )
        ).one()
        assert kept_listing.offer_id == "TSBK00007"
        kept_alloc = (
            await session.scalars(
                sa.select(SkuAllocation).where(SkuAllocation.offer_id == "TSBK00007")
            )
        ).one()
        assert kept_alloc.number == 7

        # Active list hides item; Trash filter (`only_deleted=True`) shows it
        active_ids = list(
            (await session.scalars(apply_soft_delete_filter(sa.select(Item.id)))).all()
        )
        trash_ids = list(
            (
                await session.scalars(
                    apply_soft_delete_filter(sa.select(Item.id), only_deleted=True)
                )
            ).all()
        )
        assert item_id not in active_ids
        assert item_id in trash_ids

        # SearchRepository excludes trashed item across Exact, FTS5, and RapidFuzz
        repo = SearchRepository(session)
        assert await repo.search("9785170123456") == []
        assert await repo.search("TSBK00007") == []
        assert await repo.search("Булгаков Маргарита") == []
        assert await repo.search("Булгакво") == []

        # Searching explicitly inside Trash (`only_deleted=True`) finds it
        trash_hits = await repo.search("Булгаков", only_deleted=True)
        assert [h.item_id for h in trash_hits] == [item_id]

        # PATCH on trashed item raises ItemDeletedError; worker cleanly discards
        with pytest.raises(ItemDeletedError):
            await patch_item(
                session,
                item_id,
                base_version=trashed.version,
                dirty_fields={"price": 704},
            )

        worker_out = await apply_worker_fields(
            session,
            item_id,
            worker_fields={"publisher": "АСТ"},
        )
        assert worker_out.applied is False
        assert worker_out.discard_reason == "item_deleted_or_missing"

    # Restore from Trash -> immediately active, editable, and searchable again
    async with factory() as session:
        restored = await restore_deleted_item(session, item_id)
        assert restored.deleted_at is None
        assert restored.price == 654

        repo = SearchRepository(session)
        exact_hits = await repo.search("978-5-17-012345-6")
        assert len(exact_hits) == 1
        assert exact_hits[0].item_id == item_id
        assert exact_hits[0].match_tier == "exact"

    # Missing item raises ItemNotFoundError
    async with factory() as session:
        with pytest.raises(ItemNotFoundError):
            await soft_delete_item(session, "missing-uuid")


async def test_soft_delete_and_patch_blocked_during_active_ozon_upload(
    db_env: DbEnv,
) -> None:
    """Neither PATCH nor soft-delete may mutate a card while Ozon upload/restore is in flight."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)
        item = Item(
            category_code="BK",
            title="В полёте в Ozon",
            price=504,
            workflow_status="review",
            created_by=user.id,
        )
        session.add(item)
        await session.flush()

        upload_job = BackgroundJob(
            job_type="ozon_upload",
            item_id=item.id,
            account_id=account.id,
            status="running",
        )
        session.add(upload_job)
        await session.commit()
        item_id = item.id

    async with factory() as session:
        with pytest.raises(ItemConflictError) as patch_exc:
            await patch_item(
                session,
                item_id,
                base_version=1,
                dirty_fields={"price": 604},
            )
        assert patch_exc.value.reason == "ozon_in_flight"

        with pytest.raises(ItemConflictError) as del_exc:
            await soft_delete_item(session, item_id)
        assert del_exc.value.reason == "ozon_in_flight"


# ============================================================================
# 2. Field-Level PATCH vs Background Worker Merge & Manual Locks
# ============================================================================


async def test_worker_commits_first_then_stale_human_patch_merges_without_409(
    db_env: DbEnv,
) -> None:
    """When AI worker bumps version v1->v2, human PATCH(base_version=1) merges cleanly to v3 without 409."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)
        item = await create_item_with_listing(
            session,
            account_id=account.id,
            workflow_status="recognizing",
            created_by=user.id,
        )
        item_id = item.id

    # Step 1: AI worker finishes first (v1 -> v2) while employee is still typing on phone (base_version=1)
    async with factory() as worker_session:
        w_res = await apply_worker_fields(
            worker_session,
            item_id,
            worker_fields={
                "title": "Пикник на обочине",
                "authors_json": ["Стругацкий Аркадий Натанович", "Стругацкий Борис Натанович"],
                "publisher": "Молодая гвардия",
                "year": 1972,
                "annotation_plot": "Фантастическая повесть о Зоне Посещения.",
            },
            next_workflow_status="review",
        )
        assert w_res.applied is True
        assert w_res.version == 2

    # Step 2: Employee's phone sends PATCH with stale `base_version=1` (including `year=1980` overriding AI's 1972!)
    async with factory() as phone_session:
        p_res = await patch_item(
            phone_session,
            item_id,
            base_version=1,
            dirty_fields={
                "price": 804,
                "length_mm": 205,
                "width_mm": 135,
                "height_mm": 22,
                "weight_g": 340,
                "year": 1980,
                "defect_chips_json": ["потёртости переплёта"],
            },
        )
        assert p_res.merged_over_newer_version is True
        assert p_res.version == 3
        assert p_res.item.price == 804
        # Auto-calculated old_price from account (804 * 1.25 = 1005)
        assert p_res.item.old_price == 1005
        assert p_res.item.book_details is not None
        assert p_res.item.book_details.year == 1980
        # The worker's title is preserved with the suffix derived from the manual defect.
        assert p_res.item.title == "Пикник на обочине (дефект)"
        assert p_res.item.book_details.publisher == "Молодая гвардия"
        assert p_res.item.annotation_plot == "Фантастическая повесть о Зоне Посещения."
        assert p_res.item.has_defect is True
        assert set(p_res.manual_locks) == {
            "defect_chips_json",
            "height_mm",
            "length_mm",
            "price",
            "weight_g",
            "width_mm",
            "year",
        }


async def test_human_patch_commits_first_then_worker_respects_locks_and_records_suggestion(
    db_env: DbEnv,
) -> None:
    """When human PATCH locks fields at v2, later AI worker skips locked fields and saves `worker_suggested`."""
    _, factory, _ = db_env

    async with factory() as session:
        user, _, _ = await seed_test_account_and_bk_profile(session)
        item = Item(category_code="CS", workflow_status="recognizing", created_by=user.id)
        session.add(item)
        await session.commit()
        item_id = item.id

    # Step 1: Employee enters price, year, and carrier type on phone (v1 -> v2)
    async with factory() as phone_session:
        await patch_item(
            phone_session,
            item_id,
            base_version=1,
            dirty_fields={
                "price": 954,
                "year": 1990,
                "extra_attributes_json.9300": "Audio MC (кассета)",
            },
        )

    # Step 2: AI worker finishes 3 seconds later and tries to write year=1988 and 9300="CD" + 102="Кино"
    async with factory() as worker_session:
        w_res = await apply_worker_fields(
            worker_session,
            item_id,
            worker_fields={
                "title": "Кино — Чёрный альбом",
                "year": 1988,
                "publisher": "Мелодия",
                "extra_attributes_json": {
                    "9300": "CD",
                    "102": "Кино",
                },
            },
            next_workflow_status="review",
        )
        assert w_res.applied is True
        assert w_res.version == 3
        assert set(w_res.skipped_locked_fields) == {"year", "extra_attributes_json.9300"}
        assert set(w_res.written_fields) == {
            "title",
            "publisher",
            "extra_attributes_json.102",
        }

        assert w_res.item is not None
        assert w_res.item.price == 954
        assert w_res.item.book_details is not None
        assert w_res.item.book_details.year == 1990
        assert w_res.item.book_details.publisher == "Мелодия"
        assert w_res.item.extra_attributes_json == {
            "9300": "Audio MC (кассета)",
            "102": "Кино",
        }
        # AI variant saved in `field_meta_json` for the «Вернуть вариант ИИ» button
        assert w_res.item.field_meta_json["year"]["worker_suggested"] == 1988
        assert (
            w_res.item.field_meta_json["extra_attributes_json.9300"]["worker_suggested"]
            == "CD"
        )


async def test_parallel_asyncio_gather_race_patch_vs_worker_zero_lost_updates(
    db_env: DbEnv,
) -> None:
    """Simultaneous `asyncio.gather` of multiple human PATCHes and AI worker loses zero fields."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)
        item = await create_item_with_listing(
            session,
            account_id=account.id,
            workflow_status="recognizing",
            created_by=user.id,
        )
        item_id = item.id

    async def human_price() -> None:
        async with factory() as s:
            await patch_item(
                s,
                item_id,
                base_version=1,
                dirty_fields={"price": 454},
                client_id="phone",
            )

    async def human_dimensions() -> None:
        async with factory() as s:
            await patch_item(
                s,
                item_id,
                base_version=1,
                dirty_fields={
                    "length_mm": 210,
                    "width_mm": 140,
                    "height_mm": 25,
                    "weight_g": 410,
                },
                client_id="phone",
            )

    async def human_defects() -> None:
        async with factory() as s:
            await patch_item(
                s,
                item_id,
                base_version=1,
                dirty_fields={"defect_notes": "дарственная надпись на форзаце"},
                client_id="phone",
            )

    async def ai_worker() -> None:
        async with factory() as s:
            await apply_worker_fields(
                s,
                item_id,
                worker_fields={
                    "title": "Фёдор Достоевский — Бесы",
                    "authors_json": ["Достоевский Фёдор Михайлович"],
                    "publisher": "Художественная литература",
                    "year": 1989,
                    "pages": 608,
                },
                recognized_isbns=[("9785280008120", "978-5-280-00812-0", "barcode")],
                next_workflow_status="review",
            )

    await asyncio.gather(
        human_price(),
        human_dimensions(),
        human_defects(),
        ai_worker(),
    )

    async with factory() as verify_session:
        loaded = await verify_session.get(
            Item,
            item_id,
            options=[
                sa.orm.selectinload(Item.book_details),
                sa.orm.selectinload(Item.isbns),
            ],
        )
        assert loaded is not None
        assert loaded.version == 5
        assert loaded.price == 454
        assert loaded.length_mm == 210
        assert loaded.weight_g == 410
        assert loaded.defect_notes == "дарственная надпись на форзаце"
        assert loaded.has_defect is True
        assert loaded.title == "Фёдор Достоевский — Бесы (дефект)"
        assert loaded.book_details is not None
        assert loaded.book_details.publisher == "Художественная литература"
        assert loaded.book_details.pages == 608
        assert loaded.book_details.isbn_clean == "9785280008120"

        # Immediately searchable via FTS5 with normalized `е` ("федор")!
        repo = SearchRepository(verify_session)
        hits = await repo.search("федор бесы")
        assert [h.item_id for h in hits] == [item_id]


async def test_two_human_clients_disjoint_merge_vs_same_field_409_and_wifi_retry(
    db_env: DbEnv,
) -> None:
    """Two human clients merge disjoint fields, raise 409 on same-field clash, and allow exact retries."""
    _, factory, _ = db_env

    async with factory() as session:
        user, _, _ = await seed_test_account_and_bk_profile(session)
        item = Item(category_code="BK", title="Война и мир", created_by=user.id)
        session.add(item)
        await session.commit()
        item_id = item.id

    async with factory() as session:
        # 1. Phone updates `price` from base_version=1 -> v2
        r1 = await patch_item(
            session,
            item_id,
            base_version=1,
            dirty_fields={"price": 504},
            client_id="phone-safari",
        )
        assert r1.version == 2

        # 2. PC (still on base_version=1) updates `publisher` (disjoint field!) -> v3 without 409
        r2 = await patch_item(
            session,
            item_id,
            base_version=1,
            dirty_fields={"publisher": "Наука"},
            client_id="pc-chrome",
        )
        assert r2.version == 3
        assert r2.merged_over_newer_version is True

        # 3. PC (still on base_version=1) tries to overwrite `price` to 904 -> 409 Conflict!
        with pytest.raises(ItemConflictError) as exc_info:
            await patch_item(
                session,
                item_id,
                base_version=1,
                dirty_fields={"price": 904},
                client_id="pc-chrome",
            )
        assert exc_info.value.reason == "field_conflict"
        assert exc_info.value.conflicting_fields == ["price"]
        assert exc_info.value.current_version == 3

        # 4. Phone's Wi-Fi reconnects and re-sends its exact original PATCH(base_version=1, price=504) -> idempotent 200!
        retry_res = await patch_item(
            session,
            item_id,
            base_version=1,
            dirty_fields={"price": 504},
            client_id="phone-safari",
        )
        assert retry_res.version == 3
        assert retry_res.item.price == 504

        # 5. Same client (`phone-safari`) coalesced offline edit (`price=554` with unacknowledged base_version=1)
        # supersedes its own prior edit without self-conflict!
        coalesced_res = await patch_item(
            session,
            item_id,
            base_version=1,
            dirty_fields={"price": 554},
            client_id="phone-safari",
        )
        assert coalesced_res.version == 4
        assert coalesced_res.item.price == 554


async def test_clearing_fields_unlocks_manual_locks_and_review_confirmed_resets_on_yellow(
    db_env: DbEnv,
) -> None:
    """Clearing a field unlocks it; any new/re-triggered yellow warning resets review_confirmed=False."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)
        item = await create_item_with_listing(
            session,
            account_id=account.id,
            title="Старик и море",
            created_by=user.id,
        )
        item_id = item.id

    async with factory() as session:
        # Lock publisher, defect_chips_json, year; set price=500 (yellow: does not end with '4')
        r1 = await patch_item(
            session,
            item_id,
            base_version=1,
            dirty_fields={
                "publisher": "Прогресс",
                "defect_chips_json": ["пожелтевшие страницы"],
                "year": 1978,
                "price": 500,
            },
        )
        assert set(r1.manual_locks) == {
            "defect_chips_json",
            "price",
            "publisher",
            "year",
        }
        assert r1.item.field_meta_json["price"]["status"] == "yellow"
        assert r1.review_confirmed is False

        # Employee reviews the card and explicitly confirms yellow warnings -> True
        r2 = await patch_item(
            session,
            item_id,
            base_version=r1.version,
            dirty_fields={"review_confirmed": True},
        )
        assert r2.review_confirmed is True

        # Editing a green field (`weight_g=280`) keeps `review_confirmed == True`
        r3 = await patch_item(
            session,
            item_id,
            base_version=r2.version,
            dirty_fields={"weight_g": 280},
        )
        assert r3.review_confirmed is True

        # Editing `price=104` (below DB `price_min=150` -> new yellow warning!) resets `review_confirmed = False`
        r4 = await patch_item(
            session,
            item_id,
            base_version=r3.version,
            dirty_fields={"price": 104},
        )
        assert r4.review_confirmed is False
        assert r4.item.field_meta_json["price"]["status"] == "yellow"

        # Fix price to valid 504 (green) and re-confirm -> True
        r5 = await patch_item(
            session,
            item_id,
            base_version=r4.version,
            dirty_fields={"price": 504, "review_confirmed": True},
        )
        assert r5.item.field_meta_json["price"]["status"] == "green"
        assert r5.review_confirmed is True

        # Clearing `year=None` (which is `shop_recommended` in DB CategoryProfile!) triggers yellow & resets `review_confirmed`!
        # Also clear `publisher=""` and `defect_chips_json=[]` -> removes all 3 from `manual_locks_json`!
        r6 = await patch_item(
            session,
            item_id,
            base_version=r5.version,
            dirty_fields={
                "year": None,
                "publisher": "   ",
                "defect_chips_json": [],
            },
        )
        assert r6.review_confirmed is False
        assert r6.item.field_meta_json["year"]["status"] == "yellow"
        assert "year" not in r6.manual_locks
        assert "publisher" not in r6.manual_locks
        assert "defect_chips_json" not in r6.manual_locks
        assert r6.item.has_defect is False

        # Re-confirm, then background worker adds a yellow homonym warning -> resets `review_confirmed = False`!
        r7 = await patch_item(
            session,
            item_id,
            base_version=r6.version,
            dirty_fields={"review_confirmed": True},
        )
        assert r7.review_confirmed is True

        w_res = await apply_worker_fields(
            session,
            item_id,
            worker_fields={"publisher": "Современник"},
            field_meta_updates={
                "authors_json": {
                    "status": "yellow",
                    "warnings": ["Найдены однофамильцы: Хемингуэй Э."],
                }
            },
        )
        assert w_res.applied is True
        assert w_res.item is not None
        assert w_res.item.review_confirmed is False
        assert w_res.item.book_details is not None
        assert w_res.item.book_details.publisher == "Современник"

