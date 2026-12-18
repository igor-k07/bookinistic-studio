"""Contour 1 ORM models: users, neutral physical item core, book details, ISBNs, snapshots, and photos."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.db.models.base import (
    ISBN_SOURCES,
    PHOTO_ROLES,
    STOCK_STATUSES,
    STORAGE_LOCATIONS,
    USER_ROLES,
    WORKFLOW_STATUSES,
    Base,
    UTCDateTime,
    _sql_in_list,
    generate_uuid_str,
    utcnow,
)

if TYPE_CHECKING:
    from backend.db.models.ozon import OzonListing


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
        Index(
            "ix_items_deleted_shift_activity",
            "deleted_at",
            "shift_activity_at",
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
    shift_activity_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(),
        nullable=True,
    )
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
    barcode_isbns_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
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
