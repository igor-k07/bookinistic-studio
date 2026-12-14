"""Pure SKU prefix resolution, canonical formatting, validation, and Ozon payload parsing."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
import unicodedata

from backend.db.models.base import MAX_SKU_CODE_LENGTH, MAX_SKU_PREFIX_LENGTH
from backend.services.sku.errors import (
    InvalidSkuPrefixError,
    SkuNumberOutOfBoundsError,
)
from backend.services.sku.types import (
    MAX_SKU_NUMBER,
    MIN_SKU_NUMBER,
    SKU_COUNTER_DIGITS,
    RemoteSkuMatch,
)

SKU_SEPARATOR_FIELDS = ("sku_shop_separator", "sku_number_separator")
SKU_SEPARATORS = ("", "-", "_")
SKU_PREVIOUS_PREFIXES = "sku_previous_prefixes"

if TYPE_CHECKING:
    from backend.db.models import CategoryProfile, OzonAccount


def _chunked(values: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for idx in range(0, len(values), size):
        yield values[idx : idx + size]


def _chunked_ints(values: Sequence[int], size: int) -> Iterable[Sequence[int]]:
    for idx in range(0, len(values), size):
        yield values[idx : idx + size]


def _norm_nfc_strip(raw: str | None) -> str:
    if not raw:
        return ""
    return unicodedata.normalize("NFC", raw).strip()


def _norm_offer_upper(raw: str | None) -> str:
    return _norm_nfc_strip(raw).upper()


def normalize_sku_code(raw_code: Any, *, label: str) -> str:
    if isinstance(raw_code, str):
        code = _norm_offer_upper(raw_code)
        if code.isalpha() and len(code) <= MAX_SKU_CODE_LENGTH:
            return code
    raise InvalidSkuPrefixError(f"{label} must contain 1 to {MAX_SKU_CODE_LENGTH} letters")


def _combine_prefix(
    shop_code: str, category_code: str, shop_separator: str, number_separator: str,
) -> str:
    if shop_separator not in SKU_SEPARATORS or number_separator not in SKU_SEPARATORS:
        raise InvalidSkuPrefixError("SKU separators must be empty, '-' or '_'")
    prefix = f"{shop_code}{shop_separator}{category_code}{number_separator}"
    if len(prefix) > MAX_SKU_PREFIX_LENGTH:
        raise InvalidSkuPrefixError(
            f"Shop and category codes with separators must fit in {MAX_SKU_PREFIX_LENGTH} characters"
        )
    return prefix


def _category_block(account: OzonAccount, category_code: str) -> Mapping[str, Any]:
    block = (account.profile_overrides_json or {}).get(category_code)
    return block if isinstance(block, Mapping) else {}


def resolve_category_sku_code(
    account: OzonAccount,
    profile: CategoryProfile,
) -> str:
    """Resolve the category SKU prefix from `ozon_accounts.profile_overrides_json` -> `category_profiles.sku_code`."""
    override_code: Any = None
    has_explicit_override = False
    overrides = account.profile_overrides_json
    if isinstance(overrides, Mapping):
        if profile.category_code in overrides:
            cat_block = overrides.get(profile.category_code)
            if isinstance(cat_block, Mapping):
                if "sku_code" in cat_block and cat_block["sku_code"] is not None:
                    override_code = cat_block["sku_code"]
                    has_explicit_override = True
            elif cat_block is not None:
                override_code = cat_block
                has_explicit_override = True

        if not has_explicit_override:
            sku_codes_map = overrides.get("sku_codes")
            if (
                isinstance(sku_codes_map, Mapping)
                and profile.category_code in sku_codes_map
                and sku_codes_map[profile.category_code] is not None
            ):
                override_code = sku_codes_map[profile.category_code]
                has_explicit_override = True

    chosen = override_code if has_explicit_override else profile.sku_code
    return normalize_sku_code(chosen, label=f"Category SKU code for {profile.category_code}")


def resolve_sku_prefix(
    account: OzonAccount,
    profile: CategoryProfile,
) -> tuple[str, str, str]:
    """Return `(shop_code, category_sku_code, full_prefix)` validated against SKU format rules."""
    shop_code = normalize_sku_code(account.code, label="Shop code")
    cat_sku_code = resolve_category_sku_code(account, profile)
    block = _category_block(account, profile.category_code)
    shop_separator, number_separator = (block.get(field, "") for field in SKU_SEPARATOR_FIELDS)
    return shop_code, cat_sku_code, _combine_prefix(
        shop_code, cat_sku_code, shop_separator, number_separator,
    )


def format_offer_id(
    shop_code: str,
    category_sku_code: str,
    number: int,
    *,
    shop_separator: str = "",
    number_separator: str = "",
) -> str:
    """Format the two letter codes and a counter padded to at least five digits."""
    clean_shop = normalize_sku_code(shop_code, label="Shop code")
    clean_cat = normalize_sku_code(category_sku_code, label="Category SKU code")
    prefix = _combine_prefix(clean_shop, clean_cat, shop_separator, number_separator)
    return format_sku_number(prefix, number)


def format_sku_number(prefix: str, number: int) -> str:
    """Append the canonical number to a validated effective prefix."""
    if isinstance(number, bool) or not isinstance(number, int):
        raise SkuNumberOutOfBoundsError(-1)
    if number < MIN_SKU_NUMBER or number > MAX_SKU_NUMBER:
        raise SkuNumberOutOfBoundsError(number)
    return f"{prefix}{number:0{SKU_COUNTER_DIGITS}d}"


def parse_standard_offer_id(
    offer_id: str | None,
    account: OzonAccount,
    profile: CategoryProfile,
) -> int | None:
    """Return the number of a current or previously configured SKU for the specified account and category."""
    if not offer_id:
        return None
    candidate = _norm_nfc_strip(offer_id)
    _, _, prefix = resolve_sku_prefix(account, profile)
    block = _category_block(account, profile.category_code)
    candidate_prefix = candidate.rstrip("0123456789")
    digits = candidate[len(candidate_prefix) :]
    if not SKU_COUNTER_DIGITS <= len(digits) <= len(str(MAX_SKU_NUMBER)):
        return None
    if candidate_prefix not in (prefix, *block.get(SKU_PREVIOUS_PREFIXES, [])):
        return None
    number = int(digits)
    if not MIN_SKU_NUMBER <= number <= MAX_SKU_NUMBER or digits != f"{number:0{SKU_COUNTER_DIGITS}d}":
        return None
    return number


def is_standard_offer_id(
    offer_id: str | None,
    account: OzonAccount,
    profile: CategoryProfile,
) -> bool:
    """Return True if `offer_id` already conforms to a current or previously configured shop+category SKU format."""
    return parse_standard_offer_id(offer_id, account, profile) is not None


def parse_ozon_info_list_matches(
    payload: Mapping[str, Any],
) -> list[RemoteSkuMatch]:
    """Parse `/v3/product/info/list` JSON response into `RemoteSkuMatch` entries.

    Handles both unwrapped `{"items": [...]}` (actual `/v3/product/info/list` contract
    verified on the 4th test cabinet) and defensive `{"result": {"items": [...]}}`.
    """
    raw_items = payload.get("items")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        result_block = payload.get("result")
        if isinstance(result_block, Mapping):
            raw_items = result_block.get("items")

    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return []

    matches: list[RemoteSkuMatch] = []
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            continue
        raw_offer = entry.get("offer_id")
        if not isinstance(raw_offer, str) or not raw_offer.strip():
            continue
        raw_id = entry.get("id")
        if raw_id is None:
            raw_id = entry.get("product_id")
        product_id = (
            int(raw_id)
            if isinstance(raw_id, int) and not isinstance(raw_id, bool)
            else None
        )
        is_archived = bool(entry.get("is_archived") or entry.get("archived"))
        is_autoarchived = bool(entry.get("is_autoarchived"))
        raw_name = entry.get("name")
        name = (
            raw_name.strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else None
        )
        matches.append(
            RemoteSkuMatch(
                offer_id=raw_offer.strip(),
                ozon_product_id=product_id,
                is_archived=is_archived,
                is_autoarchived=is_autoarchived,
                name=name,
            )
        )
    return matches

