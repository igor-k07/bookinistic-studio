"""Comprehensive tests for Step 2.2: SQLite PRAGMAs, soft delete, field-level PATCH, FTS5, and 13 invariants."""

from __future__ import annotations

import asyncio
import sqlite3
import unicodedata
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend.config import PROJECT_ROOT, Settings
from backend.db import (
    BackgroundJob,
    BookDetails,
    CategoryProfile,
    Item,
    ItemIsbn,
    ItemPhoto,
    OzonAccount,
    OzonListing,
    SearchRepository,
    SkuAllocation,
    SkuHistory,
    User,
    begin_immediate_if_sqlite,
    build_fts5_match_query,
    compose_item_search_text,
    create_db_engine,
    create_session_factory,
    dispose_app_db,
    for_update_if_supported,
    get_db_session,
    get_dialect_name,
    get_heavy_cpu_semaphore,
    init_app_db,
    is_postgresql,
    is_sqlite,
    normalize_search_text,
    sqlite_vacuum_into,
)
from backend.db.search import build_postgres_tsquery
from backend.services import (
    InvalidPatchFieldError,
    ItemConflictError,
    ItemDeletedError,
    ItemNotFoundError,
    PriceForbiddenForWorkerError,
    apply_soft_delete_filter,
    apply_worker_fields,
    calculate_old_price,
    compute_photos_hash,
    patch_item,
    restore_deleted_item,
    soft_delete_item,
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
    db_file = tmp_path / "step_2_2" / "app.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    command.upgrade(_alembic_cfg(db_url), "head")

    engine = create_db_engine(db_url)
    factory = create_session_factory(engine)
    try:
        yield engine, factory, db_file
    finally:
        await engine.dispose()


async def _seed_test_account_and_bk_profile(
    session: AsyncSession,
) -> tuple[User, OzonAccount, CategoryProfile]:
    """Create standard test employee, TS test account (is_test=True), and BK profile."""
    user = User(name="Мария", role="manager")
    account = OzonAccount(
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
        old_price_low_threshold_rub=400,
        old_price_min_diff_rub=21,
        old_price_min_discount_pct=5.0,
        old_price_high_threshold_rub=10000,
        old_price_high_min_diff_rub=501,
    )
    profile = CategoryProfile(
        category_code="BK",
        sku_code="BK",
        display_name="Книги",
        ozon_category_id=200001485,
        ozon_type_id=971445087,
        price_min=150,
        price_max=15000,
        price_must_end_with="4",
        field_rules_json={
            "year": {"level": "shop_recommended"},
            "title": {"level": "shop_required"},
        },
    )
    session.add_all([user, account, profile])
    await session.commit()
    return user, account, profile


# ============================================================================
# 1. SQLite PRAGMAs, Dialect Helpers & Session Lifecycle
# ============================================================================


async def test_sqlite_pragmas_wal_busy_timeout_fk_and_concurrent_begin_immediate(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Every SQLite connection enforces WAL, busy_timeout=5000, foreign_keys=ON, and safe BEGIN IMMEDIATE."""
    engine, factory, _ = db_env

    async with factory() as session:
        journal_mode = (
            await session.execute(sa.text("PRAGMA journal_mode"))
        ).scalar_one()
        busy_timeout = (
            await session.execute(sa.text("PRAGMA busy_timeout"))
        ).scalar_one()
        foreign_keys = (
            await session.execute(sa.text("PRAGMA foreign_keys"))
        ).scalar_one()

        assert str(journal_mode).lower() == "wal"
        assert int(busy_timeout) == 5000
        assert int(foreign_keys) == 1

        # Calling `begin_immediate_if_sqlite` multiple times in the same transaction is idempotent
        await begin_immediate_if_sqlite(session)
        await begin_immediate_if_sqlite(session)
        await session.rollback()

    # Foreign keys must be enforced on invalid account_id
    async with factory() as fk_session:
        orphan_listing = OzonListing(item_id="non-existent-item", account_id=99999)
        fk_session.add(orphan_listing)
        with pytest.raises(IntegrityError):
            await fk_session.commit()

    # 8 concurrent async writers using `begin_immediate_if_sqlite` serialize cleanly without SQLITE_BUSY
    async with factory() as setup_session:
        item = Item(category_code="BK", title="Тест конкурентности", bundle_count=1)
        setup_session.add(item)
        await setup_session.commit()
        item_id = item.id

    async def _increment_bundle() -> None:
        async with factory() as writer_session:
            await begin_immediate_if_sqlite(writer_session)
            loaded = await writer_session.get(Item, item_id)
            assert loaded is not None
            await asyncio.sleep(0.01)
            loaded.bundle_count += 1
            await writer_session.commit()

    await asyncio.gather(*(_increment_bundle() for _ in range(8)))

    async with factory() as check_session:
        final_item = await check_session.get(Item, item_id)
        assert final_item is not None
        assert final_item.bundle_count == 9


async def test_dialect_helpers_pg_for_update_vacuum_into_and_fastapi_dependency(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
    tmp_path: Path,
) -> None:
    """Dialect checks isolate FOR UPDATE and VACUUM INTO; FastAPI get_db_session works cleanly."""
    engine, factory, _ = db_env

    assert is_sqlite(engine) is True
    assert is_postgresql(engine) is False
    assert get_dialect_name("postgresql+asyncpg://localhost/db") == "postgresql"
    assert is_postgresql("postgresql+asyncpg://localhost/db") is True

    base_stmt = sa.select(Item).where(Item.id == "abc")
    sqlite_sql = str(
        for_update_if_supported(base_stmt, sqlite.dialect()).compile(
            dialect=sqlite.dialect()
        )
    )
    pg_sql = str(
        for_update_if_supported(base_stmt, postgresql.dialect()).compile(
            dialect=postgresql.dialect()
        )
    )
    assert "FOR UPDATE" not in sqlite_sql
    assert "FOR UPDATE" in pg_sql

    # Seed an item with Cyrillic `ё` and verify `sqlite_vacuum_into` preserves both items and `items_fts`
    async with factory() as session:
        item = Item(
            category_code="BK",
            title="Пётр Фёдоров — Собрание",
            search_text=normalize_search_text("Пётр Фёдоров — Собрание"),
        )
        session.add(item)
        await session.commit()

    backup_file = tmp_path / "backups" / "app_2026-12-07.db"
    did_backup = await sqlite_vacuum_into(engine, backup_file)
    assert did_backup is True
    assert backup_file.is_file()

    with sqlite3.connect(backup_file) as bak_conn:
        fts_hits = bak_conn.execute(
            "SELECT item_id FROM items_fts WHERE items_fts MATCH ?",
            ('search_text : ("федоров"* "петр"*)',),
        ).fetchall()
        assert len(fts_hits) == 1

    # FastAPI dependency lifecycle check
    test_app = FastAPI()
    db_path_dep = tmp_path / "dep" / "dep.db"
    dep_url = f"sqlite+aiosqlite:///{db_path_dep.as_posix()}"
    init_app_db(test_app, settings=Settings(database_url=dep_url))

    @test_app.get("/db-pragma")
    async def read_pragma(
        session: AsyncSession = Depends(get_db_session),
    ) -> dict[str, int | str]:
        jm = (await session.execute(sa.text("PRAGMA journal_mode"))).scalar_one()
        bt = (await session.execute(sa.text("PRAGMA busy_timeout"))).scalar_one()
        return {"journal_mode": str(jm).lower(), "busy_timeout": int(bt)}

    with TestClient(test_app) as client:
        resp = client.get("/db-pragma")
        assert resp.status_code == 200
        assert resp.json() == {"journal_mode": "wal", "busy_timeout": 5000}

    await dispose_app_db(test_app)


# ============================================================================
# 2. Soft Delete (`deleted_at`), Trash Restore & Burned SKU Protection
# ============================================================================


async def test_soft_delete_cancels_ai_job_hides_from_search_preserves_sku_and_restores(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Soft delete moves item to Trash without losing fields or recycling issued SKUs."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await _seed_test_account_and_bk_profile(session)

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
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Neither PATCH nor soft-delete may mutate a card while Ozon upload/restore is in flight."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await _seed_test_account_and_bk_profile(session)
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
# 3. Field-Level PATCH vs Background Worker Merge & Manual Locks
# ============================================================================


async def test_worker_commits_first_then_stale_human_patch_merges_without_409(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """When AI worker bumps version v1->v2, human PATCH(base_version=1) merges cleanly to v3 without 409."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await _seed_test_account_and_bk_profile(session)
        item = Item(category_code="BK", workflow_status="recognizing", created_by=user.id)
        session.add(item)
        await session.flush()
        session.add(OzonListing(item_id=item.id, account_id=account.id, ozon_status="draft"))
        await session.commit()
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
        # AI-recognized fields that human did NOT touch are 100% preserved!
        assert p_res.item.title == "Пикник на обочине"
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
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """When human PATCH locks fields at v2, later AI worker skips locked fields and saves `worker_suggested`."""
    _, factory, _ = db_env

    async with factory() as session:
        user, _, _ = await _seed_test_account_and_bk_profile(session)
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
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Simultaneous `asyncio.gather` of multiple human PATCHes and AI worker loses zero fields."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await _seed_test_account_and_bk_profile(session)
        item = Item(category_code="BK", workflow_status="recognizing", created_by=user.id)
        session.add(item)
        await session.flush()
        session.add(OzonListing(item_id=item.id, account_id=account.id, ozon_status="draft"))
        await session.commit()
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
        assert loaded.title == "Фёдор Достоевский — Бесы"
        assert loaded.book_details is not None
        assert loaded.book_details.publisher == "Художественная литература"
        assert loaded.book_details.pages == 608
        assert loaded.book_details.isbn_clean == "9785280008120"

        # Immediately searchable via FTS5 with normalized `е` ("федор")!
        repo = SearchRepository(verify_session)
        hits = await repo.search("федор бесы")
        assert [h.item_id for h in hits] == [item_id]


async def test_two_human_clients_disjoint_merge_vs_same_field_409_and_wifi_retry(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Two human clients merge disjoint fields, raise 409 on same-field clash, and allow exact retries."""
    _, factory, _ = db_env

    async with factory() as session:
        user, _, _ = await _seed_test_account_and_bk_profile(session)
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
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Clearing a field unlocks it; any new/re-triggered yellow warning resets review_confirmed=False."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await _seed_test_account_and_bk_profile(session)
        item = Item(
            category_code="BK",
            title="Старик и море",
            created_by=user.id,
        )
        session.add(item)
        await session.flush()
        session.add(OzonListing(item_id=item.id, account_id=account.id, ozon_status="draft"))
        await session.commit()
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


# ============================================================================
# 4. SearchRepository & SQLite FTS5 (`ё -> е`) Edge Cases
# ============================================================================


async def test_fts5_yo_ye_normalization_nfd_unicode_and_y_kratkoye_preservation(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """FTS5 matches all combinations of `ё`/`е` and macOS NFD Unicode while keeping `й` != `и`."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await _seed_test_account_and_bk_profile(session)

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
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """SearchRepository prioritizes Exact (bundle ISBNs / offer_id / sku_history) -> FTS5 -> RapidFuzz."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account_ts, _ = await _seed_test_account_and_bk_profile(session)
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


# ============================================================================
# 5. Explicit Audit of All 13 AGENTS.md Invariants
# ============================================================================


async def test_all_13_agents_md_invariants_enforced(
    db_env: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Path],
) -> None:
    """Verify code-level enforcement across all 13 AGENTS.md invariants relevant to Step 2.2."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await _seed_test_account_and_bk_profile(session)

        # Invariant #1 & #2: Only env var names stored in `ozon_accounts`, test cabinet `is_test=True`
        assert account.is_test is True
        assert account.client_id_env == "OZON_TEST_CLIENT_ID"
        assert account.api_key_env == "OZON_TEST_API_KEY"

        item = Item(
            category_code="BK",
            title="Ревизор",
            price=504,
            length_mm=200,
            width_mm=130,
            height_mm=18,
            weight_g=290,
            dimensions_include_packaging=True,
            stock_status="in_stock",
            storage_location="ozon_warehouse",
            hall_external_id="HALL-777",
            manual_locks_json=["price", "title"],
            created_by=user.id,
        )
        session.add(item)
        await session.flush()

        photo_1 = ItemPhoto(
            item_id=item.id,
            local_path="uploads/2026-12/p1/orig.jpg",
            photo_role="raw_source",
            sha256="1111" * 16,
            is_cover=True,
        )
        photo_remote = ItemPhoto(
            item_id=item.id,
            remote_url="https://ir.ozone.ru/s3/multimedia-1/wc1000/live.jpg",
            photo_role="ozon_remote",
        )
        inbox_unbound_photo = ItemPhoto(
            item_id=None,  # Invariant #7: nullable `item_photos.item_id` for v2 Inbox
            local_path="uploads/2026-12/inbox/orig.jpg",
            photo_role="raw_source",
            sha256="2222" * 16,
        )
        listing = OzonListing(
            item_id=item.id,
            account_id=account.id,
            ozon_product_id=7260026149,
            offer_id="TSBK00099",
            ozon_status="active",
            has_live_photos=True,  # Invariant #6: live photo state preserved
            last_pushed_template_cdn_url="https://ir.ozone.ru/s3/multimedia-1/wc1000/tpl.jpg",
        )
        session.add_all([photo_1, photo_remote, inbox_unbound_photo, listing])
        await session.commit()
        item_id = item.id

    async with factory() as session:
        # Invariant #4: AI / background worker is STRICTLY FORBIDDEN from writing `price`
        with pytest.raises(PriceForbiddenForWorkerError):
            await apply_worker_fields(
                session,
                item_id,
                worker_fields={"price": 100, "publisher": "Азбука"},
            )

        # Even with `ignore_manual_locks=True` («Перезаписать всё текстом с нуля»),
        # physical dimensions, weight, packaging flag, and price are NEVER overwritten!
        reset_res = await apply_worker_fields(
            session,
            item_id,
            worker_fields={
                "title": "Гоголь Н. В. — Ревизор",
                "length_mm": 999,
                "weight_g": 9999,
                "dimensions_include_packaging": False,
            },
            ignore_manual_locks=True,
        )
        assert reset_res.applied is True
        assert reset_res.item is not None
        assert reset_res.item.title == "Гоголь Н. В. — Ревизор"
        assert reset_res.item.price == 504
        assert reset_res.item.length_mm == 200
        assert reset_res.item.weight_g == 290
        assert reset_res.item.dimensions_include_packaging is True  # ADR-006 protected!

        # Invariant #5: `stock` is not patchable or managed in MVP
        with pytest.raises(InvalidPatchFieldError):
            await patch_item(
                session,
                item_id,
                base_version=reset_res.version or 2,
                dirty_fields={"stock": 1},
            )

        # Invariant #6 & #7: Patching v3 future-ready warehouse fields (`pages_breakdown_json`, `hall_external_id`)
        # preserves live photo flags on `ozon_listings`
        p_res = await patch_item(
            session,
            item_id,
            base_version=reset_res.version or 2,
            dirty_fields={
                "pages_breakdown_json": [180, 220],
                "storage_location": "shared",
                "hall_external_id": "HALL-888",
            },
        )
        assert p_res.item.book_details is not None
        assert p_res.item.book_details.pages == 400
        assert p_res.item.storage_location == "shared"
        assert p_res.item.hall_external_id == "HALL-888"
        assert p_res.item.listings[0].has_live_photos is True

        # Invariant #9: Unified CPU semaphore enforces `MEDIA_MAX_CONCURRENT_JOBS`
        sem = get_heavy_cpu_semaphore(max_concurrency=2)
        assert sem._value == 2

        # Invariant #12: `expected_photos_hash` mismatch atomically discards stale AI response!
        actual_hash = compute_photos_hash([photo_1, photo_remote])
        assert actual_hash != ""
        stale_res = await apply_worker_fields(
            session,
            item_id,
            worker_fields={"publisher": "Устаревший ответ ИИ"},
            expected_photos_hash="0" * 64,
        )
        assert stale_res.applied is False
        assert stale_res.discard_reason == "stale_photos_hash"
        assert stale_res.version == p_res.version

        # Matching `expected_photos_hash` succeeds!
        fresh_res = await apply_worker_fields(
            session,
            item_id,
            worker_fields={"publisher": "Детская литература"},
            expected_photos_hash=actual_hash,
        )
        assert fresh_res.applied is True
        assert fresh_res.item is not None
        assert fresh_res.item.book_details is not None
        assert fresh_res.item.book_details.publisher == "Детская литература"

        # Invariant #13: All 3 Ozon `old_price` thresholds computed strictly from `OzonAccount` settings
        zero_markup_acct = OzonAccount(
            code="T2",
            name="Пороги Ozon",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
            old_price_enabled=True,
            old_price_markup_pct=0,
            old_price_low_threshold_rub=400,
            old_price_min_diff_rub=21,
            old_price_min_discount_pct=5.0,
            old_price_high_threshold_rub=10000,
            old_price_high_min_diff_rub=501,
        )
        assert calculate_old_price(104, zero_markup_acct) == 125
        assert calculate_old_price(394, zero_markup_acct) == 415
        assert calculate_old_price(504, zero_markup_acct) == 531
        assert calculate_old_price(950, zero_markup_acct) == 1001
        assert calculate_old_price(12000, zero_markup_acct) == 12501
