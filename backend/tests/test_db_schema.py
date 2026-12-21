"""Tests for SQLAlchemy 2.0 models, initial Alembic migration, constraints, and PG DDL."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import event, inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.schema import CreateIndex, CreateTable

from backend.tests.factories import migrate_without_catalog_seed
from backend.config import PROJECT_ROOT
from backend.db import (
    AiUsageLog,
    Alias,
    BackgroundJob,
    Base,
    BookDetails,
    CategoryProfile,
    Item,
    ItemIsbn,
    ItemPhoto,
    ItemRawSnapshot,
    OzonAccount,
    OzonCategoryAttribute,
    OzonDictionaryCache,
    OzonDictionaryMiss,
    OzonListing,
    SkuAllocation,
    SkuCounter,
    SkuHistory,
    User,
    WorkLog,
    include_alembic_name,
    is_sqlite_fts_shadow_or_table,
)

EXPECTED_TABLES: set[str] = {
    "users",
    "items",
    "book_details",
    "item_isbns",
    "item_raw_snapshots",
    "item_photos",
    "ozon_accounts",
    "ozon_listings",
    "sku_counters",
    "sku_allocations",
    "sku_history",
    "category_profiles",
    "ozon_category_attributes",
    "ozon_dictionary_cache",
    "ozon_dictionary_misses",
    "aliases",
    "background_jobs",
    "work_log",
    "ai_usage_log",
}


def _make_alembic_config(db_url: str) -> Config:
    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.attributes["configure_logger"] = False
    cfg.set_main_option(
        "script_location",
        str(PROJECT_ROOT / "backend" / "db" / "migrations"),
    )
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def _enable_sqlite_fk(dbapi_conn: Any, _conn_record: Any) -> None:
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


@pytest.fixture()
async def migrated_session_factory(
    tmp_path: Path,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Yield an isolated database with the full schema and no Ozon seed data."""
    db_path = tmp_path / "nested_data" / "test_app.db"
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    cfg = _make_alembic_config(db_url)
    # These tests install their own accounts, categories and attribute fixtures.
    migrate_without_catalog_seed(cfg)
    assert db_path.is_file(), "Alembic should auto-create nested SQLite directory and DB file"

    engine: AsyncEngine = create_async_engine(db_url)
    event.listen(engine.sync_engine, "connect", _enable_sqlite_fk)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        yield factory
    finally:
        await engine.dispose()


def test_alembic_upgrade_downgrade_cycle_and_zero_metadata_drift(
    tmp_path: Path,
) -> None:
    """`upgrade head` -> `downgrade base` -> `upgrade head` leaves zero schema drift."""
    db_path = tmp_path / "clean_dir" / "app.db"
    db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
    cfg = _make_alembic_config(db_url)

    assert set(Base.metadata.tables.keys()) == EXPECTED_TABLES

    # 1. Initial upgrade on non-existent parent directory
    command.upgrade(cfg, "head")
    assert db_path.is_file()

    sync_engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with sync_engine.connect() as conn:
            all_db_tables = set(inspect(conn).get_table_names()) - {"alembic_version"}
            assert "items_fts" in all_db_tables
            orm_tables_after_up = {
                t for t in all_db_tables if not is_sqlite_fts_shadow_or_table(t)
            }
            assert orm_tables_after_up == EXPECTED_TABLES

            migration_ctx = MigrationContext.configure(
                conn,
                opts={
                    "include_name": include_alembic_name,
                    "compare_type": True,
                    "compare_server_default": True,
                    "render_as_batch": True,
                },
            )
            diffs = compare_metadata(migration_ctx, Base.metadata)
            assert diffs == [], f"Schema drift between models.py and migration: {diffs}"

        # 2. Full downgrade back to base
        command.downgrade(cfg, "base")
        with sync_engine.connect() as conn:
            remaining = set(inspect(conn).get_table_names()) - {"alembic_version"}
            assert remaining == set()

        # 3. Clean re-upgrade to head
        command.upgrade(cfg, "head")
        with sync_engine.connect() as conn:
            re_up_all = set(inspect(conn).get_table_names()) - {"alembic_version"}
            assert "items_fts" in re_up_all
            re_up_tables = {
                t for t in re_up_all if not is_sqlite_fts_shadow_or_table(t)
            }
            assert re_up_tables == EXPECTED_TABLES
    finally:
        sync_engine.dispose()


@pytest.mark.parametrize("with_object_override", [False, True], ids=["legacy-only", "mixed"])
def test_intake_migration_preserves_legacy_sku_override(
    tmp_path: Path, with_object_override: bool,
) -> None:
    db_path = tmp_path / "intake.db"
    cfg = _make_alembic_config(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "0007_modern_book_type")

    overrides: dict[str, Any] = {"BK": "BK"}
    if with_object_override:
        overrides["MG"] = {
            "sku_code": "MG",
            "field_rules_json": {
                "pages": {"required_at_intake": False, "requirement": "shop_required"},
            },
        }

    accounts = OzonAccount.__table__
    profiles = CategoryProfile.__table__
    test_account = (accounts.c.code == "TS") & accounts.c.is_test.is_(True)
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            updated = conn.execute(
                accounts.update().where(test_account).values(profile_overrides_json=overrides)
            )
            assert updated.rowcount == 1

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            assert MigrationContext.configure(conn).get_current_revision() == (
                ScriptDirectory.from_config(cfg).get_current_head()
            )
            stored = conn.execute(
                sa.select(accounts.c.profile_overrides_json).where(test_account)
            ).scalar_one()
            profile_rows = conn.execute(
                sa.select(profiles.c.category_code, profiles.c.field_rules_json)
            ).all()
    finally:
        engine.dispose()

    if with_object_override:
        overrides["MG"]["field_rules_json"]["pages"]["required_at_intake"] = True
    assert stored == overrides

    physical = {"length_mm", "width_mm", "height_mm", "weight_g", "price"}
    printed = physical | {"pages", "9356", "10755"}
    assert {
        code: {field for field, rule in rules.items() if rule.get("required_at_intake")}
        for code, rules in profile_rows
    } == {"BK": printed, "MG": printed, "CD": physical, "CS": physical, "VN": physical}


