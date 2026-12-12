"""Card-local dictionary choices stored independently of dictionary reviews."""

KEY = "dictionary_manual_choices"


def _scope_key(account_id: int, category_id: int, type_id: int) -> str:
    return f"{account_id}:{category_id}:{type_id}"


def _scopes(meta: dict, item_id: str) -> dict:
    saved = meta.get(KEY) or {}
    return saved.get("scopes", {}) if saved.get("item_id") == item_id else {}


def manual_fields(meta: dict, item_id: str, account_id: int, pair: tuple[int, int]) -> dict:
    return _scopes(meta, item_id).get(_scope_key(account_id, *pair), {})


def _store_fields(meta: dict, item_id: str, scope: str, fields: dict) -> None:
    scopes = dict(_scopes(meta, item_id))
    stored = dict(scopes.get(scope, {}))
    for attribute_id, choices in fields.items():
        stored[attribute_id] = {**stored.get(attribute_id, {}), **choices}
    scopes[scope] = stored
    meta[KEY] = {"item_id": item_id, "scopes": scopes}


def store_selected_value(
    meta: dict, item_id: str, account_id: int, pair: tuple[int, int],
    attribute_id: int, index: int, source: str, dictionary_value_id: int,
) -> None:
    _store_fields(meta, item_id, _scope_key(account_id, *pair), {
        str(attribute_id): {
            str(index): {"source": source, "dictionary_value_id": dictionary_value_id, "reason": "selected"},
        },
    })


def remember_manual_choices(meta: dict, item_id: str, review: dict | None) -> None:
    """Keep the original text and selected ID for each manually reviewed position."""
    if not review:
        return
    fields = {}
    for attribute_id, field in review["fields"].items():
        choices = {
            str(index): {"source": value["source"], "dictionary_value_id": value["dictionary_value_id"]}
            for index, value in enumerate(field["values"])
            if value.get("reason") == "manual" and value.get("dictionary_value_id")
        }
        if choices:
            fields[attribute_id] = choices
    if not fields:
        return

    scope = _scope_key(review["account_id"], review["ozon_category_id"], review["ozon_type_id"])
    _store_fields(meta, item_id, scope, fields)
