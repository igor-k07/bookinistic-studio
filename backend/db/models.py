"""SQLAlchemy 2.0 ORM models for Bookinistic / Ozon Studio (ARCHITECTURE.md v1.1)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
     JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)
from sqlalchemy.types import TypeDecorator

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# Allowed domain values enforced by portable SQL CHECK constraints
USER_ROLES: tuple[str, ...] = ("manager", "owner", "admin")
WORKFLOW_STATUSES: tuple[str, ...] = (
    "draft",
    "recognizing",
    "review",
    "error",
    "ozon_processing",
    "ozon_needs_photos",
    "ready",
    "archived",
)
STOCK_STATUSES: tuple[str, ...] = ("in_stock", "sold", "written_off")
STORAGE_LOCATIONS: tuple[str, ...] = ("ozon_warehouse", "offline_hall", "shared")
ISBN_SOURCES: tuple[str, ...] = ("barcode", "ocr", "manual")
PHOTO_ROLES: tuple[str, ...] = ("raw_source", "ozon_ready", "ozon_remote")
OZON_STATUSES: tuple[str, ...] = ("draft", "active", "archived", "processing", "error")
RESTORE_STAGES: tuple[str, ...] = (
    "none",
    "unarchived",
    "attributes_submitted",
    "offer_id_updated",
)
ALLOCATION_REASONS: tuple[str, ...] = ("new", "restore_rename")
JOB_TYPES: tuple[str, ...] = (
    "recognize_item",
    "ozon_upload",
    "ozon_restore",
    "ozon_poll_task",
    "ozon_catalog_sync",
)
JOB_STATUSES: tuple[str, ...] = ("queued", "running", "done", "failed", "cancelled")
WORK_LOG_OPERATIONS: tuple[str, ...] = (
    "create",
    "restore_renamed",
    "restore_kept_sku",
)

ACTIVE_ITEM_JOB_WHERE_SQL = "item_id IS NOT NULL AND status IN ('queued', 'running')"
ACTIVE_ACCOUNT_JOB_WHERE_SQL = (
    "item_id IS NULL AND account_id IS NOT NULL AND status IN ('queued', 'running')"
)


def utcnow() -> datetime:
    """Return current timezone-aware UTC timestamp."""
    return datetime.now(UTC)


def generate_uuid_str() -> str:
    """Return a canonical 36-character UUID4 string."""
    return str(uuid.uuid4())


def _sql_in_list(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{val}'" for val in values)
    return f"{column} IN ({quoted})"


class UTCDateTime(TypeDecorator[datetime]):
    """Timezone-aware UTC datetime portable across SQLite and PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def process_result_value(
        self,
        value: datetime | None,
        dialect: Dialect,
    ) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    """Declarative base with deterministic constraint naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# ============================================================================
# 1. Users & Authorship
# ============================================================================


class User(Base):
    """Employee profile for authorship tracking and shift accountability."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="name_not_empty"),
        CheckConstraint(_sql_in_list("role", USER_ROLES), name="valid_role"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="manager",
        server_default="manager",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )


# ============================================================================
# 2–5. Neutral Physical Item Core & Media
# ============================================================================


