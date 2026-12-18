"""Convert Ozon catalog data into the local item model."""

from __future__ import annotations

import re
from collections.abc import Iterable

from backend.book_year import normalize_book_year
from backend.db.models import BookDetails, CategoryProfile, Item, ItemIsbn, OzonAccount
from backend.db.search.text import clean_isbn_query, normalize_search_text
from backend.services.ozon_client import OzonRow
from backend.services.templates import build_annotation

from .types import (
    CatalogProduct, ProfileTargets, nonempty_strings, object_rows, positive_id,
    rounded_integer, trimmed_text,
)

_DEFECT_SUFFIX = re.compile(r"(?:\s*\(\s*дефект\s*\))+$", re.IGNORECASE)
_LINE_BREAK = re.compile(r"<br\s*/?>|\r\n?", re.IGNORECASE)
_PROFILE_FIELDS = (
    "ozon_category_id", "ozon_type_id", "epoch_rules_json", "subtype_profiles_json",
    "constants_json", "annotation_template", "annotation_defect_warning", "template_image_url",
)


def product_attributes(details: OzonRow) -> dict[int, list[OzonRow]]:
    attributes: dict[int, list[OzonRow]] = {}
    for row in object_rows(details.get("attributes")):
        if attr_id := positive_id(row.get("id")):
            attributes.setdefault(attr_id, []).extend(object_rows(row.get("values")))
    return attributes


def _first(attributes: dict[int, list[OzonRow]], attr_id: int) -> str | None:
    return next((text for row in attributes.get(attr_id, ()) if (text := trimmed_text(row.get("value")))), None)


