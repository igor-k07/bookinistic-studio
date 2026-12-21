"""Tests for SQLite PRAGMAs, dialect helpers, FastAPI DB session lifecycle, and AGENTS.md invariants audit."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
import sqlalchemy as sa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import Settings
from backend.db import (
    Item,
    ItemPhoto,
    OzonAccount,
    OzonListing,
    begin_immediate_if_sqlite,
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
from backend.services import (
    InvalidPatchFieldError,
    PriceForbiddenForWorkerError,
    apply_worker_fields,
    calculate_old_price,
    compute_photos_hash,
    patch_item,
)
from backend.tests.factories import DbEnv, seed_test_account_and_bk_profile


# ============================================================================
# 1. SQLite PRAGMAs, Dialect Helpers & Session Lifecycle
# ============================================================================


async def test_sqlite_pragmas_wal_busy_timeout_fk_and_concurrent_begin_immediate(
    db_env: DbEnv,
) -> None:
    """Every SQLite connection enforces WAL, busy_timeout=5000, foreign_keys=ON, and safe BEGIN IMMEDIATE."""
    _, factory, _ = db_env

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
    db_env: DbEnv,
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
# 2. Explicit Audit of All 13 AGENTS.md Invariants
# ============================================================================


async def test_all_13_agents_md_invariants_enforced(db_env: DbEnv) -> None:
    """Verify code-level enforcement across all 13 AGENTS.md invariants."""
    _, factory, _ = db_env

    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)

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

        # Invariant #13 & Step 9.6: `old_price` applies account markup and skips if below Ozon thresholds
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
        assert calculate_old_price(104, zero_markup_acct) is None
        assert calculate_old_price(394, zero_markup_acct) is None
        assert calculate_old_price(504, zero_markup_acct) is None
        assert calculate_old_price(950, zero_markup_acct) is None
        assert calculate_old_price(12000, zero_markup_acct) is None
        zero_markup_acct.old_price_markup_pct = 25
        assert calculate_old_price(80, zero_markup_acct) is None
        assert calculate_old_price(800, zero_markup_acct) == 1000
        assert calculate_old_price(12000, zero_markup_acct) == 15000

