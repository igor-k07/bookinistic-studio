"""Pure domain validation, hashing, `old_price` calculation, and soft profile checks."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Iterable, Mapping
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any

from backend.db.models import BookDetails, CategoryProfile, Item, ItemPhoto, OzonAccount
from backend.db.search import clean_isbn_query
from backend.services.item_patch.errors import InvalidPatchFieldError
from backend.services.item_patch.storage import _read_current_field_value
from backend.services.item_patch.types import (
    ALL_DIRECT_EDITABLE_FIELDS,
    NON_LOCKABLE_CONTROL_FIELDS,
    NULLABLE_STRING_FIELDS,
)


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
            if (
                s_name.startswith("extra_attributes_json.")
                or s_name in ALL_DIRECT_EDITABLE_FIELDS
            ):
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
