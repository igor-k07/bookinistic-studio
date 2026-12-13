"""Contour 2 ORM models: Ozon accounts, listings, SKU counters, allocations, and rename history."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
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
    ALLOCATION_REASONS,
    MAX_SKU_CODE_LENGTH,
    OZON_STATUSES,
    RESTORE_STAGES,
    Base,
    UTCDateTime,
    _sql_in_list,
    utcnow,
)

if TYPE_CHECKING:
    from backend.db.models.core import Item


# ============================================================================
# 6–8. Ozon Accounts, Listings & SKU Numbering / Excel Pools
# ============================================================================


class OzonAccount(Base):
    """Ozon cabinet settings (stores ONLY env variable names, never raw API secrets)."""

    __tablename__ = "ozon_accounts"
    __table_args__ = (
        UniqueConstraint("code", name="uq_ozon_accounts_code"),
        CheckConstraint(
            f"length(trim(code)) BETWEEN 1 AND {MAX_SKU_CODE_LENGTH}",
            name="code_length",
        ),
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
    code: Mapped[str] = mapped_column(String(MAX_SKU_CODE_LENGTH), nullable=False)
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
    price_warning_pct: Mapped[int] = mapped_column(Integer, default=50, server_default=sa.text("50"))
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