class Item(Base):
    """Marketplace-agnostic physical item core (future-ready for shared v3 inventory)."""

    __tablename__ = "items"
    __table_args__ = (
        CheckConstraint(
            "length(trim(category_code)) > 0",
            name="category_code_not_empty",
        ),
        CheckConstraint("price IS NULL OR price >= 0", name="price_non_negative"),
        CheckConstraint(
            "old_price IS NULL OR old_price >= 0",
            name="old_price_non_negative",
        ),
        CheckConstraint("length_mm IS NULL OR length_mm > 0", name="length_positive"),
        CheckConstraint("width_mm IS NULL OR width_mm > 0", name="width_positive"),
        CheckConstraint("height_mm IS NULL OR height_mm > 0", name="height_positive"),
        CheckConstraint("weight_g IS NULL OR weight_g > 0", name="weight_positive"),
        CheckConstraint("bundle_count >= 1", name="bundle_count_min_one"),
        CheckConstraint(
            _sql_in_list("workflow_status", WORKFLOW_STATUSES),
            name="valid_workflow_status",
        ),
        CheckConstraint(
            _sql_in_list("stock_status", STOCK_STATUSES),
            name="valid_stock_status",
        ),
        CheckConstraint(
            _sql_in_list("storage_location", STORAGE_LOCATIONS),
            name="valid_storage_location",
        ),
        CheckConstraint("version >= 1", name="version_min_one"),
        Index(
            "ix_items_deleted_workflow_created",
            "deleted_at",
            "workflow_status",
            "created_at",
        ),
        Index("ix_items_hall_external_id", "hall_external_id"),
        Index("ix_items_category_code", "category_code"),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=generate_uuid_str,
    )
    category_code: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="BK",
        server_default="BK",
    )
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    base_title: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Strictly human-entered price (AI is forbidden from writing price)
    price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    old_price: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Dimensions & weight (without double packaging via dimensions_include_packaging)
    length_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    width_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height_mm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    weight_g: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dimensions_include_packaging: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )

    # Bundles & physical condition
    is_bundle: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    bundle_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=sa.text("1"),
    )
    defect_chips_json: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    defect_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    has_defect: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )

    # Annotation blocks (always stored with clean '\n' locally)
    annotation_plot: Mapped[str | None] = mapped_column(Text, nullable=True)
    annotation_final: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Field-level manual locks and validation/dictionary traffic-light metadata
    manual_locks_json: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    field_meta_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )

    # Lifecycle & v3 shared warehouse readiness
    workflow_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="draft",
        server_default="draft",
    )
    review_confirmed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    stock_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="in_stock",
        server_default="in_stock",
    )
    storage_location: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="ozon_warehouse",
        server_default="ozon_warehouse",
    )
    hall_external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Extra non-book/complex attributes, normalized search text, optimistic/merge version
    extra_attributes_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    search_text: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=sa.text("''"),
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=sa.text("1"),
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )

    creator: Mapped[User | None] = relationship("User")
    book_details: Mapped[BookDetails | None] = relationship(
        "BookDetails",
        back_populates="item",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    isbns: Mapped[list[ItemIsbn]] = relationship(
        "ItemIsbn",
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    raw_snapshot: Mapped[ItemRawSnapshot | None] = relationship(
        "ItemRawSnapshot",
        back_populates="item",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    photos: Mapped[list[ItemPhoto]] = relationship(
        "ItemPhoto",
        back_populates="item",
        passive_deletes=True,
    )
    listings: Mapped[list[OzonListing]] = relationship(
        "OzonListing",
        back_populates="item",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class BookDetails(Base):
    """1-to-1 book-specific metadata attached to an Item."""

    __tablename__ = "book_details"
    __table_args__ = (Index("ix_book_details_isbn_clean", "isbn_clean"),)

    item_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="CASCADE"),
        primary_key=True,
    )
    authors_json: Mapped[list[Any]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    publisher: Mapped[str | None] = mapped_column(Text, nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    isbn_clean: Mapped[str | None] = mapped_column(String(32), nullable=True)
    isbn_formatted: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pages_breakdown_json: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
    print_run: Mapped[int | None] = mapped_column(Integer, nullable=True)
    binding: Mapped[str | None] = mapped_column(String(128), nullable=True)
    series: Mapped[str | None] = mapped_column(Text, nullable=True)
    translators_json: Mapped[list[Any]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    illustrators_json: Mapped[list[Any]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    language: Mapped[str | None] = mapped_column(String(128), nullable=True)
    genre: Mapped[str | None] = mapped_column(Text, nullable=True)
    age_restriction: Mapped[str | None] = mapped_column(String(32), nullable=True)

    item: Mapped[Item] = relationship("Item", back_populates="book_details")


class ItemIsbn(Base):
    """1-to-many recognized/entered ISBNs per item (supports multi-volume bundles)."""

    __tablename__ = "item_isbns"
    __table_args__ = (
        UniqueConstraint("item_id", "isbn_clean", name="uq_item_isbns_item_isbn"),
        CheckConstraint("length(trim(isbn_clean)) > 0", name="isbn_clean_not_empty"),
        CheckConstraint(_sql_in_list("source", ISBN_SOURCES), name="valid_source"),
        Index("ix_item_isbns_item_id", "item_id"),
        Index("ix_item_isbns_isbn_clean", "isbn_clean"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    isbn_clean: Mapped[str] = mapped_column(String(32), nullable=False)
    isbn_formatted: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_primary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    source: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="barcode",
        server_default="barcode",
    )

    item: Mapped[Item] = relationship("Item", back_populates="isbns")


class ItemRawSnapshot(Base):
    """Isolated 1-to-1 heavy JSON payloads (ADR-003) keeping `items` table fast."""

    __tablename__ = "item_raw_snapshots"

    item_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="CASCADE"),
        primary_key=True,
    )
    raw_ozon_payload: Mapped[dict[str, Any] | None] = mapped_column(
        JSON,
        nullable=True,
    )
    ai_raw_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    isbn_raw_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    ai_warnings_json: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    last_ai_photos_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )

    item: Mapped[Item] = relationship("Item", back_populates="raw_snapshot")


class ItemPhoto(Base):
    """Local normalized photos and remote CDN links (nullable item_id for v2 Inbox)."""

    __tablename__ = "item_photos"
    __table_args__ = (
        CheckConstraint(
            _sql_in_list("photo_role", PHOTO_ROLES),
            name="valid_photo_role",
        ),
        Index("ix_item_photos_item_sort", "item_id", "sort_order"),
        Index("ix_item_photos_sha256", "sha256"),
    )

    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=generate_uuid_str,
    )
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    local_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumb_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    remote_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    photo_role: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="raw_source",
        server_default="raw_source",
    )
    slot_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    edit_recipe_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON,
        nullable=True,
    )
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_cover: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )

    item: Mapped[Item | None] = relationship("Item", back_populates="photos")


