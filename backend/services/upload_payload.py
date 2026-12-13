"""Build the writable part of /v3/product/import from the current card and review."""

from __future__ import annotations

import re
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import CategoryProfile, Item, ItemRawSnapshot, OzonAccount, OzonCategoryAttribute, OzonListing
from backend.services.dictionaries import _check_applied_aliases
from backend.services.dictionary_fields import BOOK_ATTRIBUTES, DictionaryReview, Target, sources, target_for
from backend.services.item_patch import calculate_old_price
from backend.services.item_patch.storage import _read_current_field_value
from backend.services.item_patch.validation import (
    _apply_profile_soft_validations, _is_cleared_value, _resolve_effective_profile_settings,
)
from backend.services.ozon_sync.types import object_rows, positive_id
from backend.services.templates import ozon_title


class PublicationError(Exception):
    def __init__(self, message: str, *, field: str | None = None, details=None,
                 fallback: bool = False, rejected: bool = False):
        super().__init__(message)
        self.field = field
        self.details = details
        self.fallback = fallback
        self.rejected = rejected


def effective_attribute_mapping(profile: CategoryProfile, overrides: dict) -> dict:
    return {**profile.attribute_mapping_json, **overrides.get("attribute_mapping_json", {})}


def field_name(aid: int, mapping: dict) -> str:
    custom = mapping.get(str(aid))
    if isinstance(custom, str):
        return custom
    for name, value in mapping.items():
        if value in (aid, str(aid)):
            return name
    fields = {**BOOK_ATTRIBUTES, 4180: "title", 4182: "authors_json", 4184: "isbn_formatted",
              4191: "annotation_final", 4051: "pages", 4081: "year"}
    return fields.get(aid, f"extra_attributes_json.{aid}")


def checked_values(item: Item, attr: OzonCategoryAttribute, review: DictionaryReview,
                   target: Target, mapping: dict) -> list[dict]:
    aid = attr.attribute_id
    key = str(aid)
    name = field_name(aid, mapping)
    checked = review.fields.get(key)
    decisions = checked.values if checked else []
    inputs = sources(item, attr)
    if any(v.reason == "invalid_constant" for v in decisions):
        raise PublicationError(f"Ошибка настройки профиля. Проверьте константу «{attr.name}».", field=name)
    fixed = key in target.constants
    if fixed and (len(decisions) != 1 or decisions[0].reason != "constant"):
        raise PublicationError(f"Проверьте константу «{attr.name}» в профиле категории.", field=name)
    if not fixed and not attr.dictionary_id and inputs:
        return [{"value": value} for value in inputs]
    if not fixed and attr.dictionary_id and [v.source for v in decisions] != (inputs or [""]) and (inputs or decisions):
        raise PublicationError(f"Заново проверьте поле «{attr.name}».", field=name)

    required = attr.is_required or key in target.shop_required
    result = []
    for value in decisions:
        if value.skipped and not required:
            continue
        if value.status == "red" or value.reason == "ambiguous" and required:
            raise PublicationError(f"Уточните поле «{attr.name}».", field=name)
        if value.reason == "ambiguous":
            continue
        if attr.dictionary_id:
            if not positive_id(value.dictionary_value_id) or not value.value:
                raise PublicationError(f"Выберите значение «{attr.name}» из справочника.", field=name)
            result.append({"dictionary_value_id": value.dictionary_value_id, "value": value.value})
        elif value.value:
            result.append({"value": value.value})
    if required and not result:
        raise PublicationError(f"Заполните обязательное поле «{attr.name}».", field=name)
    return result


def build_attributes(item: Item, attrs: list[OzonCategoryAttribute], review: DictionaryReview,
                     target: Target, details: dict, mapping: dict, use_br: bool) -> list[dict]:
    flat_ids = {attr.attribute_id for attr in attrs if not attr.attribute_complex_id}
    result = {
        row["id"]: row for row in object_rows(details.get("attributes"))
        if positive_id(row.get("id")) in flat_ids and row.get("complex_id", 0) == 0
    }
    for attr in attrs:
        aid = attr.attribute_id
        if attr.attribute_complex_id:
            continue
        values = checked_values(item, attr, review, target, mapping)
        if values:
            if aid == 4191 and use_br:
                values = [{"value": v["value"].replace("\n", "<br>")} for v in values]
            result[aid] = {"id": aid, "complex_id": 0, "values": values}
        elif (aid in BOOK_ATTRIBUTES or aid in {4180, 4182, 4184, 4191, 4051, 4081}
              or str(aid) in (item.extra_attributes_json or {})
              or f"extra_attributes_json.{aid}" in item.field_meta_json):
            result.pop(aid, None)
    if target.pair == (200001483, 971445087):
        field = review.fields.get("9236")
        if not field or not any(
            v.status == "green" and not v.skipped and positive_id(v.dictionary_value_id)
            and v.reason != "fallback" for v in field.values
        ) or 9236 not in result:
            raise PublicationError("Выберите «Тип книги» из справочника Ozon.", field="extra_attributes_json.9236")
    return list(result.values())


def build_complex_attributes(raw_groups, attrs: list[OzonCategoryAttribute]) -> list[dict]:
    complex_ids = {attr.attribute_id: attr.attribute_complex_id for attr in attrs if attr.attribute_complex_id}
    groups = []
    for group in object_rows(raw_groups):
        rows = []
        for row in object_rows(group.get("attributes")):
            complex_id = complex_ids.get(positive_id(row.get("id")))
            if complex_id and row.get("complex_id", complex_id) == complex_id:
                rows.append(row)
        if rows:
            groups.append({**group, "attributes": rows})
    return groups


