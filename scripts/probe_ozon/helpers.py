"""Pure data-shaping and schema-diff helpers for Ozon API probe."""

from __future__ import annotations

from typing import Any


def flatten_category_tree(
    nodes: list[dict[str, Any]],
    ancestors: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Flatten Ozon description-category tree into leaf type records with parent path."""
    path = ancestors or []
    leaves: list[dict[str, Any]] = []

    for node in nodes:
        if "type_id" in node:
            parent_cat = next(
                (a for a in reversed(path) if "description_category_id" in a),
                None,
            )
            root_cat = path[0] if path else None
            leaves.append(
                {
                    "root_category_id": root_cat["description_category_id"] if root_cat else None,
                    "root_category_name": root_cat["category_name"] if root_cat else None,
                    "description_category_id": parent_cat["description_category_id"] if parent_cat else None,
                    "category_name": parent_cat["category_name"] if parent_cat else None,
                    "type_id": node["type_id"],
                    "type_name": node.get("type_name", ""),
                    "disabled": bool(node.get("disabled", False)),
                    "path": " > ".join(
                        [a.get("category_name", "") for a in path] + [node.get("type_name", "")]
                    ),
                }
            )
        else:
            current = {
                "description_category_id": node.get("description_category_id"),
                "category_name": node.get("category_name", ""),
                "disabled": bool(node.get("disabled", False)),
            }
            children = node.get("children") or []
            leaves.extend(flatten_category_tree(children, [*path, current]))

    return leaves


def summarize_attributes(attrs: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a compact readable summary of category attributes."""
    required = [a for a in attrs if a.get("is_required")]
    dict_attrs = [a for a in attrs if a.get("dictionary_id", 0) > 0]
    collection_attrs = [a for a in attrs if a.get("is_collection")]
    return {
        "total_count": len(attrs),
        "required_count": len(required),
        "dictionary_count": len(dict_attrs),
        "collection_count": len(collection_attrs),
        "required_attributes": [
            {
                "id": a["id"],
                "name": a.get("name"),
                "type": a.get("type"),
                "is_collection": bool(a.get("is_collection")),
                "dictionary_id": a.get("dictionary_id", 0),
                "category_dependent": bool(a.get("category_dependent")),
                "max_value_count": a.get("max_value_count", 0),
            }
            for a in required
        ],
        "all_attributes_brief": [
            {
                "id": a["id"],
                "name": a.get("name"),
                "type": a.get("type"),
                "is_required": bool(a.get("is_required")),
                "is_collection": bool(a.get("is_collection")),
                "dictionary_id": a.get("dictionary_id", 0),
                "max_value_count": a.get("max_value_count", 0),
                "group_name": a.get("group_name", ""),
            }
            for a in attrs
        ],
    }


def diff_attribute_schemas(
    base_attrs: list[dict[str, Any]],
    other_attrs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare two category attribute lists by ID, requiredness, and dictionary_id."""
    base_map = {a["id"]: a for a in base_attrs}
    other_map = {a["id"]: a for a in other_attrs}
    only_in_base = [
        {"id": aid, "name": base_map[aid].get("name"), "is_required": base_map[aid].get("is_required")}
        for aid in sorted(base_map.keys() - other_map.keys())
    ]
    only_in_other = [
        {"id": aid, "name": other_map[aid].get("name"), "is_required": other_map[aid].get("is_required")}
        for aid in sorted(other_map.keys() - base_map.keys())
    ]
    changed = []
    for aid in sorted(base_map.keys() & other_map.keys()):
        a1, a2 = base_map[aid], other_map[aid]
        diffs = {}
        for fld in ("is_required", "is_collection", "dictionary_id", "type", "name"):
            if a1.get(fld) != a2.get(fld):
                diffs[fld] = {"base": a1.get(fld), "other": a2.get(fld)}
        if diffs:
            changed.append({"id": aid, "name": a1.get("name"), "diffs": diffs})
    return {
        "only_in_base": only_in_base,
        "only_in_other": only_in_other,
        "changed_common": changed,
    }


def build_probe_book_item(
    *,
    offer_id: str,
    name: str,
    price: str,
    old_price: str | None,
    vat: str = "0",
    images: list[str] | None = None,
    primary_image: str | None = None,
    annotation: str = "Тестовая аннотация букинистического издания.\n\nСостояние: хорошее.\nКомплектация: 1 шт.",
) -> dict[str, Any]:
    """Build a valid /v3/product/import item payload for BK (200001485 / 971445087)."""
    item: dict[str, Any] = {
        "description_category_id": 200001485,
        "type_id": 971445087,
        "offer_id": offer_id,
        "name": name,
        "price": price,
        "currency_code": "RUB",
        "vat": vat,
        "depth": 215,
        "width": 145,
        "height": 25,
        "dimension_unit": "mm",
        "weight": 350,
        "weight_unit": "g",
        "attributes": [
            {"id": 85, "complex_id": 0, "values": [{"dictionary_value_id": 972978037, "value": "ДЕТГИЗ"}]},
            {"id": 7, "complex_id": 0, "values": [{"dictionary_value_id": 426074, "value": "ДЕТГИЗ"}]},
            {"id": 105, "complex_id": 0, "values": [{"dictionary_value_id": 10296497, "value": "Гуннемарк Эрик В."}]},
            {"id": 4182, "complex_id": 0, "values": [{"value": "Александр Пушкин"}]},
            {"id": 4081, "complex_id": 0, "values": [{"value": "1984"}]},
            {"id": 9356, "complex_id": 0, "values": [{"dictionary_value_id": 75706, "value": "Твердый переплет"}]},
            {"id": 9236, "complex_id": 0, "values": [{"dictionary_value_id": 15632820, "value": "Букинистика"}]},
            {"id": 4189, "complex_id": 0, "values": [{"dictionary_value_id": 57294, "value": "Русский"}]},
            {"id": 4051, "complex_id": 0, "values": [{"value": "256"}]},
            {"id": 8857, "complex_id": 0, "values": [{"dictionary_value_id": 28292, "value": "Хорошая"}]},
            {"id": 23273, "complex_id": 0, "values": [{"dictionary_value_id": 972842193, "value": "Проза"}]},
            {
                "id": 22232,
                "complex_id": 0,
                "values": [
                    {
                        "dictionary_value_id": 971398243,
                        "value": "4901990000 - Прочие книги, брошюры, листовки, аналогичные печатные издания, сброшюрованные",
                    }
                ],
            },
            {"id": 4191, "complex_id": 0, "values": [{"value": annotation}]},
            {"id": 4180, "complex_id": 0, "values": [{"value": name}]},
        ],
    }
    if old_price is not None:
        item["old_price"] = old_price
    if images is not None:
        item["images"] = images
    if primary_image is not None:
        item["primary_image"] = primary_image
    return item