# ============================================================================
# 6–8. Ozon Accounts, Listings & SKU Numbering / Excel Pools
# ============================================================================


class OzonAccount(Base):
    """Ozon cabinet settings (stores ONLY env variable names, never raw API secrets)."""

    __tablename__ = "ozon_accounts"
    __table_args__ = (
        UniqueConstraint("code", name="uq_ozon_accounts_code"),
        CheckConstraint("length(trim(code)) = 2", name="code_two_chars"),
        CheckConstraint("length(trim(name)) > 0", name="name_not_empty"),
        CheckConstraint(
            "length(trim(client_id_env)) > 0",
            name="client_id_env_not_empty",
        ),
        CheckConstraint(
            "length(trim(api_key_env)) > 0",
            name="api_key_env_not_empty",
        ),
        CheckConstraint("old_price_markup_pct >= 0", name="markup_non_negative"),
        CheckConstraint(
            "old_price_low_threshold_rub >= 0",
            name="low_threshold_non_negative",
        ),
        CheckConstraint("old_price_min_diff_rub >= 0", name="min_diff_non_negative"),
        CheckConstraint(
            "old_price_min_discount_pct >= 0",
            name="min_discount_non_negative",
        ),
        CheckConstraint(
            "old_price_high_threshold_rub >= old_price_low_threshold_rub",
            name="high_threshold_ge_low",
        ),
        CheckConstraint(
            "old_price_high_min_diff_rub >= 0",
            name="high_min_diff_non_negative",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(2), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    color_hex: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="#2563EB",
        server_default="#2563EB",
    )
    is_test: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    client_id_env: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key_env: Mapped[str] = mapped_column(String(128), nullable=False)
    vat_rate: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="0",
        server_default="0",
    )
    auto_action_enabled: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="DISABLED",
        server_default="DISABLED",
    )
    auto_generate_barcode: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    old_price_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )
    old_price_markup_pct: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=25,
        server_default=sa.text("25"),
    )
    old_price_low_threshold_rub: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=400,
        server_default=sa.text("400"),
    )
    old_price_min_diff_rub: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=21,
        server_default=sa.text("21"),
    )
    old_price_min_discount_pct: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=5.0,
        server_default=sa.text("5.0"),
    )
    old_price_high_threshold_rub: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=10000,
        server_default=sa.text("10000"),
    )
    old_price_high_min_diff_rub: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=501,
        server_default=sa.text("501"),
    )
    profile_overrides_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSON,
        nullable=True,
    )

    listings: Mapped[list[OzonListing]] = relationship(
        "OzonListing",
        back_populates="account",
    )


