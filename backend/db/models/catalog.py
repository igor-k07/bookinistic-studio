"""Contour 3 ORM models: category profiles, Ozon attribute schemas, hybrid dictionary cache, and aliases."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.models.base import (
    DEFAULT_SKU_COUNTER_DIGITS,
    MAX_SKU_CODE_LENGTH,
    MAX_SKU_COUNTER_DIGITS,
    MIN_SKU_COUNTER_DIGITS,
    Base,
    UTCDateTime,
    utcnow,
)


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
            f"length(trim(sku_code)) BETWEEN 1 AND {MAX_SKU_CODE_LENGTH}",
            name="sku_code_length",
        ),
        CheckConstraint(
            f"sku_min_digits BETWEEN {MIN_SKU_COUNTER_DIGITS} AND {MAX_SKU_COUNTER_DIGITS}",
            name="sku_min_digits_range",
        ),
        CheckConstraint("packaging_mm >= 0", name="packaging_mm_non_negative"),
        CheckConstraint("packaging_g >= 0", name="packaging_g_non_negative"),
        CheckConstraint("max_photos_single >= 1", name="max_photos_single_min_one"),
        CheckConstraint("max_photos_bundle >= 1", name="max_photos_bundle_min_one"),
        CheckConstraint(
            "(ozon_category_id IS NULL AND ozon_type_id IS NULL) "
            "OR (ozon_category_id IS NOT NULL AND ozon_type_id IS NOT NULL "
            "AND ozon_category_id > 0 AND ozon_type_id > 0)",
            name="ozon_binding_pair",
        ),
    )

    category_code: Mapped[str] = mapped_column(String(16), primary_key=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )
    sku_code: Mapped[str] = mapped_column(String(MAX_SKU_CODE_LENGTH), nullable=False)
    sku_min_digits: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_SKU_COUNTER_DIGITS,
        server_default=sa.text(str(DEFAULT_SKU_COUNTER_DIGITS)),
    )
    sku_previous_min_digits_json: Mapped[list[int] | None] = mapped_column(
        JSON,
        nullable=True,
    )
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    ozon_category_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ozon_type_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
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
    annotation_defect_warning: Mapped[str] = mapped_column(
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


class OzonCategoryAttribute(Base):
    """Cached Ozon category/type attribute schema metadata for validation & error mapping."""

    __tablename__ = "ozon_category_attributes"

    ozon_category_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ozon_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    attribute_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    prompt_value_ids_json: Mapped[list[int] | None] = mapped_column(JSON, nullable=True)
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