def test_shift_activity_migration_backfills_studio_items_without_imported_catalog(
    tmp_path: Path,
) -> None:
    """0010_shift_activity_at preserves working Studio items and keeps imported Ozon catalog NULL."""
    db_path = tmp_path / "shift_activity_copy.db"
    cfg = _make_alembic_config(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "0009_publication")

    old_t = datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC)
    today_t1 = datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC)
    today_t2 = datetime(2026, 12, 18, 9, 0, 0, tzinfo=UTC)
    today_t3 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC)
    sync_t = datetime(2026, 12, 18, 11, 0, 0, tzinfo=UTC)
    today_t5 = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            user_id = conn.execute(sa.text("SELECT id FROM users LIMIT 1")).scalar_one()
            account_id = conn.execute(
                sa.text("SELECT id FROM ozon_accounts WHERE code = 'TS' LIMIT 1")
            ).scalar_one()

            def insert_item(
                item_id: str,
                *,
                workflow_status: str,
                updated_at: datetime,
                ozon_product_id: int | None,
                ozon_status: str,
                offer_id: str | None = None,
                field_meta: str = "{}",
            ) -> None:
                conn.execute(
                    sa.text(
                        "INSERT INTO items ("
                        "id, category_code, title, defect_chips_json, manual_locks_json, "
                        "field_meta_json, workflow_status, extra_attributes_json, search_text, "
                        "version, created_by, created_at, updated_at"
                        ") VALUES ("
                        ":id, 'BK', :title, '[]', '[]', :meta, :status, '{}', '', 1, :uid, :created, :updated"
                        ")"
                    ),
                    {
                        "id": item_id,
                        "title": item_id,
                        "meta": field_meta,
                        "status": workflow_status,
                        "uid": user_id,
                        "created": updated_at.replace(tzinfo=None).isoformat(sep=" "),
                        "updated": updated_at.replace(tzinfo=None).isoformat(sep=" "),
                    },
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO ozon_listings ("
                        "item_id, account_id, ozon_product_id, offer_id, ozon_status, restore_stage, created_at, updated_at"
                        ") VALUES ("
                        ":iid, :aid, :pid, :offer, :ostatus, 'none', :ts, :ts"
                        ")"
                    ),
                    {
                        "iid": item_id,
                        "aid": account_id,
                        "pid": ozon_product_id,
                        "offer": offer_id,
                        "ostatus": ozon_status,
                        "ts": updated_at.replace(tzinfo=None).isoformat(sep=" "),
                    },
                )

            # 1-3. Purely imported Ozon catalog cards synced today -> must stay NULL
            insert_item("imp-ready", workflow_status="ready", updated_at=sync_t, ozon_product_id=101, ozon_status="active", offer_id="IMP1")
            conn.execute(
                sa.text(
                    "INSERT INTO item_photos (id, item_id, remote_url, photo_role, sort_order, is_cover, created_at) "
                    "VALUES ('ph-remote', 'imp-ready', 'https://ir.ozone.ru/1.jpg', 'ozon_remote', 0, 1, :ts)"
                ),
                {"ts": sync_t.replace(tzinfo=None).isoformat(sep=" ")},
            )
            insert_item("imp-photos", workflow_status="ozon_needs_photos", updated_at=sync_t, ozon_product_id=102, ozon_status="active", offer_id="IMP2")
            insert_item("imp-arch", workflow_status="archived", updated_at=sync_t, ozon_product_id=103, ozon_status="archived", offer_id="IMP3")

            # 4. Local un-uploaded draft -> shift_activity_at = updated_at
            insert_item("local-draft", workflow_status="draft", updated_at=today_t1, ozon_product_id=None, ozon_status="draft")

            # 5. Archived card taken into restoration (workflow_status='review') -> updated_at
            insert_item(
                "arch-review", workflow_status="review", updated_at=today_t2, ozon_product_id=104,
                ozon_status="archived", offer_id="IMP4", field_meta='{"restoration": {"from_archive": true}}',
            )

            # 6. Uploaded today and then refreshed by Ozon sync -> shift_activity_at = work_log.created_at (today_t3)
            insert_item("uploaded-today", workflow_status="ozon_needs_photos", updated_at=sync_t, ozon_product_id=105, ozon_status="active", offer_id="TSBK00001")
            conn.execute(
                sa.text(
                    "INSERT INTO work_log (user_id, item_id, account_id, operation_type, offer_id, created_at) "
                    "VALUES (:uid, 'uploaded-today', :aid, 'create', 'TSBK00001', :ts)"
                ),
                {"uid": user_id, "aid": account_id, "ts": today_t3.replace(tzinfo=None).isoformat(sep=" ")},
            )

            # 7. Uploaded 8 days ago, refreshed by Ozon sync today -> shift_activity_at = old_t (NOT sync_t!)
            insert_item("uploaded-old", workflow_status="ready", updated_at=sync_t, ozon_product_id=106, ozon_status="active", offer_id="TSBK00002")
            conn.execute(
                sa.text(
                    "INSERT INTO work_log (user_id, item_id, account_id, operation_type, offer_id, created_at) "
                    "VALUES (:uid, 'uploaded-old', :aid, 'create', 'TSBK00002', :ts)"
                ),
                {"uid": user_id, "aid": account_id, "ts": old_t.replace(tzinfo=None).isoformat(sep=" ")},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO item_photos (id, item_id, local_path, photo_role, sort_order, is_cover, created_at) "
                    "VALUES ('ph-local', 'uploaded-old', 'uploads/2026-12/ph-local/orig.jpg', 'raw_source', 0, 1, :ts)"
                ),
                {"ts": old_t.replace(tzinfo=None).isoformat(sep=" ")},
            )

            # 8. Imported card with local unpublished manual edit -> updated_at
            insert_item(
                "imp-edited", workflow_status="ready", updated_at=today_t5, ozon_product_id=107,
                ozon_status="active", offer_id="IMP7", field_meta='{"has_unpublished_changes": true}',
            )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            indexes = {idx["name"] for idx in inspect(conn).get_indexes("items")}
            assert "ix_items_deleted_shift_activity" in indexes
            rows = dict(
                conn.execute(sa.text("SELECT id, shift_activity_at FROM items")).all()
            )

        assert rows["imp-ready"] is None
        assert rows["imp-photos"] is None
        assert rows["imp-arch"] is None
        assert rows["local-draft"] == today_t1.replace(tzinfo=None).isoformat(sep=" ")
        assert rows["arch-review"] == today_t2.replace(tzinfo=None).isoformat(sep=" ")
        assert rows["uploaded-today"] == today_t3.replace(tzinfo=None).isoformat(sep=" ")
        assert rows["uploaded-old"] == old_t.replace(tzinfo=None).isoformat(sep=" ")
        assert rows["imp-edited"] == today_t5.replace(tzinfo=None).isoformat(sep=" ")

        # Verify clean downgrade to 0009_publication and re-upgrade to head
        command.downgrade(cfg, "0009_publication")
        with engine.connect() as conn:
            cols = {col["name"] for col in inspect(conn).get_columns("items")}
            assert "shift_activity_at" not in cols
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_shift_activity_migration_preserves_fresh_unpublished_edits_without_sync_leakage(
    tmp_path: Path,
) -> None:
    """0010_shift_activity_at keeps fresh post-sync manual edits on published cards and blocks sync leakage."""
    db_path = tmp_path / "shift_activity_unpublished.db"
    cfg = _make_alembic_config(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "0009_publication")

    old_t = datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC)
    yesterday_t = datetime(2026, 12, 17, 15, 0, 0, tzinfo=UTC)
    sync_early_t = datetime(2026, 12, 18, 8, 0, 0, tzinfo=UTC)
    sync_t = datetime(2026, 12, 18, 11, 0, 0, 100000, tzinfo=UTC)
    sync_item_t = datetime(2026, 12, 18, 11, 0, 0, 102000, tzinfo=UTC)
    sync_listing_t = datetime(2026, 12, 18, 11, 0, 0, 104000, tzinfo=UTC)
    edit_today_t = datetime(2026, 12, 18, 14, 0, 0, tzinfo=UTC)

    def fmt(dt: datetime | None) -> str | None:
        return None if dt is None else dt.replace(tzinfo=None).isoformat(sep=" ")

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            user_id = conn.execute(sa.text("SELECT id FROM users LIMIT 1")).scalar_one()
            account_id = conn.execute(
                sa.text("SELECT id FROM ozon_accounts WHERE code = 'TS' LIMIT 1")
            ).scalar_one()

            def seed_card(
                item_id: str,
                *,
                ozon_product_id: int,
                offer_id: str,
                item_updated_at: datetime,
                listing_synced_at: datetime | None,
                listing_updated_at: datetime,
                work_log_at: datetime | None = None,
                field_meta: str = '{"has_unpublished_changes": true}',
            ) -> None:
                conn.execute(
                    sa.text(
                        "INSERT INTO items ("
                        "id, category_code, title, defect_chips_json, manual_locks_json, "
                        "field_meta_json, workflow_status, extra_attributes_json, search_text, "
                        "version, created_by, created_at, updated_at"
                        ") VALUES ("
                        ":id, 'BK', :title, '[]', '[]', :meta, 'ready', '{}', '', 2, :uid, :created, :updated"
                        ")"
                    ),
                    {
                        "id": item_id,
                        "title": item_id,
                        "meta": field_meta,
                        "uid": user_id,
                        "created": fmt(old_t),
                        "updated": fmt(item_updated_at),
                    },
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO ozon_listings ("
                        "item_id, account_id, ozon_product_id, offer_id, ozon_status, restore_stage, "
                        "synced_at, created_at, updated_at"
                        ") VALUES ("
                        ":iid, :aid, :pid, :offer, 'active', 'none', :synced, :created, :updated"
                        ")"
                    ),
                    {
                        "iid": item_id,
                        "aid": account_id,
                        "pid": ozon_product_id,
                        "offer": offer_id,
                        "synced": fmt(listing_synced_at),
                        "created": fmt(old_t),
                        "updated": fmt(listing_updated_at),
                    },
                )
                if work_log_at is not None:
                    conn.execute(
                        sa.text(
                            "INSERT INTO work_log (user_id, item_id, account_id, operation_type, offer_id, created_at) "
                            "VALUES (:uid, :iid, :aid, 'create', :offer, :ts)"
                        ),
                        {"uid": user_id, "iid": item_id, "aid": account_id, "offer": offer_id, "ts": fmt(work_log_at)},
                    )

            # 1. Reproduction: published Dec 10, manually edited Dec 18 (no newer sync) -> Dec 18
            seed_card(
                "pub-edited-today",
                ozon_product_id=201,
                offer_id="TSBK00201",
                item_updated_at=edit_today_t,
                listing_synced_at=old_t,
                listing_updated_at=old_t,
                work_log_at=old_t,
            )
            # 2. Published Dec 10, synced Dec 18 11:00, then manually edited Dec 18 14:00 -> Dec 18 14:00
            seed_card(
                "pub-synced-then-edited",
                ozon_product_id=202,
                offer_id="TSBK00202",
                item_updated_at=edit_today_t,
                listing_synced_at=sync_t,
                listing_updated_at=sync_listing_t,
                work_log_at=old_t,
            )
            # 3. Published Dec 10, edited yesterday Dec 17, synced today without status change -> stays Dec 10
            seed_card(
                "pub-edited-yesterday-synced-today",
                ozon_product_id=203,
                offer_id="TSBK00203",
                item_updated_at=yesterday_t,
                listing_synced_at=sync_t,
                listing_updated_at=sync_listing_t,
                work_log_at=old_t,
            )
            # 4. Published Dec 10, edited yesterday, today's sync changed workflow_status -> stays Dec 10
            seed_card(
                "pub-edited-yesterday-status-sync",
                ozon_product_id=204,
                offer_id="TSBK00204",
                item_updated_at=sync_item_t,
                listing_synced_at=sync_t,
                listing_updated_at=sync_listing_t,
                work_log_at=old_t,
            )
            # 5. Published Dec 10, edited yesterday, early sync changed status + later sync didn't -> stays Dec 10
            seed_card(
                "pub-double-sync-today",
                ozon_product_id=205,
                offer_id="TSBK00205",
                item_updated_at=sync_early_t,
                listing_synced_at=sync_t,
                listing_updated_at=sync_listing_t,
                work_log_at=old_t,
            )
            # 6. Imported card (no work_log), edited yesterday, today's sync changed status -> stays NULL
            seed_card(
                "imp-edited-yesterday-status-sync",
                ozon_product_id=206,
                offer_id="IMP206",
                item_updated_at=sync_item_t,
                listing_synced_at=sync_t,
                listing_updated_at=sync_listing_t,
                work_log_at=None,
            )
            # 7. Never move shift_activity_at backwards if work_log is newer than item.updated_at
            seed_card(
                "pub-worklog-newer",
                ozon_product_id=207,
                offer_id="TSBK00207",
                item_updated_at=yesterday_t,
                listing_synced_at=None,
                listing_updated_at=yesterday_t,
                work_log_at=edit_today_t,
            )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            rows = dict(
                conn.execute(sa.text("SELECT id, shift_activity_at FROM items")).all()
            )

        assert rows["pub-edited-today"] == fmt(edit_today_t)
        assert rows["pub-synced-then-edited"] == fmt(edit_today_t)
        assert rows["pub-edited-yesterday-synced-today"] == fmt(old_t)
        assert rows["pub-edited-yesterday-status-sync"] == fmt(old_t)
        assert rows["pub-double-sync-today"] == fmt(old_t)
        assert rows["imp-edited-yesterday-status-sync"] is None
        assert rows["pub-worklog-newer"] == fmt(edit_today_t)
    finally:
        engine.dispose()