class OzonListing(Base):
    """Per-account Ozon binding, SKU state, live-photo tracking, and restore checkpoint."""

    __tablename__ = "ozon_listings"
    __table_args__ = (
        UniqueConstraint("item_id", "account_id", name="uq_ozon_listings_item_account"),
        UniqueConstraint("account_id", "offer_id", name="uq_ozon_listings_account_offer"),
        CheckConstraint(
            "offer_id IS NULL OR length(offer_id) > 0",
            name="offer_id_not_empty",
        ),
        CheckConstraint(
            "pending_offer_id IS NULL OR length(pending_offer_id) > 0",
            name="pending_offer_id_not_empty",
        ),
        CheckConstraint(
            _sql_in_list("ozon_status", OZON_STATUSES),
            name="valid_ozon_status",
        ),
        CheckConstraint(
            _sql_in_list("restore_stage", RESTORE_STAGES),
            name="valid_restore_stage",
        ),
        Index("ix_ozon_listings_account_product", "account_id", "ozon_product_id"),
        Index("ix_ozon_listings_account_status", "account_id", "ozon_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    ozon_product_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    offer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pending_offer_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ozon_category_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ozon_type_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ozon_barcodes_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    ozon_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="draft",
        server_default="draft",
    )
    last_pushed_template_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_pushed_template_cdn_url: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    has_live_photos: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    last_task_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    restore_stage: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="none",
        server_default="none",
    )
    last_error_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )

    item: Mapped[Item] = relationship("Item", back_populates="listings")
    account: Mapped[OzonAccount] = relationship("OzonAccount", back_populates="listings")


# ============================================================================
# 9. Category Profiles & Ozon Category Attribute Metadata
# ============================================================================


class CategoryProfile(Base):
    """Editable category profile, templates, packaging, epochs, subtypes, and shop rules."""

    __tablename__ = "category_profiles"
    __table_args__ = (
        CheckConstraint(
            "length(trim(category_code)) > 0",
            name="category_code_not_empty",
        ),
        CheckConstraint(
            "length(trim(sku_code)) BETWEEN 1 AND 2",
            name="sku_code_len_1_to_2",
        ),
        CheckConstraint("packaging_mm >= 0", name="packaging_mm_non_negative"),
        CheckConstraint("packaging_g >= 0", name="packaging_g_non_negative"),
        CheckConstraint("max_photos_single >= 1", name="max_photos_single_min_one"),
        CheckConstraint("max_photos_bundle >= 1", name="max_photos_bundle_min_one"),
    )

    category_code: Mapped[str] = mapped_column(String(16), primary_key=True)
    sku_code: Mapped[str] = mapped_column(String(2), nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    ozon_category_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ozon_type_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    epoch_rules_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    subtype_profiles_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    template_image_url: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=sa.text("''"),
    )
    packaging_mm: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=10,
        server_default=sa.text("10"),
    )
    packaging_g: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=30,
        server_default=sa.text("30"),
    )
    size_presets_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    price_presets_json: Mapped[list[int]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    price_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_must_end_with: Mapped[str | None] = mapped_column(
        String(8),
        nullable=True,
        default="4",
        server_default="4",
    )
    defect_chips_json: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    title_rules_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    annotation_template: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=sa.text("''"),
    )
    annotation_use_br: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    bundle_prompt_template: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default="",
        server_default=sa.text("''"),
    )
    constants_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    fallbacks_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    field_rules_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    attribute_mapping_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    append_missing_attrs_to_annotation: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    max_photos_single: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=8,
        server_default=sa.text("8"),
    )
    max_photos_bundle: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=15,
        server_default=sa.text("15"),
    )


