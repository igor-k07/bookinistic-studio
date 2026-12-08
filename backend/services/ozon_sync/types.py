"""Shared domain types and small normalization helpers for catalog sync."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from backend.services.ozon_client import OzonRow

Pair = tuple[int, int]
ProfileTargets = dict[Pair, list[tuple[str, str | None]]]
DictionaryKey = tuple[int, int, int, int]


@dataclass(frozen=True)
class CatalogProduct:
    product_id: int
    listed: OzonRow
    info: OzonRow
    details: OzonRow

    @property
    def archived(self) -> bool:
        flag = self.info.get("is_archived")
        if type(flag) is bool:
            return flag
        return self.listed.get("archived") is True or self.listed.get("is_archived") is True

    @property
    def category_id(self) -> int | None:
        return positive_id(self.info.get("description_category_id")) or positive_id(self.details.get("description_category_id"))

    @property
    def type_id(self) -> int | None:
        return positive_id(self.info.get("type_id")) or positive_id(self.details.get("type_id"))

    @property
    def offer_id(self) -> str | None:
        return next((
            row["offer_id"] for row in (self.info, self.details, self.listed)
            if trimmed_text(row.get("offer_id"))
        ), None)


@dataclass(frozen=True)
class DictionaryValue:
    text: str
    has_picture: bool | None
    used: bool


@dataclass
class CatalogSyncResult:
    added: int = 0
    refreshed: int = 0
    skipped: int = 0
    without_attributes: int = 0
    barcode_generation_allowed: bool | None = None


def positive_id(value: Any) -> int | None:
    return value if type(value) is int and 0 < value <= 2**63 - 1 else None


def trimmed_text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def object_rows(value: Any) -> Iterable[OzonRow]:
    return (row for row in value if isinstance(row, dict)) if isinstance(value, list) else ()


def nonempty_strings(value: Any) -> list[str]:
    return [entry for entry in value if isinstance(entry, str) and entry] if isinstance(value, list) else []


def rounded_integer(
    value: Any, *, factor: int = 1, allow_rounded_zero: bool = False, zero_is_empty: bool = False,
) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        scaled = Decimal(str(value)) * factor
        if not scaled.is_finite() or not 0 <= scaled <= 2**31 - 1:
            return None
        if zero_is_empty and scaled == 0:
            return None
        rounded = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, OverflowError):
        return None
    return rounded if rounded or allow_rounded_zero else None