def test_annotation_defect_warning_migration_preserves_profiles_and_defaults_empty(
    tmp_path: Path,
) -> None:
    """0011_annotation_defect_warning upgrades existing profiles cleanly and supports downgrade."""
    db_path = tmp_path / "defect_warning_copy.db"
    cfg = _make_alembic_config(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "0010_shift_activity_at")

    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE category_profiles SET annotation_template = :tpl WHERE category_code = 'BK'"
                ),
                {"tpl": "{annotation_plot}\n\nПодвал"},
            )

        command.upgrade(cfg, "head")

        with engine.connect() as conn:
            cols = {col["name"] for col in inspect(conn).get_columns("category_profiles")}
            assert "annotation_defect_warning" in cols
            rows = dict(
                conn.execute(
                    sa.text(
                        "SELECT category_code, annotation_defect_warning FROM category_profiles"
                    )
                ).all()
            )
            bk_template = conn.execute(
                sa.text("SELECT annotation_template FROM category_profiles WHERE category_code = 'BK'")
            ).scalar_one()

        assert rows == {"BK": "", "MG": "", "VN": "", "CS": "", "CD": ""}
        assert bk_template == "{annotation_plot}\n\nПодвал"

        command.downgrade(cfg, "0010_shift_activity_at")
        with engine.connect() as conn:
            cols = {col["name"] for col in inspect(conn).get_columns("category_profiles")}
            assert "annotation_defect_warning" not in cols
        command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def test_postgresql_ddl_compilation_portability() -> None:
    """All 19 tables and indexes compile cleanly for PostgreSQL (BIGINT, TIMESTAMPTZ, partial WHERE)."""
    pg_dialect = postgresql.dialect()
    compiled_tables: dict[str, str] = {}
    compiled_indexes: dict[str, str] = {}

    for table_name, table in Base.metadata.tables.items():
        compiled_tables[table_name] = str(CreateTable(table).compile(dialect=pg_dialect))
        for idx in table.indexes:
            compiled_indexes[idx.name or ""] = str(
                CreateIndex(idx).compile(dialect=pg_dialect)
            )

    assert set(compiled_tables.keys()) == EXPECTED_TABLES

    # 64-bit external Ozon IDs must compile as BIGINT on PostgreSQL
    listings_ddl = compiled_tables["ozon_listings"]
    assert "ozon_product_id BIGINT" in listings_ddl
    assert "last_task_id BIGINT" in listings_ddl
    assert "ozon_category_id BIGINT" in listings_ddl
    assert "ozon_type_id BIGINT" in listings_ddl
    assert "TIMESTAMP WITH TIME ZONE" in listings_ddl

    attrs_ddl = compiled_tables["ozon_category_attributes"]
    assert "dictionary_id BIGINT" in attrs_ddl
    assert "attribute_complex_id BIGINT" in attrs_ddl

    items_ddl = compiled_tables["items"]
    assert "shift_activity_at TIMESTAMP WITH TIME ZONE" in items_ddl

    profiles_ddl = compiled_tables["category_profiles"]
    assert "annotation_defect_warning TEXT DEFAULT '' NOT NULL" in profiles_ddl
    assert "ix_items_deleted_shift_activity" in compiled_indexes
    assert (
        "CREATE INDEX ix_items_deleted_shift_activity ON items (deleted_at, shift_activity_at)"
        == compiled_indexes["ix_items_deleted_shift_activity"]
    )

    # Both partial unique indexes on background_jobs must preserve WHERE on PostgreSQL
    item_idx_ddl = compiled_indexes["uq_background_jobs_active_item"]
    assert "CREATE UNIQUE INDEX uq_background_jobs_active_item" in item_idx_ddl
    assert "WHERE item_id IS NOT NULL AND status IN ('queued', 'running')" in item_idx_ddl

    acct_idx_ddl = compiled_indexes["uq_background_jobs_active_account"]
    assert "CREATE UNIQUE INDEX uq_background_jobs_active_account" in acct_idx_ddl
    assert (
        "WHERE item_id IS NULL AND account_id IS NOT NULL AND status IN ('queued', 'running')"
        in acct_idx_ddl
    )