class SkuCounter(Base):
    """Independent monotonic SKU counter & Excel pool per (account_id, category_code)."""

    __tablename__ = "sku_counters"
    __table_args__ = (
        CheckConstraint("last_number >= 0", name="last_number_non_negative"),
        CheckConstraint(
            "(pool_start IS NULL AND pool_end IS NULL) OR "
            "(pool_start IS NOT NULL AND pool_end IS NOT NULL "
            "AND pool_start > 0 AND pool_end >= pool_start)",
            name="valid_pool_bounds",
        ),
    )

    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    category_code: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("category_profiles.category_code", ondelete="RESTRICT"),
        primary_key=True,
    )
    last_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    pool_mode_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )
    pool_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pool_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )


class SkuAllocation(Base):
    """Immutable audit log of every issued SKU number (never returned to counter)."""

    __tablename__ = "sku_allocations"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "offer_id",
            name="uq_sku_allocations_account_offer",
        ),
        UniqueConstraint(
            "account_id",
            "category_code",
            "number",
            name="uq_sku_allocations_account_cat_num",
        ),
        CheckConstraint("length(offer_id) > 0", name="offer_id_not_empty"),
        CheckConstraint("number > 0", name="number_positive"),
        CheckConstraint(
            _sql_in_list("allocation_reason", ALLOCATION_REASONS),
            name="valid_allocation_reason",
        ),
        Index("ix_sku_allocations_created_at", "created_at"),
        Index("ix_sku_allocations_account_created", "account_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    category_code: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("category_profiles.category_code", ondelete="RESTRICT"),
        nullable=False,
    )
    offer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    allocation_reason: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )


class SkuHistory(Base):
    """History of offer_id renames during archive restoration."""

    __tablename__ = "sku_history"
    __table_args__ = (
        CheckConstraint("length(old_offer_id) > 0", name="old_offer_id_not_empty"),
        CheckConstraint("length(new_offer_id) > 0", name="new_offer_id_not_empty"),
        Index("ix_sku_history_old_offer_id", "old_offer_id"),
        Index("ix_sku_history_account_old_offer", "account_id", "old_offer_id"),
        Index("ix_sku_history_account_new_offer", "account_id", "new_offer_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    old_offer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    new_offer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )


class OzonCategoryAttribute(Base):
    """Cached Ozon category/type attribute schema metadata for validation & error mapping."""

    __tablename__ = "ozon_category_attributes"

    ozon_category_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ozon_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    attribute_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    attr_type: Mapped[str] = mapped_column(String(64), nullable=False)
    is_required: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    is_collection: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    max_value_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    is_aspect: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    category_dependent: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    attribute_complex_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    complex_is_collection: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    dictionary_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )


# ============================================================================
# 10. Shared Hybrid Ozon Dictionaries (keyed by ozon_category_id + ozon_type_id + attribute_id)
# ============================================================================


class OzonDictionaryCache(Base):
    """Hybrid local Ozon dictionary cache with shop-priority and picture tie-breaking."""

    __tablename__ = "ozon_dictionary_cache"
    __table_args__ = (
        Index(
            "ix_ozon_dict_cache_lookup",
            "ozon_category_id",
            "ozon_type_id",
            "attribute_id",
            "normalized_text",
        ),
        Index(
            "ix_ozon_dict_cache_shop",
            "ozon_category_id",
            "ozon_type_id",
            "attribute_id",
            "used_in_shop",
        ),
    )

    ozon_category_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ozon_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    attribute_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    dictionary_value_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    value_text: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_text: Mapped[str] = mapped_column(Text, nullable=False)
    has_picture: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    used_in_shop: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        onupdate=utcnow,
        server_default=func.now(),
    )


