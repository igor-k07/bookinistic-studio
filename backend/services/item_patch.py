"""Field-level `PATCH`, background worker merge, soft delete, and `review_confirmed` guard.

Implements ARCHITECTURE.md §3.1, §5.3–5.4, §6.4, ADR-006/007/012/016, and AGENTS.md
invariants #3, #4, #5, #6, #7, #8, #10, #11, #12, #13:
- Atomic write serialization via `lock_for_write` (`BEGIN IMMEDIATE` on SQLite /
  `SELECT ... FOR UPDATE` on PostgreSQL).
- Zero false `409 Conflict` when `version` grew due to background workers (`recognize_item`,
  `ozon_poll_task`, etc.) or disjoint human field edits; `409` is raised ONLY on same-field
  human-vs-human collision (`human_version > base_version` with a different value) or while
  an Ozon upload/restore is actively in flight.
- Unconditional priority of `manual_locks_json` over background workers; clearing a field
  (`None`, `""`, `[]`, `{}`) or passing `unlock_fields` removes its manual lock.
- Hard code-level prohibition against AI/worker writing `price` (and physical dimensions/weight).
- Atomic `expected_photos_hash` check inside the worker's write transaction against stale AI results.
- Automatic reset of `review_confirmed = False` whenever any edit or worker update introduces
  or re-triggers a yellow warning (using DB-stored `CategoryProfile` / `OzonAccount` rules,
  with zero hardcoded business constants).
- Soft delete (`deleted_at`) with Trash restore, active `recognize_item` cancellation, and
  strict preservation of burned `offer_id` / `sku_allocations`.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any, Literal

from sqlalchemy import Select, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.db.models import (
    BackgroundJob,
    BookDetails,
    CategoryProfile,
    Item,
    ItemIsbn,
    ItemPhoto,
    OzonAccount,
    OzonListing,
    SkuHistory,
    utcnow,
)
from backend.db.search import clean_isbn_query, compose_item_search_text
from backend.db.session import lock_for_write

ConflictReason = Literal["field_conflict", "ozon_in_flight", "invalid_base_version"]
WorkerDiscardReason = Literal["item_deleted_or_missing", "stale_photos_hash"]

ITEM_EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "category_code",
        "title",
        "base_title",
        "price",
        "old_price",
        "length_mm",
        "width_mm",
        "height_mm",
        "weight_g",
        "dimensions_include_packaging",
        "is_bundle",
        "bundle_count",
        "defect_chips_json",
        "defect_notes",
        "has_defect",
        "annotation_plot",
        "annotation_final",
        "extra_attributes_json",
        "review_confirmed",
        "stock_status",
        "storage_location",
        "hall_external_id",
    }
)

BOOK_DETAILS_EDITABLE_FIELDS: frozenset[str] = frozenset(
    {
        "authors_json",
        "publisher",
        "year",
        "isbn_clean",
        "isbn_formatted",
        "pages",
        "pages_breakdown_json",
        "print_run",
        "binding",
        "series",
        "translators_json",
        "illustrators_json",
        "language",
        "genre",
        "age_restriction",
    }
)

ALL_DIRECT_EDITABLE_FIELDS: frozenset[str] = (
    ITEM_EDITABLE_FIELDS | BOOK_DETAILS_EDITABLE_FIELDS
)

NON_LOCKABLE_CONTROL_FIELDS: frozenset[str] = frozenset(
    {
        "review_confirmed",
        "stock_status",
        "storage_location",
    }
)

# Fields that AI / recognition workers are NEVER allowed to touch even in full-reset mode
# (AGENTS.md invariant #4 + ARCHITECTURE.md §5.4)
AI_PHYSICAL_PROTECTED_FIELDS: frozenset[str] = frozenset(
    {
        "price",
        "old_price",
        "length_mm",
        "width_mm",
        "height_mm",
        "weight_g",
        "dimensions_include_packaging",
    }
)

NULLABLE_STRING_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "base_title",
        "defect_notes",
        "annotation_plot",
        "annotation_final",
        "hall_external_id",
        "publisher",
        "isbn_clean",
        "isbn_formatted",
        "binding",
        "series",
        "language",
        "genre",
        "age_restriction",
    }
)

OZON_BLOCKING_JOB_TYPES: tuple[str, ...] = ("ozon_upload", "ozon_restore")
ACTIVE_JOB_STATUSES: tuple[str, ...] = ("queued", "running")


class ItemServiceError(Exception):
    """Base domain error for item mutation operations."""


class ItemNotFoundError(ItemServiceError):
    """Raised when the requested `item_id` does not exist."""

    def __init__(self, item_id: str) -> None:
        super().__init__(f"Item '{item_id}' not found")
        self.item_id = item_id


class ItemDeletedError(ItemServiceError):
    """Raised when attempting to mutate a soft-deleted item in Trash."""

    def __init__(self, item_id: str) -> None:
        super().__init__(f"Item '{item_id}' is soft-deleted (in Trash)")
        self.item_id = item_id


class InvalidPatchFieldError(ItemServiceError):
    """Raised when `dirty_fields` contains an unknown or read-only field."""

    def __init__(self, field_name: str) -> None:
        super().__init__(f"Field '{field_name}' cannot be patched")
        self.field_name = field_name


class PriceForbiddenForWorkerError(ItemServiceError):
    """Raised if any background worker attempts to write `price` (AGENTS.md invariant #4)."""


class ItemConflictError(ItemServiceError):
    """Raised on genuine HTTP 409 scenarios (same-field human conflict or active Ozon sync)."""

    def __init__(
        self,
        *,
        item_id: str,
        current_version: int,
        reason: ConflictReason,
        base_version: int | None = None,
        conflicting_fields: Sequence[str] = (),
    ) -> None:
        fields_part = f" fields={list(conflicting_fields)}" if conflicting_fields else ""
        super().__init__(
            f"Conflict on item '{item_id}' (reason={reason}, "
            f"base_version={base_version}, current_version={current_version}{fields_part})"
        )
        self.item_id = item_id
        self.base_version = base_version
        self.current_version = current_version
        self.reason = reason
        self.conflicting_fields = list(conflicting_fields)


@dataclass(slots=True, frozen=True)
class PatchResult:
    """Structured outcome of `patch_item`."""

    item: Item
    version: int
    merged_over_newer_version: bool
    applied_fields: list[str]
    manual_locks: list[str]
    review_confirmed: bool


@dataclass(slots=True, frozen=True)
class WorkerMergeResult:
    """Structured outcome of `apply_worker_fields`."""

    applied: bool
    item: Item | None
    version: int | None
    written_fields: list[str]
    skipped_locked_fields: list[str]
    discard_reason: WorkerDiscardReason | None = None


def apply_soft_delete_filter(
    stmt: Select[Any],
    *,
    include_deleted: bool = False,
    only_deleted: bool = False,
) -> Select[Any]:
    """Filter SQLAlchemy Select query by `Item.deleted_at` (active vs Trash vs all)."""
    if only_deleted:
        return stmt.where(Item.deleted_at.is_not(None))
    if not include_deleted:
        return stmt.where(Item.deleted_at.is_(None))
    return stmt


def compute_photos_hash(photos: Iterable[ItemPhoto]) -> str:
    """Compute deterministic SHA-256 fingerprint of an item's local photos (ARCHITECTURE.md §5.3).

    Remote Ozon CDN links (`photo_role == 'ozon_remote'`) are excluded.
    Returns `""` when the item has 0 local photos.
    """
    local_hashes = sorted(
        p.sha256.strip().lower()
        for p in photos
        if p.photo_role != "ozon_remote" and p.sha256 and p.sha256.strip()
    )
    if not local_hashes:
        return ""
    joined = "|".join(local_hashes)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def calculate_old_price(
    price: int | None,
    account: OzonAccount | None,
) -> int | None:
    """Calculate valid Ozon `old_price` strictly from `OzonAccount` DB settings (ADR-016, #13).

    Enforces all 3 live-verified Ozon thresholds without hardcoded magic constants:
    - `price <= low_threshold`: `old_price >= price + min_diff_rub`
    - `low_threshold < price <= high_threshold`: `(old_price - price) / old_price > min_discount_pct%`
      (`floor(price / (1 - min_discount_pct / 100)) + 1`)
    - `price > high_threshold`: `old_price >= price + high_min_diff_rub`
    """
    if price is None or price <= 0 or account is None or not account.old_price_enabled:
        return None

    dec_price = Decimal(price)
    markup_pct = Decimal(account.old_price_markup_pct)
    markup_candidate = int(
        (dec_price * (Decimal(100) + markup_pct) / Decimal(100)).to_integral_value(
            rounding=ROUND_HALF_UP
        )
    )

    if price <= account.old_price_low_threshold_rub:
        min_valid = price + account.old_price_min_diff_rub
    elif price <= account.old_price_high_threshold_rub:
        discount_fraction = Decimal(str(account.old_price_min_discount_pct)) / Decimal(
            100
        )
        if discount_fraction <= Decimal(0):
            min_valid = price + 1
        elif discount_fraction >= Decimal(1):
            min_valid = markup_candidate
        else:
            ratio = dec_price / (Decimal(1) - discount_fraction)
            min_valid = int(ratio.to_integral_value(rounding=ROUND_FLOOR)) + 1
    else:
        min_valid = price + account.old_price_high_min_diff_rub

    return max(markup_candidate, min_valid)


def _is_cleared_value(field_name: str, value: Any) -> bool:
    """Return True if a human edit clears the field (triggering automatic unlock)."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    if field_name == "has_defect":
        return False
    return False


def _normalize_field_value(field_name: str, value: Any) -> Any:
    """Normalize incoming field value before persistence and equality comparison."""
    base_name = (
        field_name.split(".", 1)[0]
        if field_name.startswith("extra_attributes_json.")
        else field_name
    )
    if base_name in NULLABLE_STRING_FIELDS and isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if base_name == "isbn_clean":
            cleaned = clean_isbn_query(stripped)
            return cleaned if cleaned is not None else stripped
        return value
    if field_name.startswith("extra_attributes_json.") and isinstance(value, str):
        return value.strip() or None
    return value


def _validate_and_expand_fields(
    raw_fields: Mapping[str, Any],
    existing_extra: Mapping[str, Any],
    *,
    allow_control_fields: bool,
) -> dict[str, Any]:
    """Validate field names and expand `extra_attributes_json` into granular key operations."""
    expanded: dict[str, Any] = {}
    for raw_key, raw_val in raw_fields.items():
        if raw_key.startswith("extra_attributes_json."):
            subkey = raw_key.split(".", 1)[1].strip()
            if not subkey:
                raise InvalidPatchFieldError(raw_key)
            expanded[f"extra_attributes_json.{subkey}"] = _normalize_field_value(
                raw_key,
                raw_val,
            )
            continue

        if raw_key not in ALL_DIRECT_EDITABLE_FIELDS:
            raise InvalidPatchFieldError(raw_key)

        if not allow_control_fields and raw_key in NON_LOCKABLE_CONTROL_FIELDS:
            raise InvalidPatchFieldError(raw_key)

        if raw_key == "extra_attributes_json":
            if not isinstance(raw_val, Mapping):
                raise InvalidPatchFieldError(raw_key)
            if len(raw_val) == 0 and len(existing_extra) > 0:
                # Explicit clear of all extra attributes via `{}`
                for old_subkey in existing_extra:
                    expanded[f"extra_attributes_json.{old_subkey}"] = None
            else:
                for subkey, subval in raw_val.items():
                    s_key = str(subkey).strip()
                    if not s_key:
                        raise InvalidPatchFieldError(raw_key)
                    expanded[f"extra_attributes_json.{s_key}"] = _normalize_field_value(
                        f"extra_attributes_json.{s_key}",
                        subval,
                    )
            continue

        expanded[raw_key] = _normalize_field_value(raw_key, raw_val)

    return expanded


def _read_current_field_value(
    item: Item,
    book_details: BookDetails | None,
    field_name: str,
) -> Any:
    """Read current persisted value of a direct or `extra_attributes_json.<key>` field."""
    if field_name.startswith("extra_attributes_json."):
        subkey = field_name.split(".", 1)[1]
        return (item.extra_attributes_json or {}).get(subkey)
    if field_name in ITEM_EDITABLE_FIELDS:
        return getattr(item, field_name)
    if field_name in BOOK_DETAILS_EDITABLE_FIELDS:
        if book_details is None:
            if field_name in {"authors_json", "translators_json", "illustrators_json"}:
                return []
            return None
        return getattr(book_details, field_name)
    raise InvalidPatchFieldError(field_name)


def _write_field_value(
    item: Item,
    book_details_holder: list[BookDetails | None],
    session: AsyncSession,
    field_name: str,
    value: Any,
) -> None:
    """Write normalized value onto `Item`, `BookDetails`, or `extra_attributes_json`."""
    if field_name.startswith("extra_attributes_json."):
        subkey = field_name.split(".", 1)[1]
        updated_extra = dict(item.extra_attributes_json or {})
        if value is None or (isinstance(value, str) and not value.strip()):
            updated_extra.pop(subkey, None)
        else:
            updated_extra[subkey] = copy.deepcopy(value)
        item.extra_attributes_json = updated_extra
        return

    if field_name in ITEM_EDITABLE_FIELDS:
        setattr(item, field_name, copy.deepcopy(value))
        return

    if field_name in BOOK_DETAILS_EDITABLE_FIELDS:
        bd = book_details_holder[0]
        if bd is None:
            bd = BookDetails(item_id=item.id)
            item.book_details = bd
            session.add(bd)
            book_details_holder[0] = bd
        if value is None and field_name in {
            "authors_json",
            "translators_json",
            "illustrators_json",
        }:
            setattr(bd, field_name, [])
        else:
            setattr(bd, field_name, copy.deepcopy(value))
        return

    raise InvalidPatchFieldError(field_name)


def _sync_primary_isbn(
    item: Item,
    isbn_clean: str | None,
    isbn_formatted: str | None,
    *,
    source: Literal["barcode", "ocr", "manual"],
) -> None:
    """Keep `item_isbns` primary row aligned when `book_details.isbn_clean` changes."""
    if not isbn_clean:
        for entry in item.isbns:
            if entry.is_primary:
                entry.is_primary = False
        return

    matched: ItemIsbn | None = None
    for entry in item.isbns:
        if entry.isbn_clean.upper() == isbn_clean.upper():
            matched = entry
            entry.is_primary = True
            if isbn_formatted:
                entry.isbn_formatted = isbn_formatted
        elif entry.is_primary:
            entry.is_primary = False

    if matched is None:
        item.isbns.append(
            ItemIsbn(
                item_id=item.id,
                isbn_clean=isbn_clean,
                isbn_formatted=isbn_formatted,
                is_primary=True,
                source=source,
            )
        )


def _yellow_warning_signature(field_meta: Mapping[str, Any]) -> dict[str, Any]:
    """Capture yellow-status fields and their warning payloads to detect new yellow alerts."""
    sig: dict[str, Any] = {}
    for field_name, meta in field_meta.items():
        if isinstance(meta, Mapping) and meta.get("status") == "yellow":
            sig[field_name] = (
                meta.get("warnings"),
                meta.get("soft_warnings"),
                meta.get("conflict_hint"),
                meta.get("dictionary_value_id"),
            )
    return sig


def _resolve_effective_profile_settings(
    item: Item,
    profile: CategoryProfile | None,
    account: OzonAccount | None,
) -> dict[str, Any]:
    """Merge `CategoryProfile` settings with per-account `profile_overrides_json` (#13)."""
    settings: dict[str, Any] = {
        "price_min": profile.price_min if profile is not None else None,
        "price_max": profile.price_max if profile is not None else None,
        "price_must_end_with": (
            profile.price_must_end_with if profile is not None else None
        ),
        "field_rules_json": (
            dict(profile.field_rules_json or {}) if profile is not None else {}
        ),
    }
    if account is not None and isinstance(account.profile_overrides_json, Mapping):
        cat_override = account.profile_overrides_json.get(item.category_code)
        if isinstance(cat_override, Mapping):
            for key in ("price_min", "price_max", "price_must_end_with"):
                if key in cat_override:
                    settings[key] = cat_override[key]
            if isinstance(cat_override.get("field_rules_json"), Mapping):
                merged_rules = dict(settings["field_rules_json"])
                merged_rules.update(cat_override["field_rules_json"])
                settings["field_rules_json"] = merged_rules
    return settings


def _apply_profile_soft_validations(
    item: Item,
    book_details: BookDetails | None,
    field_meta: dict[str, Any],
    touched_fields: Iterable[str],
    effective_settings: Mapping[str, Any],
) -> None:
    """Evaluate DB-configured soft price checks and `field_rules_json` without magic constants."""
    touched = set(touched_fields)

    if "price" in touched:
        price_meta = dict(field_meta.get("price") or {})
        soft_warnings: list[dict[str, str]] = []
        price = item.price
        if price is not None:
            price_min = effective_settings.get("price_min")
            price_max = effective_settings.get("price_max")
            must_end = effective_settings.get("price_must_end_with")

            if price_min is not None and price < int(price_min):
                soft_warnings.append(
                    {
                        "code": "price_below_min",
                        "message": f"Цена {price} ₽ ниже минимального порога ({price_min} ₽)",
                    }
                )
            if price_max is not None and price > int(price_max):
                soft_warnings.append(
                    {
                        "code": "price_above_max",
                        "message": f"Цена {price} ₽ выше максимального порога ({price_max} ₽)",
                    }
                )
            if must_end and not str(price).endswith(str(must_end)):
                soft_warnings.append(
                    {
                        "code": "price_ending_mismatch",
                        "message": f"Цена {price} ₽ не оканчивается на '{must_end}'",
                    }
                )

        if soft_warnings:
            price_meta["soft_warnings"] = soft_warnings
            if price_meta.get("status") != "red":
                price_meta["status"] = "yellow"
        else:
            price_meta.pop("soft_warnings", None)
            if not price_meta.get("warnings") and price_meta.get("status") == "yellow":
                price_meta["status"] = (
                    "green" if price is not None else price_meta.get("status", "green")
                )
            elif price is not None and "status" not in price_meta:
                price_meta["status"] = "green"
        field_meta["price"] = price_meta

    field_rules = effective_settings.get("field_rules_json") or {}
    if isinstance(field_rules, Mapping):
        for fname in touched:
            rule = field_rules.get(fname)
            if not isinstance(rule, Mapping):
                continue
            level = rule.get("level")
            if level not in {"shop_recommended", "shop_required"}:
                continue

            cur_val = _read_current_field_value(item, book_details, fname)
            is_empty = _is_cleared_value(fname, cur_val)
            fmeta = dict(field_meta.get(fname) or {})
            existing_soft = [
                w
                for w in (fmeta.get("soft_warnings") or [])
                if isinstance(w, Mapping)
                and w.get("code") not in {"shop_recommended_empty", "shop_required_empty"}
            ]
            if is_empty:
                if level == "shop_required":
                    existing_soft.append(
                        {
                            "code": "shop_required_empty",
                            "message": f"Поле '{fname}' обязательно по стандарту магазина",
                        }
                    )
                    fmeta["soft_warnings"] = existing_soft
                    fmeta["status"] = "red"
                else:
                    existing_soft.append(
                        {
                            "code": "shop_recommended_empty",
                            "message": f"Рекомендуется заполнить поле '{fname}'",
                        }
                    )
                    fmeta["soft_warnings"] = existing_soft
                    if fmeta.get("status") != "red":
                        fmeta["status"] = "yellow"
            else:
                if existing_soft:
                    fmeta["soft_warnings"] = existing_soft
                else:
                    fmeta.pop("soft_warnings", None)
                    if not fmeta.get("warnings") and fmeta.get("status") in {
                        "yellow",
                        "red",
                    }:
                        fmeta["status"] = "green"
            field_meta[fname] = fmeta


def reevaluate_item_soft_validations(
    item: Item,
    profile: CategoryProfile | None,
    account: OzonAccount | None,
) -> None:
    """Re-evaluate soft price & `field_rules_json` checks on context change (cabinet/category switch).

    Resets `item.review_confirmed = False` whenever any new or changed yellow warning appears.
    """
    current_meta: dict[str, Any] = copy.deepcopy(item.field_meta_json or {})
    prev_yellow_sig = _yellow_warning_signature(current_meta)
    effective_settings = _resolve_effective_profile_settings(item, profile, account)
    field_rules = effective_settings.get("field_rules_json")
    fields_to_check: set[str] = {"price"}
    if isinstance(field_rules, Mapping):
        for fname in field_rules:
            s_name = str(fname)
            if s_name.startswith("extra_attributes_json.") or s_name in ALL_DIRECT_EDITABLE_FIELDS:
                fields_to_check.add(s_name)

    _apply_profile_soft_validations(
        item,
        item.book_details,
        current_meta,
        fields_to_check,
        effective_settings,
    )
    new_yellow_sig = _yellow_warning_signature(current_meta)
    has_new_or_changed_yellow = any(
        k not in prev_yellow_sig or new_yellow_sig[k] != prev_yellow_sig[k]
        for k in new_yellow_sig
    )
    if has_new_or_changed_yellow:
        item.review_confirmed = False
    item.field_meta_json = current_meta


async def _has_active_ozon_flight(session: AsyncSession, item: Item) -> bool:
    """Return True if item is actively being uploaded/restored to Ozon."""
    if item.workflow_status == "ozon_processing":
        return True
    if any(lst.ozon_status == "processing" for lst in item.listings):
        return True

    active_job_stmt = select(
        exists(
            select(1).where(
                BackgroundJob.item_id == item.id,
                BackgroundJob.job_type.in_(OZON_BLOCKING_JOB_TYPES),
                BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
    )
    return bool(await session.scalar(active_job_stmt))


async def _load_item_context_for_write(
    session: AsyncSession,
    item_id: str,
) -> tuple[
    Item | None,
    CategoryProfile | None,
    OzonAccount | None,
    list[SkuHistory],
]:
    """Acquire write lock and load Item with relations, CategoryProfile, OzonAccount, SkuHistory."""
    stmt = (
        select(Item)
        .where(Item.id == item_id)
        .options(
            selectinload(Item.book_details),
            selectinload(Item.isbns),
            selectinload(Item.photos),
            selectinload(Item.listings).selectinload(OzonListing.account),
        )
    )
    result = await lock_for_write(session, stmt)
    item = result.scalar_one_or_none()
    if item is None:
        return None, None, None, []

    profile = await session.get(
        CategoryProfile,
        item.category_code,
        populate_existing=True,
    )
    account: OzonAccount | None = (
        item.listings[0].account if item.listings else None
    )
    hist_rows = list(
        (
            await session.scalars(
                select(SkuHistory).where(SkuHistory.item_id == item.id)
            )
        ).all()
    )
    return item, profile, account, hist_rows


async def soft_delete_item(
    session: AsyncSession,
    item_id: str,
    *,
    commit: bool = True,
) -> Item:
    """Soft-delete an item to Trash (`deleted_at = utcnow()`) without losing drafts or SKUs."""
    item, _, _, _ = await _load_item_context_for_write(session, item_id)
    if item is None:
        raise ItemNotFoundError(item_id)

    if item.deleted_at is not None:
        if commit:
            await session.commit()
        return item

    if await _has_active_ozon_flight(session, item):
        raise ItemConflictError(
            item_id=item.id,
            current_version=item.version,
            reason="ozon_in_flight",
        )

    now = utcnow()

    # Cancel any queued/running AI recognition jobs for this item
    active_ai_jobs = list(
        (
            await session.scalars(
                select(BackgroundJob).where(
                    BackgroundJob.item_id == item.id,
                    BackgroundJob.job_type == "recognize_item",
                    BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
                )
            )
        ).all()
    )
    for job in active_ai_jobs:
        job.status = "cancelled"
        job.finished_at = now

    if item.workflow_status == "recognizing":
        item.workflow_status = "draft"

    item.deleted_at = now
    item.updated_at = now
    item.version += 1

    await session.flush()
    if commit:
        await session.commit()
    return item


async def restore_deleted_item(
    session: AsyncSession,
    item_id: str,
    *,
    commit: bool = True,
) -> Item:
    """Restore a soft-deleted item from Trash (`deleted_at = None`) preserving all fields."""
    item, _, _, sku_hist = await _load_item_context_for_write(session, item_id)
    if item is None:
        raise ItemNotFoundError(item_id)

    if item.deleted_at is None:
        if commit:
            await session.commit()
        return item

    now = utcnow()
    item.deleted_at = None
    item.updated_at = now
    item.version += 1
    item.search_text = compose_item_search_text(
        item,
        book_details=item.book_details,
        isbns=item.isbns,
        listings=item.listings,
        sku_history_entries=sku_hist,
    )

    await session.flush()
    if commit:
        await session.commit()
    return item


async def patch_item(
    session: AsyncSession,
    item_id: str,
    *,
    base_version: int,
    dirty_fields: Mapping[str, Any],
    unlock_fields: Sequence[str] = (),
    field_meta_updates: Mapping[str, Mapping[str, Any]] | None = None,
    client_id: str | None = None,
    commit: bool = True,
) -> PatchResult:
    """Apply a field-level human `PATCH` with worker-friendly optimistic merge.

    Rules (ARCHITECTURE.md §3.1, §5.4, ADR-012):
    - If `item.version > base_version` because of background workers (`recognize_item`,
      `ozon_poll_task`, `ozon_sync`) or disjoint edits on other fields, merges `dirty_fields`
      on top of the latest version WITHOUT returning `409 Conflict`.
    - Raises `ItemConflictError` (`409`) ONLY if:
        1. The card is actively in flight to Ozon (`ozon_processing` / active upload or restore);
        2. `base_version < 1` or `base_version > item.version`;
        3. Another human edit modified the SAME field after `base_version` (`human_version > base_version`)
           to a DIFFERENT value than requested.
    - Non-empty human edits add fields to `manual_locks_json`; clearing a field (`None`, `""`,
      `[]`, `{}`) or passing `unlock_fields` removes it from `manual_locks_json`.
    - Any new or re-triggered yellow warning resets `review_confirmed = False`.
    """
    if base_version < 1:
        raise ItemConflictError(
            item_id=item_id,
            base_version=base_version,
            current_version=1,
            reason="invalid_base_version",
        )

    item, profile, account, sku_hist = await _load_item_context_for_write(
        session,
        item_id,
    )
    if item is None:
        raise ItemNotFoundError(item_id)
    if item.deleted_at is not None:
        raise ItemDeletedError(item_id)

    if await _has_active_ozon_flight(session, item):
        raise ItemConflictError(
            item_id=item.id,
            base_version=base_version,
            current_version=item.version,
            reason="ozon_in_flight",
        )

    if base_version > item.version:
        raise ItemConflictError(
            item_id=item.id,
            base_version=base_version,
            current_version=item.version,
            reason="invalid_base_version",
        )

    expanded_dirty = _validate_and_expand_fields(
        dirty_fields,
        item.extra_attributes_json or {},
        allow_control_fields=True,
    )
    for uf in unlock_fields:
        if not uf.startswith("extra_attributes_json.") and uf not in ALL_DIRECT_EDITABLE_FIELDS:
            raise InvalidPatchFieldError(uf)

    old_category_code = item.category_code
    category_changing = (
        "category_code" in expanded_dirty
        and expanded_dirty["category_code"] != old_category_code
    )
    if category_changing:
        new_cat_code = expanded_dirty["category_code"]
        if not isinstance(new_cat_code, str) or not new_cat_code.strip():
            raise InvalidPatchFieldError("category_code")
        if any(
            lst.ozon_product_id is not None
            or lst.last_task_id is not None
            or lst.ozon_status in {"active", "archived", "processing"}
            for lst in item.listings
        ):
            raise InvalidPatchFieldError("category_code")

    current_meta: dict[str, Any] = copy.deepcopy(item.field_meta_json or {})
    prev_yellow_sig = _yellow_warning_signature(current_meta)
    merged_over_newer = base_version < item.version

    # Detect genuine human-vs-human collision on overlapping fields
    if merged_over_newer and expanded_dirty:
        conflicting: list[str] = []
        for fname, incoming_val in expanded_dirty.items():
            fmeta = current_meta.get(fname)
            last_human_ver = (
                int(fmeta.get("human_version") or 0)
                if isinstance(fmeta, Mapping)
                else 0
            )
            if last_human_ver > base_version:
                cur_val = _read_current_field_value(item, item.book_details, fname)
                last_client = (
                    fmeta.get("client_id") if isinstance(fmeta, Mapping) else None
                )
                same_client = (
                    client_id is not None
                    and last_client is not None
                    and client_id == last_client
                )
                if not same_client and cur_val != incoming_val:
                    conflicting.append(fname)

        if conflicting:
            raise ItemConflictError(
                item_id=item.id,
                base_version=base_version,
                current_version=item.version,
                reason="field_conflict",
                conflicting_fields=conflicting,
            )

    # No-op idempotent fast path when nothing actually changes
    has_any_mutation = bool(expanded_dirty or unlock_fields or field_meta_updates)
    if not has_any_mutation:
        if commit:
            await session.commit()
        return PatchResult(
            item=item,
            version=item.version,
            merged_over_newer_version=merged_over_newer,
            applied_fields=[],
            manual_locks=list(item.manual_locks_json or []),
            review_confirmed=item.review_confirmed,
        )

    # Check if this is an exact retry of an already-applied human PATCH
    if (
        merged_over_newer
        and expanded_dirty
        and not unlock_fields
        and not field_meta_updates
        and all(
            _read_current_field_value(item, item.book_details, k) == v
            for k, v in expanded_dirty.items()
        )
    ):
        if commit:
            await session.commit()
        return PatchResult(
            item=item,
            version=item.version,
            merged_over_newer_version=True,
            applied_fields=[],
            manual_locks=list(item.manual_locks_json or []),
            review_confirmed=item.review_confirmed,
        )

    next_version = item.version + 1
    manual_locks = set(item.manual_locks_json or [])
    bd_holder: list[BookDetails | None] = [item.book_details]
    applied_fields: list[str] = []

    for fname, val in expanded_dirty.items():
        _write_field_value(item, bd_holder, session, fname, val)
        applied_fields.append(fname)

        if fname not in NON_LOCKABLE_CONTROL_FIELDS:
            if _is_cleared_value(fname, val):
                manual_locks.discard(fname)
            else:
                manual_locks.add(fname)

        fmeta = dict(current_meta.get(fname) or {})
        fmeta["human_version"] = next_version
        fmeta["source"] = "human"
        if client_id is not None:
            fmeta["client_id"] = client_id
        current_meta[fname] = fmeta

    for uf in unlock_fields:
        manual_locks.discard(uf)

    # Auto-derive `has_defect` when defect chips/notes change without explicit `has_defect`
    if (
        ("defect_chips_json" in expanded_dirty or "defect_notes" in expanded_dirty)
        and "has_defect" not in expanded_dirty
    ):
        item.has_defect = bool(item.defect_chips_json) or bool(
            (item.defect_notes or "").strip()
        )

    # Auto-sum `pages_breakdown_json` for multi-volume bundles if `pages` not explicitly set
    bd = bd_holder[0]
    if (
        bd is not None
        and "pages_breakdown_json" in expanded_dirty
        and "pages" not in expanded_dirty
    ):
        if bd.pages_breakdown_json:
            bd.pages = sum(int(p) for p in bd.pages_breakdown_json)
        elif "pages" not in manual_locks:
            bd.pages = None

    # Keep `item_isbns` synchronized when `isbn_clean` / `isbn_formatted` is edited
    if bd is not None and (
        "isbn_clean" in expanded_dirty or "isbn_formatted" in expanded_dirty
    ):
        _sync_primary_isbn(
            item,
            bd.isbn_clean,
            bd.isbn_formatted,
            source="manual",
        )

    # If `category_code` changed on a pre-upload draft, reload CategoryProfile and detach any
    # pre-assigned SKU from the old category (leaving it permanently burned in `sku_allocations`).
    extra_validation_fields: set[str] = set()
    if category_changing:
        profile = await session.get(
            CategoryProfile,
            item.category_code,
            populate_existing=True,
        )
        now_cat = utcnow()
        for lst in item.listings:
            if lst.ozon_product_id is None and (lst.offer_id or lst.pending_offer_id):
                lst.offer_id = None
                lst.pending_offer_id = None
                lst.updated_at = now_cat
        extra_validation_fields.add("price")
        if profile is not None and isinstance(profile.field_rules_json, Mapping):
            for r_field in profile.field_rules_json:
                s_field = str(r_field)
                if (
                    s_field.startswith("extra_attributes_json.")
                    or s_field in ALL_DIRECT_EDITABLE_FIELDS
                ):
                    extra_validation_fields.add(s_field)

    # Auto-recalculate `old_price` when `price` changes (unless `old_price` is manually locked/patched)
    if (
        "price" in expanded_dirty
        and "old_price" not in expanded_dirty
        and "old_price" not in manual_locks
        and account is not None
    ):
        item.old_price = calculate_old_price(item.price, account)

    # Apply explicit `field_meta_updates` (e.g. user selecting Ozon dictionary_value_id)
    if field_meta_updates:
        for m_field, m_patch in field_meta_updates.items():
            fmeta = dict(current_meta.get(m_field) or {})
            fmeta.update(copy.deepcopy(dict(m_patch)))
            fmeta["human_version"] = next_version
            current_meta[m_field] = fmeta

    # Evaluate DB-driven soft checks (`CategoryProfile` + `OzonAccount.profile_overrides_json`)
    effective_settings = _resolve_effective_profile_settings(item, profile, account)
    _apply_profile_soft_validations(
        item,
        bd_holder[0],
        current_meta,
        set(expanded_dirty.keys()) | extra_validation_fields,
        effective_settings,
    )

    # Reset `review_confirmed` if any field newly entered yellow, changed its yellow warning,
    # or an edited content field produced a yellow warning.
    new_yellow_sig = _yellow_warning_signature(current_meta)
    has_new_or_changed_yellow = any(
        k not in prev_yellow_sig or new_yellow_sig[k] != prev_yellow_sig[k]
        for k in new_yellow_sig
    )
    edited_content_produced_yellow = any(
        fname in new_yellow_sig
        for fname in expanded_dirty
        if fname != "review_confirmed"
    )
    if has_new_or_changed_yellow or edited_content_produced_yellow:
        item.review_confirmed = False

    item.manual_locks_json = sorted(manual_locks)
    item.field_meta_json = current_meta
    item.search_text = compose_item_search_text(
        item,
        book_details=bd_holder[0],
        isbns=item.isbns,
        listings=item.listings,
        sku_history_entries=sku_hist,
    )
    item.version = next_version
    item.updated_at = utcnow()

    await session.flush()
    if commit:
        await session.commit()

    return PatchResult(
        item=item,
        version=item.version,
        merged_over_newer_version=merged_over_newer,
        applied_fields=applied_fields,
        manual_locks=item.manual_locks_json,
        review_confirmed=item.review_confirmed,
    )


async def apply_worker_fields(
    session: AsyncSession,
    item_id: str,
    *,
    worker_fields: Mapping[str, Any],
    field_meta_updates: Mapping[str, Mapping[str, Any]] | None = None,
    recognized_isbns: Sequence[tuple[str, str | None, Literal["barcode", "ocr"]]] = (),
    expected_photos_hash: str | None = None,
    next_workflow_status: str | None = None,
    ignore_manual_locks: bool = False,
    commit: bool = True,
) -> WorkerMergeResult:
    """Apply background worker results (`recognize_item` / `ozon_poll_task`) in a short transaction.

    Enforces:
    1. AGENTS.md #4: `"price"` is strictly forbidden (`PriceForbiddenForWorkerError`), and physical
       dimensions/weight are never overwritten by AI even when `ignore_manual_locks=True`.
    2. AGENTS.md #12: If `expected_photos_hash` is provided and no longer matches the item's
       current local photos, discards the stale AI response atomically without writing anything.
    3. AGENTS.md #8 / ADR-012: Re-reads fresh `manual_locks_json` inside the locked write
       transaction and skips all human-locked fields (storing `worker_suggested` in `field_meta_json`
       for the «Вернуть вариант ИИ» button).
    4. Resets `review_confirmed = False` if any new yellow warning appears.
    """
    if "price" in worker_fields:
        raise PriceForbiddenForWorkerError(
            "Background/AI worker is strictly forbidden from writing 'price' (AGENTS.md #4)"
        )

    item, profile, account, sku_hist = await _load_item_context_for_write(
        session,
        item_id,
    )
    if item is None or item.deleted_at is not None:
        if commit and session.in_transaction():
            await session.commit()
        return WorkerMergeResult(
            applied=False,
            item=None,
            version=None,
            written_fields=[],
            skipped_locked_fields=[],
            discard_reason="item_deleted_or_missing",
        )

    if expected_photos_hash is not None:
        current_photos_hash = compute_photos_hash(item.photos)
        if current_photos_hash != expected_photos_hash:
            if commit and session.in_transaction():
                await session.commit()
            return WorkerMergeResult(
                applied=False,
                item=item,
                version=item.version,
                written_fields=[],
                skipped_locked_fields=[],
                discard_reason="stale_photos_hash",
            )

    expanded_worker = _validate_and_expand_fields(
        worker_fields,
        item.extra_attributes_json or {},
        allow_control_fields=False,
    )
    if "price" in expanded_worker:
        raise PriceForbiddenForWorkerError(
            "Background/AI worker is strictly forbidden from writing 'price' (AGENTS.md #4)"
        )

    fresh_locks = set(item.manual_locks_json or [])
    current_meta: dict[str, Any] = copy.deepcopy(item.field_meta_json or {})
    prev_yellow_sig = _yellow_warning_signature(current_meta)

    next_version = item.version + 1
    bd_holder: list[BookDetails | None] = [item.book_details]
    written_fields: list[str] = []
    skipped_locked_fields: list[str] = []

    for fname, val in expanded_worker.items():
        # Physical dimensions, weight, and prices are never overwritten by AI even in full-reset mode
        if fname in AI_PHYSICAL_PROTECTED_FIELDS:
            skipped_locked_fields.append(fname)
            continue

        is_locked = (not ignore_manual_locks) and (fname in fresh_locks)
        if is_locked:
            skipped_locked_fields.append(fname)
            cur_val = _read_current_field_value(item, bd_holder[0], fname)
            fmeta = dict(current_meta.get(fname) or {})
            fmeta["worker_suggested"] = copy.deepcopy(val)
            if cur_val != val:
                fmeta["conflict_hint"] = {
                    "human_value": copy.deepcopy(cur_val),
                    "worker_value": copy.deepcopy(val),
                }
            current_meta[fname] = fmeta
            continue

        _write_field_value(item, bd_holder, session, fname, val)
        written_fields.append(fname)

        fmeta = dict(current_meta.get(fname) or {})
        fmeta["worker_version"] = next_version
        fmeta["source"] = "worker"
        fmeta.pop("worker_suggested", None)
        fmeta.pop("conflict_hint", None)
        current_meta[fname] = fmeta

    # Auto-derive `has_defect` if worker wrote unlocked defect fields
    if (
        ("defect_chips_json" in written_fields or "defect_notes" in written_fields)
        and "has_defect" not in fresh_locks
        and "has_defect" not in written_fields
    ):
        item.has_defect = bool(item.defect_chips_json) or bool(
            (item.defect_notes or "").strip()
        )

    # Sync primary ISBN & append additional bundle ISBNs into `item_isbns`
    bd = bd_holder[0]
    if bd is not None and "isbn_clean" in written_fields:
        _sync_primary_isbn(
            item,
            bd.isbn_clean,
            bd.isbn_formatted,
            source="ocr",
        )

    existing_isbn_set = {e.isbn_clean.upper() for e in item.isbns}
    has_any_primary = any(e.is_primary for e in item.isbns)
    for clean_code, formatted_code, src in recognized_isbns:
        norm_code = clean_isbn_query(clean_code) or clean_code.strip().upper()
        if not norm_code or norm_code in existing_isbn_set:
            continue
        make_primary = (not has_any_primary) and ("isbn_clean" not in fresh_locks)
        item.isbns.append(
            ItemIsbn(
                item_id=item.id,
                isbn_clean=norm_code,
                isbn_formatted=formatted_code,
                is_primary=make_primary,
                source=src,
            )
        )
        existing_isbn_set.add(norm_code)
        if make_primary:
            has_any_primary = True
            if bd is None:
                bd = BookDetails(item_id=item.id)
                item.book_details = bd
                session.add(bd)
                bd_holder[0] = bd
            bd.isbn_clean = norm_code
            if formatted_code and "isbn_formatted" not in fresh_locks:
                bd.isbn_formatted = formatted_code

    if field_meta_updates:
        for m_field, m_patch in field_meta_updates.items():
            fmeta = dict(current_meta.get(m_field) or {})
            if (not ignore_manual_locks) and (m_field in fresh_locks):
                # Do not overwrite human dictionary selection on locked field; store only warnings/hints
                if "conflict_hint" in m_patch:
                    fmeta["conflict_hint"] = copy.deepcopy(m_patch["conflict_hint"])
                if m_patch.get("status") == "yellow" and fmeta.get("status") != "red":
                    fmeta["worker_warning"] = copy.deepcopy(dict(m_patch))
            else:
                fmeta.update(copy.deepcopy(dict(m_patch)))
                fmeta["worker_version"] = next_version
            current_meta[m_field] = fmeta

    if ignore_manual_locks:
        # Preserve locks on physical fields (price, dimensions, weight) even when resetting text
        fresh_locks = {f for f in fresh_locks if f in AI_PHYSICAL_PROTECTED_FIELDS}
        item.manual_locks_json = sorted(fresh_locks)

    effective_settings = _resolve_effective_profile_settings(item, profile, account)
    _apply_profile_soft_validations(
        item,
        bd_holder[0],
        current_meta,
        written_fields,
        effective_settings,
    )

    new_yellow_sig = _yellow_warning_signature(current_meta)
    if any(
        k not in prev_yellow_sig or new_yellow_sig[k] != prev_yellow_sig[k]
        for k in new_yellow_sig
    ):
        item.review_confirmed = False

    if next_workflow_status is not None:
        item.workflow_status = next_workflow_status

    item.field_meta_json = current_meta
    item.search_text = compose_item_search_text(
        item,
        book_details=bd_holder[0],
        isbns=item.isbns,
        listings=item.listings,
        sku_history_entries=sku_hist,
    )
    item.version = next_version
    item.updated_at = utcnow()

    await session.flush()
    if commit:
        await session.commit()

    return WorkerMergeResult(
        applied=True,
        item=item,
        version=item.version,
        written_fields=written_fields,
        skipped_locked_fields=skipped_locked_fields,
        discard_reason=None,
    )

