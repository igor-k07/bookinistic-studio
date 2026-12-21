"""Card inputs and persisted, per-value Ozon dictionary decisions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from backend.book_year import normalize_book_year
from backend.db.models import CategoryProfile, Item, OzonAccount, OzonCategoryAttribute, OzonListing
from backend.services.dictionary_matching import Candidate
from backend.services.isbn_lookup import names
from backend.services.templates import ozon_title

Status = Literal["green", "yellow", "red"]
BOOK_ATTRIBUTES = {
    105: "authors_json", 112: "translators_json", 118: "illustrators_json",
    7: "publisher", 85: "publisher", 1: "series", 9356: "binding",
    4189: "language", 23273: "genre", 8862: "age_restriction",
}


class Decision(BaseModel):
    source: str
    status: Status
    reason: Literal[
        "alias", "cache", "ozon", "manual", "selected", "ambiguous", "missing", "fallback",
        "text", "constant", "invalid_constant", "imported",
    ]
    dictionary_value_id: int | None = None
    value: str | None = None
    candidates: list[Candidate] = Field(default_factory=list)
    skipped: bool = False


class DictionaryField(BaseModel):
    name: str
    required: bool
    values: list[Decision]


class DictionaryReview(BaseModel):
    account_id: int
    ozon_category_id: int
    ozon_type_id: int
    status: Status = "green"
    fields: dict[str, DictionaryField]
    settings_hash: str | None = None
    append_missing: bool

    def summarize(self) -> None:
        statuses = {v.status for field in self.fields.values() for v in field.values if not v.skipped}
        self.status = "red" if "red" in statuses else "yellow" if "yellow" in statuses else "green"


class UnboundOzonCategoryError(ValueError):
    """Raised when a category profile has no Ozon category/type binding yet."""


@dataclass(frozen=True)
class Target:
    pair: tuple[int, int]
    constants: dict
    fallbacks: dict
    shop_required: frozenset[str]
    requirements: dict[str, str]
    append_missing: bool

    def settings_hash(self) -> str:
        data = [self.pair, self.constants, self.fallbacks, self.requirements, self.append_missing]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()


def target_for(item: Item, listing: OzonListing, profile: CategoryProfile, account: OzonAccount) -> Target:
    overrides = (account.profile_overrides_json or {}).get(item.category_code, {})
    epochs = overrides.get("epoch_rules_json", profile.epoch_rules_json) or {}
    subtypes = overrides.get("subtype_profiles_json", profile.subtype_profiles_json) or {}
    year = normalize_book_year(item.book_details.year) if item.book_details else None
    selected = (item.extra_attributes_json or {}).get("subtype")
    edition_epoch = (item.extra_attributes_json or {}).get("edition_epoch")
    if edition_epoch:
        target = next((epoch for epoch in epochs.get("ranges", []) if
                       edition_epoch == f"{epoch['ozon_category_id']}:{epoch['ozon_type_id']}"), None)
        if target is None:
            raise ValueError("Эпоха отсутствует в профиле категории")
    elif selected:
        if not isinstance(selected, str) or selected not in subtypes:
            raise ValueError("Подтип отсутствует в профиле категории")
        target = subtypes[selected]
    elif year is not None and epochs.get("ranges"):
        target = next((r for r in epochs["ranges"] if (
            (r.get("min_year") is None or year >= r["min_year"])
            and (r.get("max_year") is None or year <= r["max_year"])
        )), epochs.get("default")) or {}
    elif listing.ozon_category_id and listing.ozon_type_id and "year" not in (item.field_meta_json or {}):
        target = {"ozon_category_id": listing.ozon_category_id, "ozon_type_id": listing.ozon_type_id}
    else:
        target = epochs.get("default") or {}

    ozon_category_id = target.get("ozon_category_id", overrides.get("ozon_category_id", profile.ozon_category_id))
    ozon_type_id = target.get("ozon_type_id", overrides.get("ozon_type_id", profile.ozon_type_id))
    if not ozon_category_id or not ozon_type_id:
        raise UnboundOzonCategoryError(
            "Категория не привязана к Ozon. Настройте категорию и тип товара Ozon в профиле категории перед отправкой."
        )
    pair = (int(ozon_category_id), int(ozon_type_id))
    constants = {**(profile.constants_json or {}), **overrides.get("constants_json", {})}
    # A default media carrier (e.g. CD) does not apply to a film or blank cassette.
    for subtype in subtypes.values():
        if pair == (subtype.get("ozon_category_id"), subtype.get("ozon_type_id")):
            constants.pop("9300", None)
            constants.update(subtype.get("constants_json", {}))
            break
    pair_key = f"{pair[0]}:{pair[1]}"
    rules = {}
    for layer in (
        profile.field_rules_json,
        (profile.epoch_rules_json or {}).get("field_rules_by_pair", {}).get(pair_key),
        overrides.get("field_rules_json"),
        overrides.get("epoch_rules_json", {}).get("field_rules_by_pair", {}).get(pair_key),
    ):
        for key, rule in (layer or {}).items():
            requirement = rule.get("requirement", rule.get("level"))
            if requirement is not None:
                rules[key.removeprefix("extra_attributes_json.")] = requirement
    return Target(
        pair, constants, {**(profile.fallbacks_json or {}), **overrides.get("fallbacks_json", {})},
        frozenset(key for key, requirement in rules.items() if requirement == "shop_required"), rules,
        overrides.get("append_missing_attrs_to_annotation", profile.append_missing_attrs_to_annotation),
    )


def sources(item: Item, attr: OzonCategoryAttribute) -> list[str]:
    """Never use historical value IDs from BookDetails or raw imported attributes."""
    aid, book = attr.attribute_id, item.book_details
    if aid == 4191:
        return [item.annotation_final] if item.annotation_final else []
    if aid == 4180:
        title = ozon_title(item)
        return [title] if title else []

    raw = (item.extra_attributes_json or {}).get(str(aid))
    if item.category_code in {"BK", "MG"}:
        if aid in (4081, 4051):
            raw = getattr(book, "year" if aid == 4081 else "pages") if book else None
        elif aid == 4182:
            raw = ";".join(names(book.authors_json)) if book else None
        elif aid == 4184:
            raw = (book.isbn_formatted or book.isbn_clean) if book else None
        elif aid in BOOK_ATTRIBUTES:
            raw = getattr(book, BOOK_ATTRIBUTES[aid]) if book else None
    if isinstance(raw, (int, float)):
        raw = str(raw).lower()
    return names(raw if isinstance(raw, list) else [raw])


def missing(source: str, required: bool) -> Decision:
    return Decision(source=source, status="red", reason="missing", skipped=not required)
