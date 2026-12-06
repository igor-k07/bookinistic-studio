"""Initial schema for Bookinistic / Ozon Studio (19 tables, ARCHITECTURE.md v1.1).

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-07 00:58:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVE_ITEM_JOB_WHERE_SQL = "item_id IS NOT NULL AND status IN ('queued', 'running')"
ACTIVE_ACCOUNT_JOB_WHERE_SQL = (
    "item_id IS NULL AND account_id IS NOT NULL AND status IN ('queued', 'running')"
)


def upgrade() -> None:
    """Create all 19 core, Ozon, dictionary, SKU, job queue, and audit tables."""
    # 1. Root tables without foreign key dependencies
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "role",
            sa.String(length=32),
            server_default="manager",
            nullable=False,
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(name)) > 0",
            name=op.f("ck_users_name_not_empty"),
        ),
        sa.CheckConstraint(
            "role IN ('manager', 'owner', 'admin')",
            name=op.f("ck_users_valid_role"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
    )

    op.create_table(
        "ozon_accounts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code", sa.String(length=2), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column(
            "color_hex",
            sa.String(length=16),
            server_default="#2563EB",
            nullable=False,
        ),
        sa.Column(
            "is_test",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("client_id_env", sa.String(length=128), nullable=False),
        sa.Column("api_key_env", sa.String(length=128), nullable=False),
        sa.Column(
            "vat_rate",
            sa.String(length=16),
            server_default="0",
            nullable=False,
        ),
        sa.Column(
            "auto_action_enabled",
            sa.String(length=32),
            server_default="DISABLED",
            nullable=False,
        ),
        sa.Column(
            "auto_generate_barcode",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "old_price_enabled",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.Column(
            "old_price_markup_pct",
            sa.Integer(),
            server_default=sa.text("25"),
            nullable=False,
        ),
        sa.Column(
            "old_price_low_threshold_rub",
            sa.Integer(),
            server_default=sa.text("400"),
            nullable=False,
        ),
        sa.Column(
            "old_price_min_diff_rub",
            sa.Integer(),
            server_default=sa.text("21"),
            nullable=False,
        ),
        sa.Column(
            "old_price_min_discount_pct",
            sa.Float(),
            server_default=sa.text("5.0"),
            nullable=False,
        ),
        sa.Column(
            "old_price_high_threshold_rub",
            sa.Integer(),
            server_default=sa.text("10000"),
            nullable=False,
        ),
        sa.Column(
            "old_price_high_min_diff_rub",
            sa.Integer(),
            server_default=sa.text("501"),
            nullable=False,
        ),
        sa.Column("profile_overrides_json", sa.JSON(), nullable=True),
        sa.CheckConstraint(
            "length(trim(code)) = 2",
            name=op.f("ck_ozon_accounts_code_two_chars"),
        ),
        sa.CheckConstraint(
            "length(trim(name)) > 0",
            name=op.f("ck_ozon_accounts_name_not_empty"),
        ),
        sa.CheckConstraint(
            "length(trim(client_id_env)) > 0",
            name=op.f("ck_ozon_accounts_client_id_env_not_empty"),
        ),
        sa.CheckConstraint(
            "length(trim(api_key_env)) > 0",
            name=op.f("ck_ozon_accounts_api_key_env_not_empty"),
        ),
        sa.CheckConstraint(
            "old_price_markup_pct >= 0",
            name=op.f("ck_ozon_accounts_markup_non_negative"),
        ),
        sa.CheckConstraint(
            "old_price_low_threshold_rub >= 0",
            name=op.f("ck_ozon_accounts_low_threshold_non_negative"),
        ),
        sa.CheckConstraint(
            "old_price_min_diff_rub >= 0",
            name=op.f("ck_ozon_accounts_min_diff_non_negative"),
        ),
        sa.CheckConstraint(
            "old_price_min_discount_pct >= 0",
            name=op.f("ck_ozon_accounts_min_discount_non_negative"),
        ),
        sa.CheckConstraint(
            "old_price_high_threshold_rub >= old_price_low_threshold_rub",
            name=op.f("ck_ozon_accounts_high_threshold_ge_low"),
        ),
        sa.CheckConstraint(
            "old_price_high_min_diff_rub >= 0",
            name=op.f("ck_ozon_accounts_high_min_diff_non_negative"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ozon_accounts")),
        sa.UniqueConstraint("code", name="uq_ozon_accounts_code"),
    )

    op.create_table(
        "category_profiles",
        sa.Column("category_code", sa.String(length=16), nullable=False),
        sa.Column("sku_code", sa.String(length=2), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("ozon_category_id", sa.BigInteger(), nullable=False),
        sa.Column("ozon_type_id", sa.BigInteger(), nullable=False),
        sa.Column("epoch_rules_json", sa.JSON(), nullable=False),
        sa.Column("subtype_profiles_json", sa.JSON(), nullable=False),
        sa.Column(
            "template_image_url",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column(
            "packaging_mm",
            sa.Integer(),
            server_default=sa.text("10"),
            nullable=False,
        ),
        sa.Column(
            "packaging_g",
            sa.Integer(),
            server_default=sa.text("30"),
            nullable=False,
        ),
        sa.Column("size_presets_json", sa.JSON(), nullable=False),
        sa.Column("price_presets_json", sa.JSON(), nullable=False),
        sa.Column("price_min", sa.Integer(), nullable=True),
        sa.Column("price_max", sa.Integer(), nullable=True),
        sa.Column(
            "price_must_end_with",
            sa.String(length=8),
            server_default="4",
            nullable=True,
        ),
        sa.Column("defect_chips_json", sa.JSON(), nullable=False),
        sa.Column("title_rules_json", sa.JSON(), nullable=False),
        sa.Column(
            "annotation_template",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column(
            "annotation_use_br",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "bundle_prompt_template",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column("constants_json", sa.JSON(), nullable=False),
        sa.Column("fallbacks_json", sa.JSON(), nullable=False),
        sa.Column("field_rules_json", sa.JSON(), nullable=False),
        sa.Column("attribute_mapping_json", sa.JSON(), nullable=False),
        sa.Column(
            "append_missing_attrs_to_annotation",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "max_photos_single",
            sa.Integer(),
            server_default=sa.text("8"),
            nullable=False,
        ),
        sa.Column(
            "max_photos_bundle",
            sa.Integer(),
            server_default=sa.text("15"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(category_code)) > 0",
            name=op.f("ck_category_profiles_category_code_not_empty"),
        ),
        sa.CheckConstraint(
            "length(trim(sku_code)) BETWEEN 1 AND 2",
            name=op.f("ck_category_profiles_sku_code_len_1_to_2"),
        ),
        sa.CheckConstraint(
            "packaging_mm >= 0",
            name=op.f("ck_category_profiles_packaging_mm_non_negative"),
        ),
        sa.CheckConstraint(
            "packaging_g >= 0",
            name=op.f("ck_category_profiles_packaging_g_non_negative"),
        ),
        sa.CheckConstraint(
            "max_photos_single >= 1",
            name=op.f("ck_category_profiles_max_photos_single_min_one"),
        ),
        sa.CheckConstraint(
            "max_photos_bundle >= 1",
            name=op.f("ck_category_profiles_max_photos_bundle_min_one"),
        ),
        sa.PrimaryKeyConstraint("category_code", name=op.f("pk_category_profiles")),
    )

    op.create_table(
        "ozon_category_attributes",
        sa.Column("ozon_category_id", sa.BigInteger(), nullable=False),
        sa.Column("ozon_type_id", sa.BigInteger(), nullable=False),
        sa.Column("attribute_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("attr_type", sa.String(length=64), nullable=False),
        sa.Column(
            "is_required",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "is_collection",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "max_value_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "is_aspect",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "category_dependent",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "attribute_complex_id",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "complex_is_collection",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "dictionary_id",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "ozon_category_id",
            "ozon_type_id",
            "attribute_id",
            name=op.f("pk_ozon_category_attributes"),
        ),
    )

    op.create_table(
        "ozon_dictionary_cache",
        sa.Column("ozon_category_id", sa.BigInteger(), nullable=False),
        sa.Column("ozon_type_id", sa.BigInteger(), nullable=False),
        sa.Column("attribute_id", sa.BigInteger(), nullable=False),
        sa.Column("dictionary_value_id", sa.BigInteger(), nullable=False),
        sa.Column("value_text", sa.Text(), nullable=False),
        sa.Column("normalized_text", sa.Text(), nullable=False),
        sa.Column(
            "has_picture",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "used_in_shop",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "ozon_category_id",
            "ozon_type_id",
            "attribute_id",
            "dictionary_value_id",
            name=op.f("pk_ozon_dictionary_cache"),
        ),
    )
    op.create_index(
        "ix_ozon_dict_cache_lookup",
        "ozon_dictionary_cache",
        ["ozon_category_id", "ozon_type_id", "attribute_id", "normalized_text"],
        unique=False,
    )
    op.create_index(
        "ix_ozon_dict_cache_shop",
        "ozon_dictionary_cache",
        ["ozon_category_id", "ozon_type_id", "attribute_id", "used_in_shop"],
        unique=False,
    )

    op.create_table(
        "ozon_dictionary_misses",
        sa.Column("ozon_category_id", sa.BigInteger(), nullable=False),
        sa.Column("ozon_type_id", sa.BigInteger(), nullable=False),
        sa.Column("attribute_id", sa.BigInteger(), nullable=False),
        sa.Column("normalized_query", sa.String(length=512), nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "ozon_category_id",
            "ozon_type_id",
            "attribute_id",
            "normalized_query",
            name=op.f("pk_ozon_dictionary_misses"),
        ),
    )

    op.create_table(
        "aliases",
        sa.Column("ozon_category_id", sa.BigInteger(), nullable=False),
        sa.Column("ozon_type_id", sa.BigInteger(), nullable=False),
        sa.Column("attribute_id", sa.BigInteger(), nullable=False),
        sa.Column("normalized_source_text", sa.String(length=512), nullable=False),
        sa.Column("dictionary_value_id", sa.BigInteger(), nullable=False),
        sa.Column("resolved_text", sa.Text(), nullable=False),
        sa.Column(
            "is_stale",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "ozon_category_id",
            "ozon_type_id",
            "attribute_id",
            "normalized_source_text",
            name=op.f("pk_aliases"),
        ),
    )

    # 2. First-level dependent tables
    op.create_table(
        "items",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column(
            "category_code",
            sa.String(length=16),
            server_default="BK",
            nullable=False,
        ),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("base_title", sa.Text(), nullable=True),
        sa.Column("price", sa.Integer(), nullable=True),
        sa.Column("old_price", sa.Integer(), nullable=True),
        sa.Column("length_mm", sa.Integer(), nullable=True),
        sa.Column("width_mm", sa.Integer(), nullable=True),
        sa.Column("height_mm", sa.Integer(), nullable=True),
        sa.Column("weight_g", sa.Integer(), nullable=True),
        sa.Column(
            "dimensions_include_packaging",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "is_bundle",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "bundle_count",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("defect_chips_json", sa.JSON(), nullable=False),
        sa.Column("defect_notes", sa.Text(), nullable=True),
        sa.Column(
            "has_defect",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("annotation_plot", sa.Text(), nullable=True),
        sa.Column("annotation_final", sa.Text(), nullable=True),
        sa.Column("manual_locks_json", sa.JSON(), nullable=False),
        sa.Column("field_meta_json", sa.JSON(), nullable=False),
        sa.Column(
            "workflow_status",
            sa.String(length=32),
            server_default="draft",
            nullable=False,
        ),
        sa.Column(
            "review_confirmed",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "stock_status",
            sa.String(length=32),
            server_default="in_stock",
            nullable=False,
        ),
        sa.Column(
            "storage_location",
            sa.String(length=32),
            server_default="ozon_warehouse",
            nullable=False,
        ),
        sa.Column("hall_external_id", sa.String(length=128), nullable=True),
        sa.Column("extra_attributes_json", sa.JSON(), nullable=False),
        sa.Column(
            "search_text",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(category_code)) > 0",
            name=op.f("ck_items_category_code_not_empty"),
        ),
        sa.CheckConstraint(
            "price IS NULL OR price >= 0",
            name=op.f("ck_items_price_non_negative"),
        ),
        sa.CheckConstraint(
            "old_price IS NULL OR old_price >= 0",
            name=op.f("ck_items_old_price_non_negative"),
        ),
        sa.CheckConstraint(
            "length_mm IS NULL OR length_mm > 0",
            name=op.f("ck_items_length_positive"),
        ),
        sa.CheckConstraint(
            "width_mm IS NULL OR width_mm > 0",
            name=op.f("ck_items_width_positive"),
        ),
        sa.CheckConstraint(
            "height_mm IS NULL OR height_mm > 0",
            name=op.f("ck_items_height_positive"),
        ),
        sa.CheckConstraint(
            "weight_g IS NULL OR weight_g > 0",
            name=op.f("ck_items_weight_positive"),
        ),
        sa.CheckConstraint(
            "bundle_count >= 1",
            name=op.f("ck_items_bundle_count_min_one"),
        ),
        sa.CheckConstraint(
            "workflow_status IN ('draft', 'recognizing', 'review', 'error', "
            "'ozon_processing', 'ozon_needs_photos', 'ready', 'archived')",
            name=op.f("ck_items_valid_workflow_status"),
        ),
        sa.CheckConstraint(
            "stock_status IN ('in_stock', 'sold', 'written_off')",
            name=op.f("ck_items_valid_stock_status"),
        ),
        sa.CheckConstraint(
            "storage_location IN ('ozon_warehouse', 'offline_hall', 'shared')",
            name=op.f("ck_items_valid_storage_location"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_items_version_min_one"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_items_created_by_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_items")),
    )
    op.create_index(
        "ix_items_deleted_workflow_created",
        "items",
        ["deleted_at", "workflow_status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_items_hall_external_id",
        "items",
        ["hall_external_id"],
        unique=False,
    )
    op.create_index(
        "ix_items_category_code",
        "items",
        ["category_code"],
        unique=False,
    )

    op.create_table(
        "sku_counters",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("category_code", sa.String(length=16), nullable=False),
        sa.Column(
            "last_number",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "pool_mode_enabled",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.Column("pool_start", sa.Integer(), nullable=True),
        sa.Column("pool_end", sa.Integer(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "last_number >= 0",
            name=op.f("ck_sku_counters_last_number_non_negative"),
        ),
        sa.CheckConstraint(
            "(pool_start IS NULL AND pool_end IS NULL) OR "
            "(pool_start IS NOT NULL AND pool_end IS NOT NULL "
            "AND pool_start > 0 AND pool_end >= pool_start)",
            name=op.f("ck_sku_counters_valid_pool_bounds"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["ozon_accounts.id"],
            name=op.f("fk_sku_counters_account_id_ozon_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["category_code"],
            ["category_profiles.category_code"],
            name=op.f("fk_sku_counters_category_code_category_profiles"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "account_id",
            "category_code",
            name=op.f("pk_sku_counters"),
        ),
    )

    # 3. Second-level dependent tables
    op.create_table(
        "book_details",
        sa.Column("item_id", sa.String(length=36), nullable=False),
        sa.Column("authors_json", sa.JSON(), nullable=False),
        sa.Column("publisher", sa.Text(), nullable=True),
        sa.Column("year", sa.Integer(), nullable=True),
        sa.Column("isbn_clean", sa.String(length=32), nullable=True),
        sa.Column("isbn_formatted", sa.String(length=32), nullable=True),
        sa.Column("pages", sa.Integer(), nullable=True),
        sa.Column("pages_breakdown_json", sa.JSON(), nullable=True),
        sa.Column("print_run", sa.Integer(), nullable=True),
        sa.Column("binding", sa.String(length=128), nullable=True),
        sa.Column("series", sa.Text(), nullable=True),
        sa.Column("translators_json", sa.JSON(), nullable=False),
        sa.Column("illustrators_json", sa.JSON(), nullable=False),
        sa.Column("language", sa.String(length=128), nullable=True),
        sa.Column("genre", sa.Text(), nullable=True),
        sa.Column("age_restriction", sa.String(length=32), nullable=True),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_book_details_item_id_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("item_id", name=op.f("pk_book_details")),
    )
    op.create_index(
        "ix_book_details_isbn_clean",
        "book_details",
        ["isbn_clean"],
        unique=False,
    )

    op.create_table(
        "item_isbns",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("item_id", sa.String(length=36), nullable=False),
        sa.Column("isbn_clean", sa.String(length=32), nullable=False),
        sa.Column("isbn_formatted", sa.String(length=32), nullable=True),
        sa.Column(
            "is_primary",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.String(length=32),
            server_default="barcode",
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(trim(isbn_clean)) > 0",
            name=op.f("ck_item_isbns_isbn_clean_not_empty"),
        ),
        sa.CheckConstraint(
            "source IN ('barcode', 'ocr', 'manual')",
            name=op.f("ck_item_isbns_valid_source"),
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_item_isbns_item_id_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_item_isbns")),
        sa.UniqueConstraint("item_id", "isbn_clean", name="uq_item_isbns_item_isbn"),
    )
    op.create_index("ix_item_isbns_item_id", "item_isbns", ["item_id"], unique=False)
    op.create_index(
        "ix_item_isbns_isbn_clean",
        "item_isbns",
        ["isbn_clean"],
        unique=False,
    )

    op.create_table(
        "item_raw_snapshots",
        sa.Column("item_id", sa.String(length=36), nullable=False),
        sa.Column("raw_ozon_payload", sa.JSON(), nullable=True),
        sa.Column("ai_raw_json", sa.JSON(), nullable=True),
        sa.Column("isbn_raw_json", sa.JSON(), nullable=True),
        sa.Column("ai_warnings_json", sa.JSON(), nullable=True),
        sa.Column("last_ai_photos_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_item_raw_snapshots_item_id_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("item_id", name=op.f("pk_item_raw_snapshots")),
    )

    op.create_table(
        "item_photos",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("item_id", sa.String(length=36), nullable=True),
        sa.Column("local_path", sa.Text(), nullable=True),
        sa.Column("thumb_path", sa.Text(), nullable=True),
        sa.Column("ai_path", sa.Text(), nullable=True),
        sa.Column("remote_url", sa.Text(), nullable=True),
        sa.Column(
            "photo_role",
            sa.String(length=32),
            server_default="raw_source",
            nullable=False,
        ),
        sa.Column("slot_type", sa.String(length=64), nullable=True),
        sa.Column(
            "sort_order",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("edit_recipe_json", sa.JSON(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "is_cover",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "photo_role IN ('raw_source', 'ozon_ready', 'ozon_remote')",
            name=op.f("ck_item_photos_valid_photo_role"),
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_item_photos_item_id_items"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_item_photos")),
    )
    op.create_index(
        "ix_item_photos_item_sort",
        "item_photos",
        ["item_id", "sort_order"],
        unique=False,
    )
    op.create_index("ix_item_photos_sha256", "item_photos", ["sha256"], unique=False)

    op.create_table(
        "ozon_listings",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("item_id", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("ozon_product_id", sa.BigInteger(), nullable=True),
        sa.Column("offer_id", sa.String(length=64), nullable=True),
        sa.Column("pending_offer_id", sa.String(length=64), nullable=True),
        sa.Column("ozon_category_id", sa.BigInteger(), nullable=True),
        sa.Column("ozon_type_id", sa.BigInteger(), nullable=True),
        sa.Column("ozon_barcodes_json", sa.JSON(), nullable=True),
        sa.Column(
            "ozon_status",
            sa.String(length=32),
            server_default="draft",
            nullable=False,
        ),
        sa.Column("last_pushed_template_url", sa.Text(), nullable=True),
        sa.Column("last_pushed_template_cdn_url", sa.Text(), nullable=True),
        sa.Column(
            "has_live_photos",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column("last_task_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "restore_stage",
            sa.String(length=32),
            server_default="none",
            nullable=False,
        ),
        sa.Column("last_error_json", sa.JSON(), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "offer_id IS NULL OR length(offer_id) > 0",
            name=op.f("ck_ozon_listings_offer_id_not_empty"),
        ),
        sa.CheckConstraint(
            "pending_offer_id IS NULL OR length(pending_offer_id) > 0",
            name=op.f("ck_ozon_listings_pending_offer_id_not_empty"),
        ),
        sa.CheckConstraint(
            "ozon_status IN ('draft', 'active', 'archived', 'processing', 'error')",
            name=op.f("ck_ozon_listings_valid_ozon_status"),
        ),
        sa.CheckConstraint(
            "restore_stage IN ('none', 'unarchived', 'attributes_submitted', 'offer_id_updated')",
            name=op.f("ck_ozon_listings_valid_restore_stage"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["ozon_accounts.id"],
            name=op.f("fk_ozon_listings_account_id_ozon_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_ozon_listings_item_id_items"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ozon_listings")),
        sa.UniqueConstraint(
            "account_id",
            "offer_id",
            name="uq_ozon_listings_account_offer",
        ),
        sa.UniqueConstraint(
            "item_id",
            "account_id",
            name="uq_ozon_listings_item_account",
        ),
    )
    op.create_index(
        "ix_ozon_listings_account_product",
        "ozon_listings",
        ["account_id", "ozon_product_id"],
        unique=False,
    )
    op.create_index(
        "ix_ozon_listings_account_status",
        "ozon_listings",
        ["account_id", "ozon_status"],
        unique=False,
    )

    op.create_table(
        "sku_allocations",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("category_code", sa.String(length=16), nullable=False),
        sa.Column("offer_id", sa.String(length=64), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.String(length=36), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("allocation_reason", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(offer_id) > 0",
            name=op.f("ck_sku_allocations_offer_id_not_empty"),
        ),
        sa.CheckConstraint(
            "number > 0",
            name=op.f("ck_sku_allocations_number_positive"),
        ),
        sa.CheckConstraint(
            "allocation_reason IN ('new', 'restore_rename')",
            name=op.f("ck_sku_allocations_valid_allocation_reason"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["ozon_accounts.id"],
            name=op.f("fk_sku_allocations_account_id_ozon_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["category_code"],
            ["category_profiles.category_code"],
            name=op.f("fk_sku_allocations_category_code_category_profiles"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_sku_allocations_item_id_items"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_sku_allocations_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sku_allocations")),
        sa.UniqueConstraint(
            "account_id",
            "category_code",
            "number",
            name="uq_sku_allocations_account_cat_num",
        ),
        sa.UniqueConstraint(
            "account_id",
            "offer_id",
            name="uq_sku_allocations_account_offer",
        ),
    )
    op.create_index(
        "ix_sku_allocations_created_at",
        "sku_allocations",
        ["created_at"],
        unique=False,
    )
    op.create_index(
        "ix_sku_allocations_account_created",
        "sku_allocations",
        ["account_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "sku_history",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("item_id", sa.String(length=36), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("old_offer_id", sa.String(length=64), nullable=False),
        sa.Column("new_offer_id", sa.String(length=64), nullable=False),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "length(old_offer_id) > 0",
            name=op.f("ck_sku_history_old_offer_id_not_empty"),
        ),
        sa.CheckConstraint(
            "length(new_offer_id) > 0",
            name=op.f("ck_sku_history_new_offer_id_not_empty"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["ozon_accounts.id"],
            name=op.f("fk_sku_history_account_id_ozon_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_sku_history_item_id_items"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sku_history")),
    )
    op.create_index(
        "ix_sku_history_old_offer_id",
        "sku_history",
        ["old_offer_id"],
        unique=False,
    )
    op.create_index(
        "ix_sku_history_account_old_offer",
        "sku_history",
        ["account_id", "old_offer_id"],
        unique=False,
    )
    op.create_index(
        "ix_sku_history_account_new_offer",
        "sku_history",
        ["account_id", "new_offer_id"],
        unique=False,
    )

    op.create_table(
        "background_jobs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("job_type", sa.String(length=64), nullable=False),
        sa.Column("item_id", sa.String(length=36), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("triggered_by_user_id", sa.Integer(), nullable=True),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default="queued",
            nullable=False,
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "job_type IN ('recognize_item', 'ozon_upload', 'ozon_restore', "
            "'ozon_poll_task', 'ozon_catalog_sync')",
            name=op.f("ck_background_jobs_valid_job_type"),
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed', 'cancelled')",
            name=op.f("ck_background_jobs_valid_status"),
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name=op.f("ck_background_jobs_attempts_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["ozon_accounts.id"],
            name=op.f("fk_background_jobs_account_id_ozon_accounts"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_background_jobs_item_id_items"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["triggered_by_user_id"],
            ["users.id"],
            name=op.f("fk_background_jobs_triggered_by_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_background_jobs")),
    )
    op.create_index(
        "ix_background_jobs_queue",
        "background_jobs",
        ["status", "job_type", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_background_jobs_active_item",
        "background_jobs",
        ["item_id", "job_type"],
        unique=True,
        sqlite_where=sa.text(ACTIVE_ITEM_JOB_WHERE_SQL),
        postgresql_where=sa.text(ACTIVE_ITEM_JOB_WHERE_SQL),
    )
    op.create_index(
        "uq_background_jobs_active_account",
        "background_jobs",
        ["account_id", "job_type"],
        unique=True,
        sqlite_where=sa.text(ACTIVE_ACCOUNT_JOB_WHERE_SQL),
        postgresql_where=sa.text(ACTIVE_ACCOUNT_JOB_WHERE_SQL),
    )

    op.create_table(
        "work_log",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("item_id", sa.String(length=36), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("operation_type", sa.String(length=32), nullable=False),
        sa.Column("offer_id", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "operation_type IN ('create', 'restore_renamed', 'restore_kept_sku')",
            name=op.f("ck_work_log_valid_operation_type"),
        ),
        sa.CheckConstraint(
            "length(offer_id) > 0",
            name=op.f("ck_work_log_offer_id_not_empty"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["ozon_accounts.id"],
            name=op.f("fk_work_log_account_id_ozon_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_work_log_item_id_items"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_work_log_user_id_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_work_log")),
    )
    op.create_index(
        "ix_work_log_account_created",
        "work_log",
        ["account_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_work_log_user_created",
        "work_log",
        ["user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "ai_usage_log",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("item_id", sa.String(length=36), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column(
            "prompt_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "completion_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "estimated_cost_usd",
            sa.Float(),
            server_default=sa.text("0.0"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "prompt_tokens >= 0",
            name=op.f("ck_ai_usage_log_prompt_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "completion_tokens >= 0",
            name=op.f("ck_ai_usage_log_completion_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "estimated_cost_usd >= 0",
            name=op.f("ck_ai_usage_log_cost_non_negative"),
        ),
        sa.CheckConstraint(
            "length(trim(status)) > 0",
            name=op.f("ck_ai_usage_log_status_not_empty"),
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["items.id"],
            name=op.f("fk_ai_usage_log_item_id_items"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_usage_log")),
    )
    op.create_index(
        "ix_ai_usage_log_created_status",
        "ai_usage_log",
        ["created_at", "status"],
        unique=False,
    )


def downgrade() -> None:
    """Drop all 19 tables and indexes in reverse topological order."""
    op.drop_index("ix_ai_usage_log_created_status", table_name="ai_usage_log")
    op.drop_table("ai_usage_log")

    op.drop_index("ix_work_log_user_created", table_name="work_log")
    op.drop_index("ix_work_log_account_created", table_name="work_log")
    op.drop_table("work_log")

    op.drop_index("uq_background_jobs_active_account", table_name="background_jobs")
    op.drop_index("uq_background_jobs_active_item", table_name="background_jobs")
    op.drop_index("ix_background_jobs_queue", table_name="background_jobs")
    op.drop_table("background_jobs")

    op.drop_index("ix_sku_history_account_new_offer", table_name="sku_history")
    op.drop_index("ix_sku_history_account_old_offer", table_name="sku_history")
    op.drop_index("ix_sku_history_old_offer_id", table_name="sku_history")
    op.drop_table("sku_history")

    op.drop_index("ix_sku_allocations_account_created", table_name="sku_allocations")
    op.drop_index("ix_sku_allocations_created_at", table_name="sku_allocations")
    op.drop_table("sku_allocations")

    op.drop_index("ix_ozon_listings_account_status", table_name="ozon_listings")
    op.drop_index("ix_ozon_listings_account_product", table_name="ozon_listings")
    op.drop_table("ozon_listings")

    op.drop_index("ix_item_photos_sha256", table_name="item_photos")
    op.drop_index("ix_item_photos_item_sort", table_name="item_photos")
    op.drop_table("item_photos")

    op.drop_table("item_raw_snapshots")

    op.drop_index("ix_item_isbns_isbn_clean", table_name="item_isbns")
    op.drop_index("ix_item_isbns_item_id", table_name="item_isbns")
    op.drop_table("item_isbns")

    op.drop_index("ix_book_details_isbn_clean", table_name="book_details")
    op.drop_table("book_details")

    op.drop_table("sku_counters")

    op.drop_index("ix_items_category_code", table_name="items")
    op.drop_index("ix_items_hall_external_id", table_name="items")
    op.drop_index("ix_items_deleted_workflow_created", table_name="items")
    op.drop_table("items")

    op.drop_table("aliases")
    op.drop_table("ozon_dictionary_misses")

    op.drop_index("ix_ozon_dict_cache_shop", table_name="ozon_dictionary_cache")
    op.drop_index("ix_ozon_dict_cache_lookup", table_name="ozon_dictionary_cache")
    op.drop_table("ozon_dictionary_cache")

    op.drop_table("ozon_category_attributes")
    op.drop_table("category_profiles")
    op.drop_table("ozon_accounts")
    op.drop_table("users")
