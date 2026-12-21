"""Ozon category/type tree browsing, attribute schema sync, and binding compatibility checks."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings
from backend.db.models import (
    CategoryProfile,
    OzonAccount,
    OzonCategoryAttribute,
    OzonDictionaryCache,
)
from backend.db.search.text import normalize_search_text
from backend.db.session import begin_immediate_if_sqlite
from backend.heavy_cpu import run_heavy_cpu
from backend.services.dictionaries import COMPACT
from backend.services.dictionary_matching import YELLOW, Entry, rank_candidates, search_queries
from backend.services.ozon_client import OzonClient, OzonError, OzonResponseError
from backend.services.ozon_sync.dictionaries import write_dictionary
from backend.services.ozon_sync.types import DictionaryValue, positive_id, rounded_integer, trimmed_text

Factory = async_sessionmaker[AsyncSession]
TREE_CACHE_TTL_SECONDS = 3600.0
_INTEGER_TYPES = frozenset({"integer", "int"})
_DECIMAL_TYPES = frozenset({"decimal", "number", "float"})
_BOOLEAN_TYPES = frozenset({"boolean", "bool"})


class OzonCategoryTypeResponse(BaseModel):
    description_category_id: int
    category_name: str
    type_id: int
    type_name: str
    path: str
    disabled: bool = False


class DictionaryValueOption(BaseModel):
    dictionary_value_id: int
    value: str
    has_picture: bool = False


class AttributeDictionaryValuesResponse(BaseModel):
    attribute_id: int
    dictionary_id: int
    values: list[DictionaryValueOption] = Field(default_factory=list)
    has_more: bool = False
    from_cache: bool = False


IssueSource = Literal["constant", "fallback", "field_rule"]
IssueCode = Literal[
    "missing_attribute",
    "invalid_dictionary_value",
    "invalid_type",
    "unverified_dictionary_value",
]


class BindingCompatibilityIssue(BaseModel):
    attribute_id: int
    attribute_name: str | None = None
    source: IssueSource
    code: IssueCode
    message: str


class BindingCompatibilityReport(BaseModel):
    ozon_category_id: int
    ozon_type_id: int
    schema_loaded: bool
    issues: list[BindingCompatibilityIssue] = Field(default_factory=list)
    required_attribute_ids: list[int] = Field(default_factory=list)


@dataclass
class _TreeCacheEntry:
    fetched_at: float
    entries: list[OzonCategoryTypeResponse]


_tree_cache: dict[tuple[str, str], _TreeCacheEntry] = {}


def clear_tree_cache() -> None:
    _tree_cache.clear()


def flatten_category_tree(
    nodes: list[dict[str, Any]],
    ancestors: list[tuple[int | None, str, bool]] | None = None,
) -> list[OzonCategoryTypeResponse]:
    """Flatten Ozon /v1/description-category/tree response into leaf (category, type) entries."""
    path = ancestors or []
    leaves: list[OzonCategoryTypeResponse] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if "type_id" in node:
            type_id = positive_id(node.get("type_id"))
            type_name = trimmed_text(node.get("type_name"))
            parent = next((item for item in reversed(path) if item[0] is not None), None)
            if not type_id or not type_name or parent is None or parent[0] is None:
                continue
            disabled = bool(node.get("disabled", False)) or any(item[2] for item in path)
            parts = [item[1] for item in path if item[1]] + [type_name]
            leaves.append(
                OzonCategoryTypeResponse(
                    description_category_id=parent[0],
                    category_name=parent[1] or str(parent[0]),
                    type_id=type_id,
                    type_name=type_name,
                    path=" > ".join(parts),
                    disabled=disabled,
                )
            )
        else:
            cat_id = positive_id(node.get("description_category_id"))
            cat_name = trimmed_text(node.get("category_name")) or ""
            disabled = bool(node.get("disabled", False))
            children = node.get("children")
            if isinstance(children, list):
                leaves.extend(flatten_category_tree(children, [*path, (cat_id, cat_name, disabled)]))
    return leaves


async def load_category_types(
    account: OzonAccount,
    settings: Settings,
    *,
    refresh: bool = False,
) -> list[OzonCategoryTypeResponse]:
    cache_key = (account.client_id_env, account.api_key_env)
    cached = _tree_cache.get(cache_key)
    now = monotonic()
    if not refresh and cached is not None and (now - cached.fetched_at) < TREE_CACHE_TTL_SECONDS:
        return cached.entries

    async with OzonClient.for_account(account, settings) as client:
        tree = await client.category_tree()
    entries = flatten_category_tree(tree)
    if not entries:
        raise OzonResponseError("Ozon вернул пустое дерево категорий")
    _tree_cache[cache_key] = _TreeCacheEntry(fetched_at=monotonic(), entries=entries)
    return entries


async def search_category_types(
    account: OzonAccount,
    settings: Settings,
    *,
    q: str = "",
    description_category_id: int | None = None,
    type_id: int | None = None,
    include_disabled: bool = False,
    refresh: bool = False,
    limit: int = 100,
) -> list[OzonCategoryTypeResponse]:
    entries = await load_category_types(account, settings, refresh=refresh)

    if description_category_id is not None and type_id is not None:
        return [
            entry for entry in entries
            if entry.description_category_id == description_category_id and entry.type_id == type_id
        ][:limit]

    tokens = [token for token in normalize_search_text(q).split() if token]
    matched: list[tuple[int, str, OzonCategoryTypeResponse]] = []
    full_query = " ".join(tokens)
    for entry in entries:
        if not include_disabled and entry.disabled:
            continue
        if description_category_id is not None and entry.description_category_id != description_category_id:
            continue
        if type_id is not None and entry.type_id != type_id:
            continue
        norm_type = normalize_search_text(entry.type_name)
        norm_cat = normalize_search_text(entry.category_name)
        norm_path = normalize_search_text(entry.path)
        if tokens and not all(token in norm_path for token in tokens):
            continue
        if not tokens:
            rank = 4
        elif norm_type == full_query:
            rank = 0
        elif norm_type.startswith(full_query):
            rank = 1
        elif full_query in norm_type:
            rank = 2
        elif full_query in norm_cat:
            rank = 3
        else:
            rank = 4
        matched.append((rank, norm_path, entry))

    matched.sort(key=lambda item: (item[0], item[1], item[2].type_id))
    return [item[2] for item in matched[:limit]]


async def sync_pair_attributes(
    factory: Factory,
    settings: Settings,
    account: OzonAccount,
    category_id: int,
    type_id: int,
) -> list[OzonCategoryAttribute]:
    """Fetch attribute schema for (category_id, type_id) from Ozon and save locally."""
    async with OzonClient.for_account(account, settings) as client:
        attrs = await client.category_attributes(category_id, type_id)
        if not attrs or any(positive_id(row.get("id")) is None for row in attrs):
            raise OzonResponseError(f"Ozon: неполная схема атрибутов для {category_id}/{type_id}")
        new_rows = {int(row["id"]): row for row in attrs}

        type_values: dict[tuple[int, int, int, int], DictionaryValue] = {}
        type_attr = new_rows.get(8229)
        if type_attr and positive_id(type_attr.get("dictionary_id")):
            try:
                async for page in client.dictionary_pages(category_id, type_id, 8229):
                    for row in page:
                        value_id, text = positive_id(row.get("id")), trimmed_text(row.get("value"))
                        if value_id and text:
                            type_values[(category_id, type_id, 8229, value_id)] = DictionaryValue(
                                text, bool(row.get("picture")), used=False,
                            )
            except OzonError:
                # Non-fatal: the attribute schema itself is valid and 8229 can be fetched on demand.
                type_values = {}

    async with factory() as session:
        await begin_immediate_if_sqlite(session)
        query = select(OzonCategoryAttribute).where(
            OzonCategoryAttribute.ozon_category_id == category_id,
            OzonCategoryAttribute.ozon_type_id == type_id,
        )
        previous = {row.attribute_id: row for row in await session.scalars(query)}
        for attr_id, attr in new_rows.items():
            model = previous.pop(attr_id, None)
            if model is None:
                model = OzonCategoryAttribute(
                    ozon_category_id=category_id, ozon_type_id=type_id, attribute_id=attr_id,
                )
                session.add(model)
            model.name = trimmed_text(attr.get("name")) or str(attr_id)
            model.attr_type = trimmed_text(attr.get("type")) or "String"
            model.max_value_count = rounded_integer(attr.get("max_value_count")) or 0
            model.attribute_complex_id = positive_id(attr.get("attribute_complex_id")) or 0
            model.dictionary_id = positive_id(attr.get("dictionary_id")) or 0
            for flag in ("is_required", "is_collection", "is_aspect", "category_dependent", "complex_is_collection"):
                setattr(model, flag, attr.get(flag) is True)
        for stale in previous.values():
            await session.delete(stale)
        if type_values:
            await write_dictionary(session, type_values)
        await session.commit()

        saved_stmt = (
            select(OzonCategoryAttribute)
            .where(
                OzonCategoryAttribute.ozon_category_id == category_id,
                OzonCategoryAttribute.ozon_type_id == type_id,
            )
            .order_by(
                OzonCategoryAttribute.is_required.desc(),
                OzonCategoryAttribute.name,
                OzonCategoryAttribute.attribute_id,
            )
        )
        return list(await session.scalars(saved_stmt))


async def list_attribute_values(
    factory: Factory,
    settings: Settings,
    account: OzonAccount,
    category_id: int,
    type_id: int,
    attribute_id: int,
    *,
    q: str = "",
    refresh: bool = False,
    limit: int = 100,
) -> AttributeDictionaryValuesResponse:
    async with factory() as session:
        attr = await session.get(OzonCategoryAttribute, (category_id, type_id, attribute_id))
        if attr is None or not attr.dictionary_id:
            raise ValueError("Справочник для выбранной характеристики не найден. Сначала загрузите схему Ozon.")
        dictionary_id = attr.dictionary_id
        has_complete_compact_cache = attribute_id in COMPACT and bool(attr.prompt_value_ids_json)
        cached_rows = list(
            await session.scalars(
                select(OzonDictionaryCache)
                .where(
                    OzonDictionaryCache.ozon_category_id == category_id,
                    OzonDictionaryCache.ozon_type_id == type_id,
                    OzonDictionaryCache.attribute_id == attribute_id,
                )
                .order_by(OzonDictionaryCache.value_text, OzonDictionaryCache.dictionary_value_id)
            )
        )
        if attribute_id in COMPACT and any(not row.used_in_shop for row in cached_rows):
            has_complete_compact_cache = True

    cleaned = q.strip()
    if not cleaned:
        if cached_rows and not refresh and (attribute_id not in COMPACT or has_complete_compact_cache):
            return AttributeDictionaryValuesResponse(
                attribute_id=attribute_id,
                dictionary_id=dictionary_id,
                values=[
                    DictionaryValueOption(
                        dictionary_value_id=row.dictionary_value_id,
                        value=row.value_text,
                        has_picture=row.has_picture,
                    )
                    for row in cached_rows[:limit]
                ],
                has_more=len(cached_rows) > limit,
                from_cache=True,
            )
        page: list[dict[str, Any]] = []
        has_next = False
        async with OzonClient.for_account(account, settings) as client:
            if attribute_id in COMPACT:
                async for chunk in client.dictionary_pages(category_id, type_id, attribute_id):
                    page.extend(chunk)
            else:
                page, has_next = await client.dictionary_page(category_id, type_id, attribute_id, limit=200)
        values_map = _parse_dictionary_rows(category_id, type_id, attribute_id, page)
        if values_map:
            async with factory.begin() as session:
                await begin_immediate_if_sqlite(session)
                await write_dictionary(session, values_map)
        options = sorted(
            (
                DictionaryValueOption(
                    dictionary_value_id=key[3],
                    value=val.text,
                    has_picture=bool(val.has_picture),
                )
                for key, val in values_map.items()
            ),
            key=lambda item: (item.value.casefold(), item.dictionary_value_id),
        )
        return AttributeDictionaryValuesResponse(
            attribute_id=attribute_id,
            dictionary_id=dictionary_id,
            values=options[:limit],
            has_more=has_next or len(options) > limit,
            from_cache=False,
        )

    queries = search_queries(attribute_id, cleaned)
    if not queries:
        needle = normalize_search_text(cleaned)
        filtered = [
            DictionaryValueOption(
                dictionary_value_id=row.dictionary_value_id,
                value=row.value_text,
                has_picture=row.has_picture,
            )
            for row in cached_rows
            if needle in row.normalized_text
        ]
        if filtered:
            return AttributeDictionaryValuesResponse(
                attribute_id=attribute_id,
                dictionary_id=dictionary_id,
                values=filtered[:limit],
                has_more=len(filtered) > limit,
                from_cache=True,
            )
        raise ValueError("Введите не менее двух символов для поиска по справочнику Ozon")

    values_map: dict[tuple[int, int, int, int], DictionaryValue] = {}
    fetched_remote = False
    if attribute_id in COMPACT:
        if refresh or not has_complete_compact_cache:
            fetched_remote = True
            remote_rows: list[dict[str, Any]] = []
            async with OzonClient.for_account(account, settings) as client:
                async for chunk in client.dictionary_pages(category_id, type_id, attribute_id):
                    remote_rows.extend(chunk)
            values_map = _parse_dictionary_rows(category_id, type_id, attribute_id, remote_rows)
            if values_map:
                async with factory.begin() as session:
                    await begin_immediate_if_sqlite(session)
                    await write_dictionary(session, values_map)
    else:
        fetched_remote = True
        remote_rows = []
        async with OzonClient.for_account(account, settings) as client:
            for query in queries:
                remote_rows.extend(await client.search_dictionary(category_id, type_id, attribute_id, query))
        values_map = _parse_dictionary_rows(category_id, type_id, attribute_id, remote_rows)
        if values_map:
            async with factory.begin() as session:
                await begin_immediate_if_sqlite(session)
                await write_dictionary(session, values_map)

    used_in_shop_by_id = {row.dictionary_value_id: row.used_in_shop for row in cached_rows}
    if attribute_id in COMPACT and fetched_remote:
        pool: dict[int, Entry] = {
            key[3]: Entry(key[3], val.text, used_in_shop_by_id.get(key[3], False), bool(val.has_picture))
            for key, val in values_map.items()
        }
    else:
        pool = {
            row.dictionary_value_id: Entry(row.dictionary_value_id, row.value_text, row.used_in_shop, row.has_picture)
            for row in cached_rows
        }
        for key, val in values_map.items():
            pool[key[3]] = Entry(key[3], val.text, used_in_shop_by_id.get(key[3], False), bool(val.has_picture))
    ranked = await run_heavy_cpu(rank_candidates, attribute_id, cleaned, list(pool.values()), True)
    tokens = normalize_search_text(cleaned).split()
    remote_ids = {key[3] for key in values_map} if attribute_id not in COMPACT else set()
    ranked = [
        item for item in ranked
        if item.dictionary_value_id in remote_ids
        or item.score >= YELLOW
        or (tokens and all(token in normalize_search_text(item.value) for token in tokens))
    ]
    return AttributeDictionaryValuesResponse(
        attribute_id=attribute_id,
        dictionary_id=dictionary_id,
        values=[
            DictionaryValueOption(
                dictionary_value_id=item.dictionary_value_id,
                value=item.value,
                has_picture=item.has_picture,
            )
            for item in ranked[:limit]
        ],
        has_more=len(ranked) > limit,
        from_cache=not fetched_remote,
    )


def _parse_dictionary_rows(
    category_id: int,
    type_id: int,
    attribute_id: int,
    rows: list[dict[str, Any]],
) -> dict[tuple[int, int, int, int], DictionaryValue]:
    values: dict[tuple[int, int, int, int], DictionaryValue] = {}
    for row in rows:
        value_id, text = positive_id(row.get("id")), trimmed_text(row.get("value"))
        if not value_id or not text:
            continue
        key = (category_id, type_id, attribute_id, value_id)
        picture = bool(row["picture"]) if "picture" in row else None
        prev = values.get(key)
        if prev and (prev.has_picture or picture is None):
            picture = prev.has_picture
        values[key] = DictionaryValue(text, picture, False)
    return values


def _check_scalar_value(attr: OzonCategoryAttribute, raw: Any) -> str | None:
    if isinstance(raw, dict) and "dictionary_value_id" in raw:
        return f"Характеристика «{attr.name}» не является справочником — уберите dictionary_value_id."
    val = raw.get("value") if isinstance(raw, dict) else raw
    attr_type = (attr.attr_type or "String").strip().casefold()
    if attr_type in _BOOLEAN_TYPES:
        text = str(val).lower() if isinstance(val, bool) else (trimmed_text(val) or "").lower()
        if text not in {"true", "false"}:
            return f"Для характеристики «{attr.name}» требуется логическое значение (Да/Нет)."
        return None
    if attr_type in _INTEGER_TYPES:
        if isinstance(val, bool):
            return f"Для характеристики «{attr.name}» требуется целое число."
        text = str(val).strip() if isinstance(val, int) else (trimmed_text(val) or "")
        try:
            int(text)
        except ValueError:
            return f"Для характеристики «{attr.name}» требуется целое число."
        return None
    if attr_type in _DECIMAL_TYPES:
        if isinstance(val, bool):
            return f"Для характеристики «{attr.name}» требуется числовое значение."
        text = str(val).strip() if isinstance(val, (int, float)) else (trimmed_text(val) or "")
        try:
            Decimal(text.replace(",", "."))
        except InvalidOperation:
            return f"Для характеристики «{attr.name}» требуется числовое значение."
        return None
    if not trimmed_text(val):
        return f"Значение характеристики «{attr.name}» не должно быть пустым."
    return None


def _extract_dict_entry(raw: Any) -> tuple[int | None, str | None]:
    if isinstance(raw, dict):
        return positive_id(raw.get("dictionary_value_id")), trimmed_text(raw.get("value"))
    return positive_id(raw), trimmed_text(raw)


async def check_binding_compatibility(
    factory: Factory,
    settings: Settings,
    account: OzonAccount | None,
    category_id: int,
    type_id: int,
    *,
    constants: dict[str, Any],
    fallbacks: dict[str, Any],
    field_rules: dict[str, Any],
    verify_remote: bool = True,
) -> BindingCompatibilityReport:
    """Check whether constants, fallbacks, and numeric field rules are compatible with (category_id, type_id)."""
    async with factory() as session:
        attrs = list(
            await session.scalars(
                select(OzonCategoryAttribute).where(
                    OzonCategoryAttribute.ozon_category_id == category_id,
                    OzonCategoryAttribute.ozon_type_id == type_id,
                )
            )
        )
        attrs_by_id = {attr.attribute_id: attr for attr in attrs}
        if not attrs_by_id:
            return BindingCompatibilityReport(
                ozon_category_id=category_id,
                ozon_type_id=type_id,
                schema_loaded=False,
                issues=[],
                required_attribute_ids=[],
            )
        cached_ids_by_attr: dict[int, set[int]] = {}
        cached_norm_by_attr: dict[int, set[str]] = {}
        complete_cache_attrs: set[int] = set()
        dict_attr_ids = [
            int(k)
            for src in (constants, fallbacks)
            for k in src
            if k.isdecimal() and int(k) in attrs_by_id and attrs_by_id[int(k)].dictionary_id > 0
        ]
        if dict_attr_ids:
            rows = (
                await session.execute(
                    select(
                        OzonDictionaryCache.attribute_id,
                        OzonDictionaryCache.dictionary_value_id,
                        OzonDictionaryCache.normalized_text,
                        OzonDictionaryCache.used_in_shop,
                    ).where(
                        OzonDictionaryCache.ozon_category_id == category_id,
                        OzonDictionaryCache.ozon_type_id == type_id,
                        OzonDictionaryCache.attribute_id.in_(set(dict_attr_ids)),
                    )
                )
            ).all()
            for aid, val_id, norm, used_in_shop in rows:
                cached_ids_by_attr.setdefault(aid, set()).add(val_id)
                cached_norm_by_attr.setdefault(aid, set()).add(norm)
                if aid in COMPACT and not used_in_shop:
                    complete_cache_attrs.add(aid)
            for aid in set(dict_attr_ids):
                if aid in COMPACT and attrs_by_id[aid].prompt_value_ids_json:
                    complete_cache_attrs.add(aid)

    issues: list[BindingCompatibilityIssue] = []
    remote_checks: list[tuple[IssueSource, OzonCategoryAttribute, int | None, str | None]] = []

    for source_name, mapping in (("constant", constants), ("fallback", fallbacks)):
        for key, raw in mapping.items():
            if not key.isdecimal():
                continue
            aid = int(key)
            attr = attrs_by_id.get(aid)
            if attr is None:
                issues.append(
                    BindingCompatibilityIssue(
                        attribute_id=aid,
                        attribute_name=None,
                        source=source_name,
                        code="missing_attribute",
                        message=f"Характеристика ID {aid} отсутствует в выбранном типе Ozon.",
                    )
                )
                continue
            if not attr.dictionary_id:
                err = _check_scalar_value(attr, raw)
                if err:
                    issues.append(
                        BindingCompatibilityIssue(
                            attribute_id=aid,
                            attribute_name=attr.name,
                            source=source_name,
                            code="invalid_type",
                            message=err,
                        )
                    )
                continue
            value_id, text = _extract_dict_entry(raw)
            if value_id is None and not text:
                issues.append(
                    BindingCompatibilityIssue(
                        attribute_id=aid,
                        attribute_name=attr.name,
                        source=source_name,
                        code="invalid_type",
                        message=f"Выберите допустимое значение из справочника «{attr.name}».",
                    )
                )
                continue
            cached_ids = cached_ids_by_attr.get(aid, set())
            cached_norms = cached_norm_by_attr.get(aid, set())
            if value_id is not None and value_id in cached_ids:
                continue
            if value_id is None and text and normalize_search_text(text) in cached_norms:
                continue
            remote_checks.append((source_name, attr, value_id, text))

    if remote_checks:
        if verify_remote and account is not None:
            for source_name, attr, value_id, text in remote_checks:
                valid = await _verify_dictionary_value_remote(
                    factory, settings, account, category_id, type_id, attr, value_id, text,
                )
                if not valid:
                    label = f"«{text}» (ID {value_id})" if text and value_id else (f"«{text}»" if text else f"ID {value_id}")
                    issues.append(
                        BindingCompatibilityIssue(
                            attribute_id=attr.attribute_id,
                            attribute_name=attr.name,
                            source=source_name,
                            code="invalid_dictionary_value",
                            message=f"Значение {label} недопустимо для характеристики «{attr.name}» в выбранном типе Ozon.",
                        )
                    )
        else:
            for source_name, attr, value_id, text in remote_checks:
                is_complete = attr.attribute_id in complete_cache_attrs
                label = f"«{text}» (ID {value_id})" if text and value_id else (f"«{text}»" if text else f"ID {value_id}")
                code: IssueCode = "invalid_dictionary_value" if is_complete else "unverified_dictionary_value"
                issues.append(
                    BindingCompatibilityIssue(
                        attribute_id=attr.attribute_id,
                        attribute_name=attr.name,
                        source=source_name,
                        code=code,
                        message=(
                            f"Значение {label} не найдено в справочнике «{attr.name}» выбранного типа Ozon."
                            if is_complete
                            else f"Значение {label} для «{attr.name}» ещё не подтверждено в справочнике выбранного типа Ozon."
                        ),
                    )
                )

    for key in field_rules:
        clean_key = key.removeprefix("extra_attributes_json.")
        if not clean_key.isdecimal():
            continue
        aid = int(clean_key)
        if aid not in attrs_by_id:
            issues.append(
                BindingCompatibilityIssue(
                    attribute_id=aid,
                    attribute_name=None,
                    source="field_rule",
                    code="missing_attribute",
                    message=f"Правило выгрузки ссылается на характеристику ID {aid}, которой нет в выбранном типе Ozon.",
                )
            )

    return BindingCompatibilityReport(
        ozon_category_id=category_id,
        ozon_type_id=type_id,
        schema_loaded=True,
        issues=issues,
        required_attribute_ids=sorted(attr.attribute_id for attr in attrs if attr.is_required),
    )


async def _verify_dictionary_value_remote(
    factory: Factory,
    settings: Settings,
    account: OzonAccount,
    category_id: int,
    type_id: int,
    attr: OzonCategoryAttribute,
    value_id: int | None,
    text: str | None,
) -> bool:
    search_text = text or ("Нет бренда" if attr.attribute_id == 85 else "")
    queries = search_queries(attr.attribute_id, search_text) if search_text else []
    rows: list[dict[str, Any]] = []
    async with OzonClient.for_account(account, settings) as client:
        if attr.attribute_id in COMPACT:
            async for page in client.dictionary_pages(category_id, type_id, attr.attribute_id):
                rows.extend(page)
        else:
            if queries:
                for query in queries:
                    rows.extend(await client.search_dictionary(category_id, type_id, attr.attribute_id, query))
            if not rows:
                page, _ = await client.dictionary_page(category_id, type_id, attr.attribute_id, limit=200)
                rows.extend(page)
    values_map = _parse_dictionary_rows(category_id, type_id, attr.attribute_id, rows)
    if values_map:
        async with factory.begin() as session:
            await begin_immediate_if_sqlite(session)
            await write_dictionary(session, values_map)
    if value_id is not None:
        return (category_id, type_id, attr.attribute_id, value_id) in values_map
    if text:
        target = normalize_search_text(text)
        return any(normalize_search_text(val.text) == target for val in values_map.values())
    return False


async def _is_dictionary_cache_complete(
    session: AsyncSession,
    category_id: int,
    type_id: int,
    attr: OzonCategoryAttribute,
) -> bool:
    """Return True only when local cache for (category_id, type_id, attr) is known to be complete."""
    if attr.attribute_id not in COMPACT:
        return False
    if attr.prompt_value_ids_json:
        return True
    non_shop_row = await session.scalar(
        select(OzonDictionaryCache.dictionary_value_id)
        .where(
            OzonDictionaryCache.ozon_category_id == category_id,
            OzonDictionaryCache.ozon_type_id == type_id,
            OzonDictionaryCache.attribute_id == attr.attribute_id,
            OzonDictionaryCache.used_in_shop.is_(False),
        )
        .limit(1)
    )
    return non_shop_row is not None


def _extract_numeric_rule_id(key: Any) -> int | None:
    if not isinstance(key, str):
        return None
    clean_key = key.removeprefix("extra_attributes_json.")
    return int(clean_key) if clean_key.isdecimal() else None


def _rule_requirement(rule: Any) -> str | None:
    if not isinstance(rule, dict):
        return None
    requirement = rule.get("requirement", rule.get("level"))
    return requirement if isinstance(requirement, str) else None


def _parse_pair_key(pair_key: Any) -> tuple[int, int] | None:
    if not isinstance(pair_key, str) or ":" not in pair_key:
        return None
    cat_str, sep, type_str = pair_key.partition(":")
    if sep and cat_str.isdecimal() and type_str.isdecimal():
        return int(cat_str), int(type_str)
    return None


def _profile_target_pairs(profile: CategoryProfile) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    if profile.ozon_category_id and profile.ozon_type_id:
        pairs.add((int(profile.ozon_category_id), int(profile.ozon_type_id)))
    epochs = profile.epoch_rules_json or {}
    for item in epochs.get("ranges", []) or []:
        if isinstance(item, dict) and item.get("ozon_category_id") and item.get("ozon_type_id"):
            pairs.add((int(item["ozon_category_id"]), int(item["ozon_type_id"])))
    default = epochs.get("default")
    if isinstance(default, dict) and default.get("ozon_category_id") and default.get("ozon_type_id"):
        pairs.add((int(default["ozon_category_id"]), int(default["ozon_type_id"])))
    for sub in (profile.subtype_profiles_json or {}).values():
        if isinstance(sub, dict) and sub.get("ozon_category_id") and sub.get("ozon_type_id"):
            pairs.add((int(sub["ozon_category_id"]), int(sub["ozon_type_id"])))
    return pairs


async def validate_profile_binding_on_save(session: AsyncSession, profile: CategoryProfile) -> list[str]:
    """Local (no-network) compatibility guard on category save when target pair schemas are loaded."""
    pairs = _profile_target_pairs(profile)
    if not pairs:
        return []
    constants = profile.constants_json or {}
    fallbacks = profile.fallbacks_json or {}
    field_rules = profile.field_rules_json or {}
    pair_rules_map = (profile.epoch_rules_json or {}).get("field_rules_by_pair") or {}

    has_numeric_values = any(
        isinstance(k, str) and k.isdecimal()
        for src in (constants, fallbacks)
        for k in src
    )
    has_required_rules = any(
        _rule_requirement(rule) == "shop_required" and _extract_numeric_rule_id(k) is not None
        for k, rule in field_rules.items()
    )
    has_pair_required_rules = any(
        isinstance(rules, dict)
        and any(
            _rule_requirement(rule) == "shop_required" and _extract_numeric_rule_id(k) is not None
            for k, rule in rules.items()
        )
        for rules in pair_rules_map.values()
    )
    if not (has_numeric_values or has_required_rules or has_pair_required_rules):
        return []

    attrs_by_pair: dict[tuple[int, int], dict[int, OzonCategoryAttribute]] = {}
    for cat_id, type_id in pairs:
        rows = list(
            await session.scalars(
                select(OzonCategoryAttribute).where(
                    OzonCategoryAttribute.ozon_category_id == cat_id,
                    OzonCategoryAttribute.ozon_type_id == type_id,
                )
            )
        )
        if rows:
            attrs_by_pair[(cat_id, type_id)] = {row.attribute_id: row for row in rows}

    errors: list[str] = []
    for pair_key, rules in pair_rules_map.items():
        parsed = _parse_pair_key(pair_key)
        if parsed is None or parsed not in attrs_by_pair or not isinstance(rules, dict):
            continue
        pair_attrs = attrs_by_pair[parsed]
        seen_pair_missing: set[int] = set()
        for key, rule in rules.items():
            if _rule_requirement(rule) != "shop_required":
                continue
            aid = _extract_numeric_rule_id(key)
            if aid is None or aid in seen_pair_missing or aid in pair_attrs:
                continue
            seen_pair_missing.add(aid)
            errors.append(
                f"Обязательное правило выгрузки для ID {aid} несовместимо: "
                f"характеристики нет в выбранном типе Ozon ({parsed[0]}/{parsed[1]})"
            )

    # Only enforce profile-level missing-attribute checks if all configured pairs already have local schemas.
    if len(attrs_by_pair) != len(pairs):
        return errors

    for source_label, mapping in (("Константа", constants), ("Заглушка", fallbacks)):
        for key, raw in mapping.items():
            if not isinstance(key, str) or not key.isdecimal():
                continue
            aid = int(key)
            matching_attrs = [
                (pair, pair_attrs[aid])
                for pair, pair_attrs in attrs_by_pair.items()
                if aid in pair_attrs
            ]
            if not matching_attrs:
                errors.append(f"{source_label} для ID {aid} несовместима: характеристики нет в выбранном типе Ozon")
                continue

            # If at least one pair treats it as scalar and value is scalar-valid, accept.
            scalar_attrs = [attr for _, attr in matching_attrs if not attr.dictionary_id]
            dict_pairs = [(pair, attr) for pair, attr in matching_attrs if attr.dictionary_id]
            if scalar_attrs and not dict_pairs:
                err = _check_scalar_value(scalar_attrs[0], raw)
                if err:
                    errors.append(err)
                continue

            if dict_pairs:
                value_id, text = _extract_dict_entry(raw)
                if value_id is None and not text:
                    errors.append(f"{source_label} для «{dict_pairs[0][1].name}» должна содержать значение справочника")
                    continue
                if value_id is not None:
                    found_in_cache = False
                    all_complete = True
                    for (cat_id, type_id), attr in dict_pairs:
                        hit = await session.get(OzonDictionaryCache, (cat_id, type_id, aid, value_id))
                        if hit is not None:
                            found_in_cache = True
                            break
                        if not await _is_dictionary_cache_complete(session, cat_id, type_id, attr):
                            all_complete = False
                    if not found_in_cache and all_complete:
                        errors.append(
                            f"{source_label} «{text or value_id}» (ID {value_id}) недопустима для «{dict_pairs[0][1].name}» в выбранном типе Ozon"
                        )

    seen_missing_rules: set[int] = set()
    for key, rule in field_rules.items():
        if _rule_requirement(rule) != "shop_required":
            continue
        aid = _extract_numeric_rule_id(key)
        if aid is None or aid in seen_missing_rules:
            continue
        if not any(aid in pair_attrs for pair_attrs in attrs_by_pair.values()):
            seen_missing_rules.add(aid)
            errors.append(
                f"Обязательное правило выгрузки для ID {aid} несовместимо: характеристики нет в выбранном типе Ozon"
            )
    return errors

