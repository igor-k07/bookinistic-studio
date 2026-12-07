"""Pure SKU prefix resolution, canonical formatting, validation, and Ozon payload parsing."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any
import unicodedata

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


def _validate_shop_code(raw_code: Any) -> str:
    if not isinstance(raw_code, str):
        raise InvalidSkuPrefixError(
            f"Shop code must consist of exactly 2 letters, got {raw_code!r}"
        )
    code = _norm_offer_upper(raw_code)
    if len(code) != 2 or not code.isalpha():
        raise InvalidSkuPrefixError(
            f"Shop code must consist of exactly 2 letters, got {raw_code!r}"
        )
    return code


def _validate_category_sku_code(raw_sku_code: Any, *, category_code: str) -> str:
    if not isinstance(raw_sku_code, str):
        raise InvalidSkuPrefixError(
            f"Category SKU code for '{category_code}' must consist of 1–2 letters, "
            f"got {raw_sku_code!r}"
        )
    code = _norm_offer_upper(raw_sku_code)
    if not (1 <= len(code) <= 2) or not code.isalpha():
        raise InvalidSkuPrefixError(
            f"Category SKU code for '{category_code}' must consist of 1–2 letters, "
            f"got {raw_sku_code!r}"
        )
    return code


def resolve_category_sku_code(
    account: OzonAccount,
    profile: CategoryProfile,
) -> str:
    """Resolve 1–2 letter category SKU prefix from `ozon_accounts.profile_overrides_json` -> `category_profiles.sku_code`."""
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
    return _validate_category_sku_code(chosen, category_code=profile.category_code)


def resolve_sku_prefix(
    account: OzonAccount,
    profile: CategoryProfile,
) -> tuple[str, str, str]:
    """Return `(shop_code, category_sku_code, full_prefix)` validated against SKU format rules."""
    shop_code = _validate_shop_code(account.code)
    cat_sku_code = resolve_category_sku_code(account, profile)
    return shop_code, cat_sku_code, f"{shop_code}{cat_sku_code}"


def format_offer_id(
    shop_code: str,
    category_sku_code: str,
    number: int,
) -> str:
    """Format canonical `[2-letter shop][1–2 letter category][5-digit number]` SKU."""
    clean_shop = _validate_shop_code(shop_code)
    clean_cat = _validate_category_sku_code(
        category_sku_code,
        category_code=category_sku_code,
    )
    if isinstance(number, bool) or not isinstance(number, int):
        raise SkuNumberOutOfBoundsError(-1)
    if number < MIN_SKU_NUMBER or number > MAX_SKU_NUMBER:
        raise SkuNumberOutOfBoundsError(number)
    return f"{clean_shop}{clean_cat}{number:0{SKU_COUNTER_DIGITS}d}"


def parse_standard_offer_id(
    offer_id: str | None,
    account: OzonAccount,
    profile: CategoryProfile,
) -> int | None:
    """Return integer counter `1..99999` if `offer_id` strictly conforms to `(account, profile)` standard, else None."""
    if not offer_id:
        return None
    candidate = _norm_nfc_strip(offer_id)
    _, _, prefix = resolve_sku_prefix(account, profile)
    if len(candidate) != len(prefix) + SKU_COUNTER_DIGITS:
        return None
    if not candidate.startswith(prefix):
        return None
    digits = candidate[len(prefix) :]
    if not (digits.isascii() and digits.isdigit()):
        return None
    number = int(digits)
    if number < MIN_SKU_NUMBER or number > MAX_SKU_NUMBER:
        return None
    return number


def is_standard_offer_id(
    offer_id: str | None,
    account: OzonAccount,
    profile: CategoryProfile,
) -> bool:
    """Return True if `offer_id` already conforms to the current shop+category SKU format."""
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