def _import_year(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return normalize_book_year(int(value))
    except ValueError:
        return None


def effective_profiles(
    profiles: Iterable[CategoryProfile], account: OzonAccount,
) -> dict[str, CategoryProfile]:
    overrides = account.profile_overrides_json or {}
    result = {}
    for profile in profiles:
        code = profile.category_code
        override = overrides.get(code)
        if isinstance(override, dict):
            profile = CategoryProfile(category_code=code, **{
                field: override.get(field, getattr(profile, field)) for field in _PROFILE_FIELDS
            })
        result[code] = profile
    return result


def profile_targets(profiles: list[CategoryProfile]) -> ProfileTargets:
    targets: ProfileTargets = {}
    for profile in profiles:
        epochs = profile.epoch_rules_json or {}
        definitions = [
            {"ozon_category_id": profile.ozon_category_id, "ozon_type_id": profile.ozon_type_id},
            epochs.get("default"), *epochs.get("ranges", []),
            *(profile.subtype_profiles_json or {}).values(),
        ]
        for definition in definitions:
            if not isinstance(definition, dict):
                continue
            category_id, type_id = positive_id(definition.get("ozon_category_id")), positive_id(definition.get("ozon_type_id"))
            if category_id is not None and type_id is not None:
                constant = (definition.get("constants_json") or profile.constants_json or {}).get("9300")
                option = (profile.category_code, trimmed_text(constant))
                options = targets.setdefault((category_id, type_id), [])
                if option not in options:
                    options.append(option)
    return targets


def category_code_for(
    product: CatalogProduct, attributes: dict[int, list[OzonRow]],
    targets: ProfileTargets,
) -> str:
    options = targets.get((product.category_id, product.type_id), [])
    if not options and product.type_id:
        options = list(dict.fromkeys(
            option for (_, type_id), candidates in targets.items()
            if type_id == product.type_id for option in candidates
        ))
    carrier = normalize_search_text(_first(attributes, 9300))
    if carrier:
        for code, constant in options:
            if constant and normalize_search_text(constant) == carrier:
                return code
    # Prefer the generic profile when the remote carrier is absent or unfamiliar.
    return next((code for code, constant in options if constant is None or code == "CD"),
                options[0][0] if options else "BK")


def _import_annotation(item: Item, annotation: str | None, profile: CategoryProfile | None) -> None:
    if not annotation:
        return
    annotation = _LINE_BREAK.sub("\n", annotation).strip()
    item.annotation_final = annotation
    # A configured footer can be split losslessly. Keep an unrecognized legacy
    # annotation in the final field, for review before using any part as plot text.
    if profile is not None and profile.annotation_template:
        marker = "\x00"
        item.annotation_plot = marker
        rendered = build_annotation(item, profile) or ""
        prefix, _, suffix = rendered.partition(marker)
        if rendered.count(marker) == 1 and (prefix or suffix):
            if annotation.startswith(prefix) and annotation.endswith(suffix):
                end = len(annotation) - len(suffix)
                if end >= len(prefix):
                    item.annotation_plot = annotation[len(prefix):end].strip() or None
                    return
    item.annotation_plot = None
    item.field_meta_json = {
        "annotation_plot": {"status": "yellow", "legacy_ozon_annotation": True},
    }


def _person_names(attrs: dict[int, list[OzonRow]], attr_id: int) -> list[str]:
    return [name for row in attrs.get(attr_id, ()) if (name := trimmed_text(row.get("value")))]


def _book_details(item: Item, attrs: dict[int, list[OzonRow]]) -> BookDetails:
    authors = _person_names(attrs, 105)
    if not authors:
        cover_authors = _first(attrs, 4182) or ""
        authors = [name for part in cover_authors.split(";") if (name := part.strip())]
    return BookDetails(
        item=item,
        authors_json=authors,
        publisher=_first(attrs, 7) or _first(attrs, 85),
        year=_import_year(_first(attrs, 4081)),
        pages=rounded_integer(_first(attrs, 4051)),
        binding=(_first(attrs, 9356) or "")[:128] or None,
        series=_first(attrs, 1),
        language=(_first(attrs, 4189) or "")[:128] or None,
        genre=_first(attrs, 23273) or _first(attrs, 22405),
        age_restriction=(_first(attrs, 8862) or "")[:32] or None,
        translators_json=_person_names(attrs, 112),
        illustrators_json=_person_names(attrs, 118),
    )


def make_item(
    product: CatalogProduct, attrs: dict[int, list[OzonRow]], category_code: str,
    profile: CategoryProfile | None, user_id: int | None,
) -> Item:
    title = trimmed_text(product.info.get("name")) or trimmed_text(product.details.get("name")) or _first(attrs, 4180)
    base_title = _DEFECT_SUFFIX.sub("", title).strip() if title else None
    details = product.details
    dimension_unit = trimmed_text(details.get("dimension_unit")) or ""
    weight_unit = trimmed_text(details.get("weight_unit")) or ""
    dimension_factor = {"mm": 1, "cm": 10}.get(dimension_unit.lower())
    weight_factor = {"g": 1, "kg": 1000}.get(weight_unit.lower())
    price = product.info if product.info.get("currency_code") in (None, "", "RUB") else {}
    item = Item(
        category_code=category_code, title=title, base_title=base_title or None,
        has_defect=title != base_title, created_by=user_id, dimensions_include_packaging=True,
        price=rounded_integer(price.get("price"), allow_rounded_zero=True),
        old_price=rounded_integer(price.get("old_price"), allow_rounded_zero=True, zero_is_empty=True),
        length_mm=rounded_integer(details.get("depth"), factor=dimension_factor) if dimension_factor else None,
        width_mm=rounded_integer(details.get("width"), factor=dimension_factor) if dimension_factor else None,
        height_mm=rounded_integer(details.get("height"), factor=dimension_factor) if dimension_factor else None,
        weight_g=rounded_integer(details.get("weight"), factor=weight_factor) if weight_factor else None,
        extra_attributes_json={str(attr_id): values for attr_id, values in attrs.items() if attr_id != 4191},
    )
    if details.get("complex_attributes"):
        item.extra_attributes_json["complex_attributes"] = details["complex_attributes"]
    _import_annotation(item, _first(attrs, 4191), profile)
    if category_code in {"BK", "MG"}:
        book = _book_details(item, attrs)
        for value in attrs.get(4184, ()):
            formatted = trimmed_text(value.get("value"))
            isbn = clean_isbn_query(formatted)
            if isbn and all(saved.isbn_clean != isbn for saved in item.isbns):
                primary = not item.isbns
                if primary:
                    book.isbn_clean, book.isbn_formatted = isbn, formatted[:32]
                item.isbns.append(ItemIsbn(
                    isbn_clean=isbn, isbn_formatted=formatted[:32], is_primary=primary, source="manual",
                ))
    return item


def product_barcodes(product: CatalogProduct) -> list[str] | None:
    for row in (product.info, product.details):
        if isinstance(row.get("barcodes"), list):
            return list(dict.fromkeys(nonempty_strings(row["barcodes"])))
    barcode = trimmed_text(product.details.get("barcode"))
    return [barcode] if barcode else None