class OzonDictionaryMiss(Base):
    """Negative cache of Ozon dictionary misses (TTL controlled by OZON_NEGATIVE_CACHE_TTL_DAYS)."""

    __tablename__ = "ozon_dictionary_misses"

    ozon_category_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ozon_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    attribute_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    normalized_query: Mapped[str] = mapped_column(String(512), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )


class Alias(Base):
    """Shop-curated synonym mapping to exact Ozon dictionary_value_id with self-healing is_stale."""

    __tablename__ = "aliases"

    ozon_category_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ozon_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    attribute_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    normalized_source_text: Mapped[str] = mapped_column(String(512), primary_key=True)
    dictionary_value_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resolved_text: Mapped[str] = mapped_column(Text, nullable=False)
    is_stale: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )


# ============================================================================
# 11–12. Persistent Background Jobs Queue & Operational / AI Logs
# ============================================================================


class BackgroundJob(Base):
    """Persistent DB job queue protected by two partial unique indexes on active jobs."""

    __tablename__ = "background_jobs"
    __table_args__ = (
        CheckConstraint(_sql_in_list("job_type", JOB_TYPES), name="valid_job_type"),
        CheckConstraint(_sql_in_list("status", JOB_STATUSES), name="valid_status"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_background_jobs_queue", "status", "job_type", "created_at"),
        Index(
            "uq_background_jobs_active_item",
            "item_id",
            "job_type",
            unique=True,
            sqlite_where=sa.text(ACTIVE_ITEM_JOB_WHERE_SQL),
            postgresql_where=sa.text(ACTIVE_ITEM_JOB_WHERE_SQL),
        ),
        Index(
            "uq_background_jobs_active_account",
            "account_id",
            "job_type",
            unique=True,
            sqlite_where=sa.text(ACTIVE_ACCOUNT_JOB_WHERE_SQL),
            postgresql_where=sa.text(ACTIVE_ACCOUNT_JOB_WHERE_SQL),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=True,
    )
    account_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="CASCADE"),
        nullable=True,
    )
    triggered_by_user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
    )
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="queued",
        server_default="queued",
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class WorkLog(Base):
    """Completed upload/restore operations log for shift summaries and v3 payroll."""

    __tablename__ = "work_log"
    __table_args__ = (
        CheckConstraint(
            _sql_in_list("operation_type", WORK_LOG_OPERATIONS),
            name="valid_operation_type",
        ),
        CheckConstraint("length(offer_id) > 0", name="offer_id_not_empty"),
        Index("ix_work_log_account_created", "account_id", "created_at"),
        Index("ix_work_log_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    account_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("ozon_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    operation_type: Mapped[str] = mapped_column(String(32), nullable=False)
    offer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )


class AiUsageLog(Base):
    """Token and estimated USD cost log for AI daily budget enforcement."""

    __tablename__ = "ai_usage_log"
    __table_args__ = (
        CheckConstraint("prompt_tokens >= 0", name="prompt_tokens_non_negative"),
        CheckConstraint(
            "completion_tokens >= 0",
            name="completion_tokens_non_negative",
        ),
        CheckConstraint("estimated_cost_usd >= 0", name="cost_non_negative"),
        CheckConstraint("length(trim(status)) > 0", name="status_not_empty"),
        Index("ix_ai_usage_log_created_status", "created_at", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    completion_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa.text("0"),
    )
    estimated_cost_usd: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        server_default=sa.text("0.0"),
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utcnow,
        server_default=func.now(),
    )