async def test_background_jobs_partial_unique_indexes(
    migrated_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Active background_jobs enforce partial uniqueness per item and per account."""
    async with migrated_session_factory() as session:
        user = User(name="Анна", role="manager")
        account_1 = OzonAccount(
            code="TS",
            name="Тестовый кабинет",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
        )
        account_2 = OzonAccount(
            code="MN",
            name="Основной кабинет",
            is_test=False,
            client_id_env="OZON_MAIN_CLIENT_ID",
            api_key_env="OZON_MAIN_API_KEY",
        )
        item = Item(category_code="BK", title="Мастер и Маргарита")
        session.add_all([user, account_1, account_2, item])
        await session.commit()

        # 1. Item-scoped active job partial unique index
        job_1 = BackgroundJob(
            job_type="recognize_item",
            item_id=item.id,
            account_id=account_1.id,
            triggered_by_user_id=user.id,
            payload_json={"photos_hash": "abc123"},
            status="queued",
        )
        session.add(job_1)
        await session.commit()

        # Duplicate active (running) job of same job_type for same item must fail
        async with migrated_session_factory() as dup_session:
            dup_item_job = BackgroundJob(
                job_type="recognize_item",
                item_id=item.id,
                status="running",
            )
            dup_session.add(dup_item_job)
            with pytest.raises(IntegrityError):
                await dup_session.commit()

        # Different job_type on same item is allowed concurrently
        other_type_job = BackgroundJob(
            job_type="ozon_poll_task",
            item_id=item.id,
            account_id=account_1.id,
            status="queued",
        )
        session.add(other_type_job)
        await session.commit()

        # Once job_1 finishes/cancels, another recognize_item job on same item is allowed
        job_1.status = "cancelled"
        await session.commit()

        requeued_item_job = BackgroundJob(
            job_type="recognize_item",
            item_id=item.id,
            triggered_by_user_id=user.id,
            payload_json={"photos_hash": "def456"},
            status="running",
        )
        session.add(requeued_item_job)
        await session.commit()

        # 2. Account-scoped active job partial unique index (e.g. ozon_catalog_sync, item_id=None)
        sync_job_1 = BackgroundJob(
            job_type="ozon_catalog_sync",
            item_id=None,
            account_id=account_1.id,
            triggered_by_user_id=user.id,
            status="running",
        )
        session.add(sync_job_1)
        await session.commit()

        # Second active sync on same account must fail
        async with migrated_session_factory() as dup_sync_session:
            dup_sync = BackgroundJob(
                job_type="ozon_catalog_sync",
                item_id=None,
                account_id=account_1.id,
                status="queued",
            )
            dup_sync_session.add(dup_sync)
            with pytest.raises(IntegrityError):
                await dup_sync_session.commit()

        # Active sync on a DIFFERENT account is allowed concurrently
        sync_job_other_acct = BackgroundJob(
            job_type="ozon_catalog_sync",
            item_id=None,
            account_id=account_2.id,
            status="queued",
        )
        session.add(sync_job_other_acct)
        await session.commit()

        # Once sync_job_1 completes, a new sync on account_1 is allowed
        sync_job_1.status = "done"
        await session.commit()

        sync_job_1_again = BackgroundJob(
            job_type="ozon_catalog_sync",
            item_id=None,
            account_id=account_1.id,
            status="queued",
        )
        session.add(sync_job_1_again)
        await session.commit()


async def test_ozon_listings_constraints_and_64bit_ids(
    migrated_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """ozon_listings allows multiple NULL offer_ids, blocks duplicates/empty strings, stores int64."""
    async with migrated_session_factory() as session:
        account = OzonAccount(
            code="TS",
            name="Тестовый",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
        )
        item_a = Item(category_code="BK", title="Книга А")
        item_b = Item(category_code="BK", title="Книга Б")
        session.add_all([account, item_a, item_b])
        await session.commit()

        # Multiple drafts with offer_id=None in the same account are allowed
        listing_a = OzonListing(
            item_id=item_a.id,
            account_id=account.id,
            offer_id=None,
            ozon_product_id=7_260_026_149,
            last_task_id=6_213_765_066,
            ozon_category_id=200001485,
            ozon_type_id=971445087,
            ozon_barcodes_json=["OZN7260026149"],
            last_pushed_template_url="https://example.com/template.jpg",
            last_pushed_template_cdn_url="https://ir.ozone.ru/s3/multimedia-1/wc1000/1.jpg",
            restore_stage="attributes_submitted",
        )
        listing_b = OzonListing(
            item_id=item_b.id,
            account_id=account.id,
            offer_id=None,
        )
        session.add_all([listing_a, listing_b])
        await session.commit()

        loaded = await session.get(OzonListing, listing_a.id)
        assert loaded is not None
        assert loaded.ozon_product_id == 7_260_026_149
        assert loaded.last_task_id == 6_213_765_066
        assert loaded.ozon_barcodes_json == ["OZN7260026149"]
        assert loaded.last_pushed_template_cdn_url == (
            "https://ir.ozone.ru/s3/multimedia-1/wc1000/1.jpg"
        )
        assert loaded.restore_stage == "attributes_submitted"
        assert loaded.created_at.tzinfo == UTC

        # Assign offer_id to listing_a
        listing_a.offer_id = "TSBK00001"
        await session.commit()

    # Duplicate non-null (account_id, offer_id) must fail
    async with migrated_session_factory() as dup_offer_session:
        b_listing = await dup_offer_session.get(OzonListing, listing_b.id)
        assert b_listing is not None
        b_listing.offer_id = "TSBK00001"
        with pytest.raises(IntegrityError):
            await dup_offer_session.commit()

    # Empty string offer_id="" must fail CHECK constraint
    async with migrated_session_factory() as empty_offer_session:
        item_c = Item(category_code="BK")
        empty_offer_session.add(item_c)
        await empty_offer_session.flush()
        bad_listing = OzonListing(
            item_id=item_c.id,
            account_id=account.id,
            offer_id="",
        )
        empty_offer_session.add(bad_listing)
        with pytest.raises(IntegrityError):
            await empty_offer_session.commit()

    # Invalid restore_stage (e.g. legacy order/typo) must fail CHECK constraint
    async with migrated_session_factory() as bad_stage_session:
        item_d = Item(category_code="BK")
        bad_stage_session.add(item_d)
        await bad_stage_session.flush()
        bad_stage = OzonListing(
            item_id=item_d.id,
            account_id=account.id,
            restore_stage="invalid_stage",
        )
        bad_stage_session.add(bad_stage)
        with pytest.raises(IntegrityError):
            await bad_stage_session.commit()


async def test_sku_counters_allocations_and_account_profile_fields(
    migrated_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """sku_counters PK (account_id, category_code), pool bounds, and burned SKU retention."""
    async with migrated_session_factory() as session:
        account_ts = OzonAccount(
            code="TS",
            name="Тестовый",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
            profile_overrides_json={"CS": {"sku_code": "MC"}},
        )
        account_mn = OzonAccount(
            code="MN",
            name="Основной",
            is_test=False,
            client_id_env="OZON_MAIN_CLIENT_ID",
            api_key_env="OZON_MAIN_API_KEY",
        )
        profile_bk = CategoryProfile(
            category_code="BK",
            sku_code="BK",
            display_name="Книги",
            ozon_category_id=200001485,
            ozon_type_id=971445087,
            epoch_rules_json={
                "default_category_id": 200001485,
                "antique_max_year": 1941,
                "modern_min_year": 2011,
            },
            subtype_profiles_json={},
            field_rules_json={"year": {"level": "shop_recommended"}},
            annotation_use_br=False,
        )
        profile_cs = CategoryProfile(
            category_code="CS",
            sku_code="MC",
            display_name="Аудиокассеты",
            ozon_category_id=46590429,
            ozon_type_id=392547272,
            subtype_profiles_json={
                "CS_blank": {"ozon_category_id": 17028647, "ozon_type_id": 970892542}
            },
            annotation_use_br=True,
        )
        session.add_all([account_ts, account_mn, profile_bk, profile_cs])
        await session.commit()

        # Verify ADR-016 defaults on OzonAccount
        assert account_ts.vat_rate == "0"
        assert account_ts.auto_action_enabled == "DISABLED"
        assert account_ts.auto_generate_barcode is False
        assert account_ts.old_price_markup_pct == 20
        assert account_ts.old_price_low_threshold_rub == 400
        assert account_ts.old_price_min_diff_rub == 21
        assert account_ts.old_price_min_discount_pct == pytest.approx(5.0)
        assert account_ts.old_price_high_threshold_rub == 10000
        assert account_ts.old_price_high_min_diff_rub == 501

        # Composite PK (account_id, category_code) supports multiple categories & accounts
        c1 = SkuCounter(
            account_id=account_ts.id,
            category_code="BK",
            last_number=100,
            pool_mode_enabled=True,
            pool_start=101,
            pool_end=120,
        )
        c2 = SkuCounter(
            account_id=account_ts.id,
            category_code="CS",
            last_number=0,
        )
        c3 = SkuCounter(
            account_id=account_mn.id,
            category_code="BK",
            last_number=500,
        )
        session.add_all([c1, c2, c3])
        await session.commit()

        # Burned SKU allocation survives item deletion (ON DELETE SET NULL)
        temp_item = Item(category_code="BK", title="Черновик")
        session.add(temp_item)
        await session.flush()

        alloc = SkuAllocation(
            account_id=account_ts.id,
            category_code="BK",
            offer_id="TSBK00101",
            number=101,
            item_id=temp_item.id,
            allocation_reason="new",
        )
        history = SkuHistory(
            item_id=temp_item.id,
            account_id=account_ts.id,
            old_offer_id="LEGACY-99",
            new_offer_id="TSBK00101",
        )
        session.add_all([alloc, history])
        await session.commit()
        alloc_id = alloc.id
        account_ts_id = account_ts.id

        await session.delete(temp_item)
        await session.commit()

    async with migrated_session_factory() as verify_session:
        kept_alloc = await verify_session.get(SkuAllocation, alloc_id)
        assert kept_alloc is not None
        assert kept_alloc.offer_id == "TSBK00101"
        assert kept_alloc.item_id is None

    # Invalid pool bounds (pool_end < pool_start) must fail CHECK constraint
    async with migrated_session_factory() as bad_pool_session:
        counter = await bad_pool_session.get(SkuCounter, (account_ts_id, "CS"))
        assert counter is not None
        counter.pool_start = 50
        counter.pool_end = 40
        with pytest.raises(IntegrityError):
            await bad_pool_session.commit()


async def test_ozon_type_id_composite_keys_for_attributes_dictionaries_and_aliases(
    migrated_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Subtypes sharing ozon_category_id (46590429: VN vs CD vs CD_film) never collide."""
    async with migrated_session_factory() as session:
        # Attribute 9300 ("Тип носителя") is is_aspect=True in CD (392547272)
        # and is_aspect=False in CD_film (392638730) within the same category 46590429!
        attr_cd = OzonCategoryAttribute(
            ozon_category_id=46590429,
            ozon_type_id=392547272,
            attribute_id=9300,
            name="Тип носителя",
            attr_type="String",
            is_required=False,
            is_collection=True,
            max_value_count=5,
            is_aspect=True,
            category_dependent=True,
            attribute_complex_id=0,
            complex_is_collection=False,
            dictionary_id=5035,
        )
        attr_film = OzonCategoryAttribute(
            ozon_category_id=46590429,
            ozon_type_id=392638730,
            attribute_id=9300,
            name="Тип носителя",
            attr_type="String",
            is_required=False,
            is_collection=True,
            max_value_count=5,
            is_aspect=False,
            category_dependent=True,
            attribute_complex_id=0,
            complex_is_collection=False,
            dictionary_id=5035,
        )

        # Dictionary cache with has_picture and used_in_shop + separate 7 vs 85 publisher IDs
        cache_brand = OzonDictionaryCache(
            ozon_category_id=200001485,
            ozon_type_id=971445087,
            attribute_id=85,
            dictionary_value_id=972978037,
            value_text="ДЕТГИЗ",
            normalized_text="детгиз",
            has_picture=False,
            used_in_shop=True,
        )
        cache_pub = OzonDictionaryCache(
            ozon_category_id=200001485,
            ozon_type_id=971445087,
            attribute_id=7,
            dictionary_value_id=426074,
            value_text="ДЕТГИЗ",
            normalized_text="детгиз",
            has_picture=False,
            used_in_shop=True,
        )
        cache_author_canonical = OzonDictionaryCache(
            ozon_category_id=200001485,
            ozon_type_id=971445087,
            attribute_id=105,
            dictionary_value_id=567390,
            value_text="Пушкин Александр Сергеевич",
            normalized_text="пушкин александр сергеевич",
            has_picture=True,
            used_in_shop=True,
        )

        # Aliases and misses isolated by (ozon_category_id, ozon_type_id, attribute_id, ...)
        alias_cd = Alias(
            ozon_category_id=46590429,
            ozon_type_id=392547272,
            attribute_id=9300,
            normalized_source_text="кассета",
            dictionary_value_id=61571,
            resolved_text="Audio MC (кассета)",
        )
        alias_film = Alias(
            ozon_category_id=46590429,
            ozon_type_id=392638730,
            attribute_id=9300,
            normalized_source_text="кассета",
            dictionary_value_id=61574,
            resolved_text="VHS (видеокассета)",
        )
        miss_bk = OzonDictionaryMiss(
            ozon_category_id=200001485,
            ozon_type_id=971445087,
            attribute_id=7,
            normalized_query="редкое самиздат бюро",
        )
        miss_mg = OzonDictionaryMiss(
            ozon_category_id=200001485,
            ozon_type_id=971445088,
            attribute_id=7,
            normalized_query="редкое самиздат бюро",
        )

        session.add_all(
            [
                attr_cd,
                attr_film,
                cache_brand,
                cache_pub,
                cache_author_canonical,
                alias_cd,
                alias_film,
                miss_bk,
                miss_mg,
            ]
        )
        await session.commit()

        loaded_cd = await session.get(
            OzonCategoryAttribute,
            (46590429, 392547272, 9300),
        )
        loaded_film = await session.get(
            OzonCategoryAttribute,
            (46590429, 392638730, 9300),
        )
        assert loaded_cd is not None and loaded_cd.is_aspect is True
        assert loaded_film is not None and loaded_film.is_aspect is False

        loaded_author = await session.get(
            OzonDictionaryCache,
            (200001485, 971445087, 105, 567390),
        )
        assert loaded_author is not None
        assert loaded_author.has_picture is True
        assert loaded_author.used_in_shop is True

        loaded_alias_cd = await session.get(
            Alias,
            (46590429, 392547272, 9300, "кассета"),
        )
        loaded_alias_film = await session.get(
            Alias,
            (46590429, 392638730, 9300, "кассета"),
        )
        assert loaded_alias_cd is not None and loaded_alias_cd.dictionary_value_id == 61571
        assert (
            loaded_alias_film is not None
            and loaded_alias_film.dictionary_value_id == 61574
        )


async def test_neutral_core_bundle_isbns_photos_and_logs(
    migrated_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Neutral core supports bundle ISBNs, pages_breakdown_json, nullable item_photos, and logs."""
    async with migrated_session_factory() as session:
        user = User(name="Игорь", role="owner")
        account = OzonAccount(
            code="TS",
            name="Тестовый",
            is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID",
            api_key_env="OZON_TEST_API_KEY",
        )
        session.add_all([user, account])
        await session.flush()

        item = Item(
            category_code="BK",
            title="Собрание сочинений в 2 томах (дефект)",
            base_title="Собрание сочинений в 2 томах",
            price=1204,
            old_price=1505,
            length_mm=210,
            width_mm=145,
            height_mm=55,
            weight_g=920,
            is_bundle=True,
            bundle_count=2,
            defect_chips_json=["потёртости переплёта"],
            has_defect=True,
            manual_locks_json=["price"],
            field_meta_json={"publisher": {"status": "green", "dictionary_value_id": 426074}},
            created_by=user.id,
        )
        session.add(item)
        await session.flush()

        details = BookDetails(
            item_id=item.id,
            authors_json=["Булгаков Михаил Афанасьевич"],
            publisher="Художественная литература",
            year=1990,
            isbn_clean="9785280015005",
            isbn_formatted="978-5-280-01500-5",
            pages=1120,
            pages_breakdown_json=[544, 576],
            print_run=100000,
        )
        isbn_v1 = ItemIsbn(
            item_id=item.id,
            isbn_clean="9785280015005",
            isbn_formatted="978-5-280-01500-5",
            is_primary=True,
            source="barcode",
        )
        isbn_v2 = ItemIsbn(
            item_id=item.id,
            isbn_clean="9785280015012",
            isbn_formatted="978-5-280-01501-2",
            is_primary=False,
            source="ocr",
        )
        snapshot = ItemRawSnapshot(
            item_id=item.id,
            ai_raw_json={"title": "Собрание сочинений"},
            last_ai_photos_hash="f" * 64,
        )
        inbox_photo = ItemPhoto(
            item_id=None,  # Unassigned v2 Inbox photo supported out of the box
            local_path="uploads/2026-12/inbox-photo/orig.jpg",
            photo_role="raw_source",
            taken_at=datetime(2026, 12, 7, 10, 0, tzinfo=UTC),
        )
        bound_photo = ItemPhoto(
            item_id=item.id,
            local_path="uploads/2026-12/item-photo/orig.jpg",
            thumb_path="uploads/2026-12/item-photo/thumb.jpg",
            ai_path="uploads/2026-12/item-photo/ai.jpg",
            photo_role="raw_source",
            sort_order=0,
            sha256="a" * 64,
            is_cover=True,
        )
        work = WorkLog(
            user_id=user.id,
            item_id=item.id,
            account_id=account.id,
            operation_type="create",
            offer_id="TSBK00001",
        )
        ai_log = AiUsageLog(
            item_id=item.id,
            model="gemini-2.5-flash",
            prompt_tokens=1500,
            completion_tokens=320,
            estimated_cost_usd=0.00042,
            status="ok",
        )
        session.add_all(
            [details, isbn_v1, isbn_v2, snapshot, inbox_photo, bound_photo, work, ai_log]
        )
        await session.commit()

        assert inbox_photo.item_id is None
        assert details.pages_breakdown_json == [544, 576]

        # Duplicate ISBN on the same item must fail UNIQUE(item_id, isbn_clean)
        async with migrated_session_factory() as dup_isbn_session:
            dup_isbn = ItemIsbn(
                item_id=item.id,
                isbn_clean="9785280015005",
                source="manual",
            )
            dup_isbn_session.add(dup_isbn)
            with pytest.raises(IntegrityError):
                await dup_isbn_session.commit()

        # Deleting item cascades 1:1 details/snapshots/isbns while keeping photos (SET NULL)
        deleted_item_id = item.id
        bound_photo_id = bound_photo.id
        await session.delete(item)
        await session.commit()

    async with migrated_session_factory() as verify_session:
        assert await verify_session.get(BookDetails, deleted_item_id) is None
        assert await verify_session.get(ItemRawSnapshot, deleted_item_id) is None
        kept_photo = await verify_session.get(ItemPhoto, bound_photo_id)
        assert kept_photo is not None
        assert kept_photo.item_id is None


def test_old_price_default_migration_preserves_selected_markup(tmp_path: Path) -> None:
    db_path = tmp_path / "old_price.db"
    cfg = _make_alembic_config(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "0011_annotation_defect_warning")
    engine = sa.create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("UPDATE ozon_accounts SET old_price_markup_pct = 35 WHERE code = 'TS'"))
        for migrate, revision, expected in (
            (command.upgrade, "0012_old_price_default", "20"),
            (command.downgrade, "0011_annotation_defect_warning", "25"),
            (command.upgrade, "head", "20"),
        ):
            migrate(cfg, revision)
            with engine.connect() as conn:
                col = next(c for c in inspect(conn).get_columns("ozon_accounts") if c["name"] == "old_price_markup_pct")
                assert col["default"] == expected
                assert conn.scalar(sa.text("SELECT old_price_markup_pct FROM ozon_accounts WHERE code = 'TS'")) == 35
                assert not conn.exec_driver_sql("PRAGMA foreign_key_check").first()
    finally:
        engine.dispose()