def check_rules(item: Item, profile: CategoryProfile, account: OzonAccount, target: Target,
                attributes: list[dict], batch: bool) -> None:
    meta = dict(item.field_meta_json)
    settings = _resolve_effective_profile_settings(item, profile, account)
    settings["field_rules_json"] = {}
    _apply_profile_soft_validations(item, item.book_details, meta, {"price"}, settings, recheck_all_shop_rules=True)
    yellow = False
    for key, rule in target.requirements.items():
        if rule not in {"shop_required", "shop_recommended"}:
            continue
        if key.isdecimal():
            empty = not any(row["id"] == int(key) and row.get("values") for row in attributes)
        else:
            empty = _is_cleared_value(key, _read_current_field_value(item, item.book_details, key))
        if empty and rule == "shop_required":
            raise PublicationError(f"Магазин требует заполнить поле «{key}».", field=key)
        yellow |= empty
    for key, field in meta.items():
        if not isinstance(field, dict):
            continue
        if field.get("status") == "red":
            raise PublicationError("Исправьте красные поля перед выгрузкой.", field=key)
        yellow |= field.get("status") == "yellow"
    if batch and yellow and not item.review_confirmed:
        raise PublicationError("Для пакетной выгрузки подтвердите жёлтые предупреждения.")


async def build_payload(session: AsyncSession, item: Item, listing: OzonListing,
                        profile: CategoryProfile, account: OzonAccount, *, batch: bool) -> dict:
    name = ozon_title(item)
    if not name or len(name) > 500:
        raise PublicationError("Введите название длиной от 1 до 500 символов.", field="title")
    if not item.price or item.price < 1:
        raise PublicationError("Укажите цену товара.", field="price")
    vat = account.vat_rate
    if not re.fullmatch(r"0(?:\.\d{1,2})?|1(?:\.0{1,2})?", vat):
        raise PublicationError("Проверьте ставку НДС в настройках кабинета.")
    old_price = calculate_old_price(item.price, account)
    # Ozon rejects these exact boundaries even when the seller's own discount is smaller.
    if old_price is not None and (
        (item.price <= 400 and old_price - item.price <= 20)
        or (400 < item.price <= 10000 and 100 * item.price >= 95 * old_price)
        or (item.price > 10000 and old_price - item.price <= 500)
    ):
        raise PublicationError("Проверьте формулу зачёркнутой цены в настройках кабинета.")
    target = target_for(item, listing, profile, account)
    review = DictionaryReview.model_validate(item.field_meta_json["dictionaries"])
    if (review.account_id != account.id or (review.ozon_category_id, review.ozon_type_id) != target.pair
            or review.settings_hash != target.settings_hash()):
        raise PublicationError("Профиль изменился. Повторите проверку справочников.")
    await _check_applied_aliases(session, review)
    attrs = list(await session.scalars(select(OzonCategoryAttribute).where(
        OzonCategoryAttribute.ozon_category_id == target.pair[0], OzonCategoryAttribute.ozon_type_id == target.pair[1],
    ).order_by(OzonCategoryAttribute.attribute_id)))
    if not attrs:
        raise PublicationError("Синхронизируйте схему категории Ozon.")
    snapshot = await session.get(ItemRawSnapshot, item.id)
    raw = snapshot.raw_ozon_payload if snapshot else None
    details = raw.get("attributes") if isinstance(raw, dict) else None
    if (
        not listing.ozon_product_id
        or not isinstance(details, dict)
        or details.get("id", listing.ozon_product_id) != listing.ozon_product_id
        or (positive_id(details.get("description_category_id")), positive_id(details.get("type_id"))) != target.pair
    ):
        details = {}
    overrides = (account.profile_overrides_json or {}).get(item.category_code) or {}
    mapping = effective_attribute_mapping(profile, overrides)
    attributes = build_attributes(item, attrs, review, target, details, mapping,
                                  overrides.get("annotation_use_br", profile.annotation_use_br))
    check_rules(item, profile, account, target, attributes, batch)
    payload = {
        "name": name, "description_category_id": target.pair[0], "type_id": target.pair[1],
        "price": str(item.price), "old_price": str(old_price or ""), "currency_code": "RUB",
        "vat": "0" if Decimal(vat) == 0 else vat, "barcode": "",
        "promotions": [{"is_enabled": False, "type": "REVIEWS_PROMO"}],
        "attributes": attributes, "dimension_unit": "mm", "weight_unit": "g",
    }
    # Catalog import also copies groups to extra_attributes_json without their source pair.
    # For an existing product, take the groups only from the verified snapshot.
    raw_groups = details if listing.ozon_product_id else (item.extra_attributes_json or {})
    complex_attrs = build_complex_attributes(raw_groups.get("complex_attributes"), attrs)
    if complex_attrs:
        payload["complex_attributes"] = complex_attrs
    for key, source in (("depth", "length_mm"), ("width", "width_mm"), ("height", "height_mm"), ("weight", "weight_g")):
        size = getattr(item, source)
        if not size:
            raise PublicationError("Укажите габариты и вес товара.", field=source)
        setting = "packaging_g" if key == "weight" else "packaging_mm"
        payload[key] = size if item.dimensions_include_packaging else size + overrides.get(setting, getattr(profile, setting))
    return payload
