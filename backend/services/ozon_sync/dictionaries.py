"""Refresh Ozon attribute schemas and dictionary caches used by catalog items."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from itertools import batched

from sqlalchemy import delete, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import (
    OzonCategoryAttribute, OzonDictionaryCache, OzonDictionaryMiss,
)
from backend.db.search.text import normalize_search_text
from backend.db.session import begin_immediate_if_sqlite, for_update_if_supported, lock_for_write
from backend.services.ozon_client import OzonClient, OzonHTTPError, OzonResponseError
from backend.services.worker import JobExecutionContext

from .runtime import check_running
from .types import (
    CatalogProduct, DictionaryKey, DictionaryValue, Pair, object_rows, positive_id,
    rounded_integer, trimmed_text,
)

# These compact dictionaries are scoped to a category/type even where Ozon's schema
# marks category_dependent=false. Giant dictionaries are searched only for used values.
_COMPACT_DICTIONARIES = {8229, 22232, 9236, 9300, 22405, 20688, 22958, 23273}


async def refresh_schemas(
    ctx: JobExecutionContext, client: OzonClient, pairs: Iterable[Pair],
) -> dict[DictionaryKey, bool]:
    pictures: dict[DictionaryKey, bool] = {}
    for category_id, type_id in sorted(pairs):
        await check_running(ctx)
        attrs = await client.category_attributes(category_id, type_id)
        if not attrs or any(positive_id(row.get("id")) is None for row in attrs):
            raise OzonResponseError(f"Ozon: неполная схема атрибутов для {category_id}/{type_id}")
        new_rows = {row["id"]: row for row in attrs}

        async with ctx.session_factory() as session:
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
            await session.commit()

        for attr_id in sorted(new_rows.keys() & _COMPACT_DICTIONARIES):
            if not positive_id(new_rows[attr_id].get("dictionary_id")):
                continue
            if attr_id == 23273:
                values = await refresh_directions(ctx, client, category_id, type_id)
                pictures.update({key: value.has_picture for key, value in values.items()})
                continue
            async for page in client.dictionary_pages(category_id, type_id, attr_id):
                await check_running(ctx)
                values = {}
                for row in page:
                    if (value_id := positive_id(row.get("id"))) and (text := trimmed_text(row.get("value"))):
                        key = (category_id, type_id, attr_id, value_id)
                        pictures[key] = bool(row.get("picture"))
                        values[key] = DictionaryValue(text, pictures[key], used=False)
                async with ctx.session_factory() as session:
                    await begin_immediate_if_sqlite(session)
                    await write_dictionary(session, values)
                    await session.commit()
    return pictures


async def refresh_directions(ctx, client, category_id, type_id) -> dict[DictionaryKey, DictionaryValue]:
    """Publish a complete dictionary atomically, retaining historical cache candidates for 7.1."""
    values = {}
    async for page in client.dictionary_pages(category_id, type_id, 23273):
        await check_running(ctx)
        for row in page:
            value_id, name = positive_id(row.get("id")), trimmed_text(row.get("value"))
            if not value_id or not name:
                raise OzonResponseError("Неполная строка в справочнике 23273")
            values[(category_id, type_id, 23273, value_id)] = DictionaryValue(name, bool(row.get("picture")), False)
    async with ctx.session_factory.begin() as session:
        attribute = (await lock_for_write(session, select(OzonCategoryAttribute).where(
            OzonCategoryAttribute.ozon_category_id == category_id,
            OzonCategoryAttribute.ozon_type_id == type_id, OzonCategoryAttribute.attribute_id == 23273,
        ))).scalar_one_or_none()
        await write_dictionary(session, values)
        if attribute is not None:
            attribute.prompt_value_ids_json = sorted(key[-1] for key in values)
    return values


def collect_used_values(products: Iterable[CatalogProduct]) -> dict[DictionaryKey, DictionaryValue]:
    values: dict[DictionaryKey, DictionaryValue] = {}
    for product in products:
        category_id, type_id = product.category_id, product.type_id
        if not category_id or not type_id:
            continue
        attributes = list(object_rows(product.details.get("attributes")))
        for group in object_rows(product.details.get("complex_attributes")):
            attributes.extend(object_rows(group.get("attributes")))
        for row in attributes:
            if not (attr_id := positive_id(row.get("id"))):
                continue
            for value in object_rows(row.get("values")):
                value_id = positive_id(value.get("dictionary_value_id"))
                text = trimmed_text(value.get("value"))
                if value_id and text:
                    key = (category_id, type_id, attr_id, value_id)
                    picture = bool(value["picture"]) if "picture" in value else None
                    if picture is None and key in values:
                        picture = values[key].has_picture
                    values[key] = DictionaryValue(text, picture, used=True)
    return values


async def load_cached_pictures(
    ctx: JobExecutionContext, values: dict[DictionaryKey, DictionaryValue], known: dict[DictionaryKey, bool | None],
) -> None:
    for key, value in values.items():
        if value.has_picture is not None:
            known[key] = value.has_picture
    missing_keys = [key for key in values if key not in known]
    if not missing_keys:
        return
    cache_key = tuple_(
        OzonDictionaryCache.ozon_category_id, OzonDictionaryCache.ozon_type_id,
        OzonDictionaryCache.attribute_id, OzonDictionaryCache.dictionary_value_id,
    )
    async with ctx.session_factory() as session:
        for batch in batched(missing_keys, 200):
            rows = (await session.execute(select(
                OzonDictionaryCache.ozon_category_id, OzonDictionaryCache.ozon_type_id,
                OzonDictionaryCache.attribute_id, OzonDictionaryCache.dictionary_value_id,
            ).where(cache_key.in_(batch)))).all()
            for row in rows:
                # The database already knows this key. Preserve its flag unless Ozon supplies a new observation.
                known[(row[0], row[1], row[2], row[3])] = None


async def resolve_pictures(
    ctx: JobExecutionContext, client: OzonClient, values: dict[DictionaryKey, DictionaryValue],
    known: dict[DictionaryKey, bool | None],
) -> None:
    missing = {key: value for key, value in values.items() if key not in known}
    for key, value in missing.items():
        if value.has_picture is not None:
            known[key] = value.has_picture
    queries: dict[tuple[int, int, int, str], list[DictionaryKey]] = {}
    for key, value in missing.items():
        if key not in known and len(value.text) >= 2:
            queries.setdefault((*key[:3], value.text), []).append(key)

    async def lookup(query: tuple[int, int, int, str]) -> dict[int, bool]:
        try:
            rows = await client.search_dictionary(*query)
        except OzonHTTPError as exc:
            if exc.status_code not in {400, 404}:
                raise
            # An old listing may refer to a value or pair no longer exposed by Ozon.
            return {}
        return {row["id"]: bool(row.get("picture")) for row in rows if positive_id(row.get("id"))}

    for batch in batched(queries, 4):
        await check_running(ctx)
        results = await asyncio.gather(*(lookup(query) for query in batch), return_exceptions=True)
        for query, result in zip(batch, results, strict=True):
            if isinstance(result, BaseException):
                raise result
            for key in queries[query]:
                known[key] = result.get(key[3])
    for key, value in values.items():
        values[key] = DictionaryValue(value.text, known.get(key), True)


async def write_dictionary(
    session: AsyncSession, values: dict[DictionaryKey, DictionaryValue],
) -> None:
    cache_key = tuple_(
        OzonDictionaryCache.ozon_category_id, OzonDictionaryCache.ozon_type_id,
        OzonDictionaryCache.attribute_id, OzonDictionaryCache.dictionary_value_id,
    )
    miss_key = tuple_(
        OzonDictionaryMiss.ozon_category_id, OzonDictionaryMiss.ozon_type_id,
        OzonDictionaryMiss.attribute_id, OzonDictionaryMiss.normalized_query,
    )
    for keys in batched(values, 200):
        query = select(OzonDictionaryCache).where(cache_key.in_(keys))
        existing = {
            (row.ozon_category_id, row.ozon_type_id, row.attribute_id, row.dictionary_value_id): row
            for row in await session.scalars(for_update_if_supported(query, session))
        }
        seen_texts = set()
        for key in keys:
            value = values[key]
            normalized = normalize_search_text(value.text)
            row = existing.get(key)
            if row is None:
                row = OzonDictionaryCache(
                    ozon_category_id=key[0], ozon_type_id=key[1], attribute_id=key[2],
                    dictionary_value_id=key[3], used_in_shop=False, has_picture=False,
                )
                session.add(row)
            row.value_text = value.text
            row.normalized_text = normalized
            row.used_in_shop = row.used_in_shop or value.used
            if value.has_picture is not None:
                row.has_picture = value.has_picture
            seen_texts.add((*key[:3], normalized))
        await session.execute(delete(OzonDictionaryMiss).where(miss_key.in_(seen_texts)))
