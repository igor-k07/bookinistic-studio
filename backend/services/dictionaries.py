"""Hybrid Ozon lookup and optimistic, account-scoped card review."""

from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import timedelta

from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from backend.config import Settings
from backend.db.models import (
    Alias, CategoryProfile, Item, ItemRawSnapshot, OzonAccount, OzonCategoryAttribute as Attribute,
    OzonDictionaryCache as Cache, OzonDictionaryMiss as Miss, utcnow,
)
from backend.db.search.text import normalize_search_text
from backend.db.session import begin_immediate_if_sqlite, lock_for_write
from backend.heavy_cpu import run_heavy_cpu
from backend.services.dictionary_choices import manual_fields, remember_manual_choices, store_selected_value
from backend.services.dictionary_fields import (
    BOOK_ATTRIBUTES, Decision, DictionaryField, DictionaryReview, Target, missing, sources, target_for,
)
from backend.services.dictionary_matching import (
    YELLOW, Candidate, Entry, automatic, rank_candidates, search_queries,
)
from backend.services.isbn_lookup import PERSON_FIELDS, names
from backend.services.item_patch.merge import patch_item
from backend.services.item_patch.storage import _has_active_ozon_flight
from backend.services.ozon_client import OzonClient, OzonError, OzonResponseError
from backend.services.ozon_sync.cards import product_attributes
from backend.services.ozon_sync.dictionaries import write_dictionary
from backend.services.ozon_sync.types import DictionaryValue, positive_id, trimmed_text
from backend.services.templates import refresh_missing

Factory = async_sessionmaker[AsyncSession]
Scope = tuple[int, int, int]
# Known small dictionaries can be fetched in full. Never paginate an unknown or giant dictionary.
COMPACT = {4189, 4389, 23273, 9356, 10755, 22232, 8857, 8862, 9236, 22391,
           8229, 9300, 22405, 20688, 22958}
GIANT = {1, 7, 85, 102, 105, 112, 118, 127}


class ReviewConflict(Exception):
    pass


class UnknownItem(Exception):
    pass


def _scope(model, scope: Scope):
    return (model.ozon_category_id == scope[0], model.ozon_type_id == scope[1], model.attribute_id == scope[2])


async def mark_alias_stale(
    session: AsyncSession, scope: Scope, source: str, rejected_id: int,
) -> None:
    """Called by the upload handler on a specific dictionary rejection, never a transport error."""
    await session.execute(update(Alias).where(
        *_scope(Alias, scope), Alias.normalized_source_text == normalize_search_text(source),
        Alias.dictionary_value_id == rejected_id,
    ).values(is_stale=True))


class Lookup:
    """One lazy HTTP client per review. All SQL sessions close before scoring and network I/O."""

    def __init__(self, factory: Factory, settings: Settings, account: OzonAccount, stack: AsyncExitStack):
        self.factory = factory
        self.settings = settings
        self.account = account
        self.stack = stack
        self.client: OzonClient | None = None
        self.compact_entries: dict[Scope, list[Entry]] = {}

    async def remote(self, scope: Scope, queries: list[str]) -> list[Entry]:
        if scope in self.compact_entries:
            return self.compact_entries[scope]
        if not self.client:
            self.client = await self.stack.enter_async_context(OzonClient.for_account(self.account, self.settings))
        rows = []
        if scope[2] in COMPACT:
            async for page in self.client.dictionary_pages(*scope):
                rows.extend(page)
        else:
            # Ozon searches е and ё separately. Rank their combined results,
            # since a nonempty variant can still contain only unrelated rows.
            for query in queries:
                rows.extend(await self.client.search_dictionary(*scope, query))
        values = {}
        for row in rows:
            value_id, text = positive_id(row.get("id")), trimmed_text(row.get("value"))
            if not value_id or not text:
                raise OzonResponseError("Неполная строка справочника Ozon")
            key = (*scope, value_id)
            picture = bool(row["picture"]) if "picture" in row else None
            previous = values.get(key)
            if previous and (previous.has_picture or picture is None):
                picture = previous.has_picture
            values[key] = DictionaryValue(text, picture, False)
        entries = []
        if values:
            async with self.factory.begin() as session:
                await begin_immediate_if_sqlite(session)
                await write_dictionary(session, values)
                await session.flush()
                entries = await _entries(session, scope, [key[-1] for key in values])
        if scope[2] in COMPACT:
            self.compact_entries[scope] = entries
        return entries

    async def resolve(
        self, scope: Scope, source: str, *, force: bool = False, manual_id: int | None = None,
        excluded: int | None = None,
    ) -> Decision | None:
        aid = scope[2]
        normalized = normalize_search_text(source)
        if not normalized or len(normalized) > 512:
            return None
        key = (*scope, normalized)
        async with self.factory() as session:
            alias = await session.get(Alias, key)
            miss = await session.get(Miss, key)
            if alias and not alias.is_stale:
                entries = [Entry(alias.dictionary_value_id, alias.resolved_text)]
            else:
                # The indexed equality path avoids scanning a giant dictionary on common hits.
                entries = await _entries(session, scope, normalized=normalized)
                if alias:
                    entries = [e for e in entries if e.dictionary_value_id != alias.dictionary_value_id]
                if not entries or force:
                    entries = await _entries(session, scope)
        if alias and not alias.is_stale:
            if manual_id == alias.dictionary_value_id:
                # This position was explicitly confirmed on this card.
                return _matched(source, "manual", entries[0])
            candidate, = await run_heavy_cpu(rank_candidates, aid, source, entries, True)
            if candidate.initials_conflict:
                return Decision(source=source, status="yellow", reason="ambiguous", candidates=[candidate])
            return _matched(source, "alias", candidate)
        rejected = {excluded, alias.dictionary_value_id if alias else None}
        pool = {entry.dictionary_value_id: entry for entry in entries if entry.dictionary_value_id not in rejected}
        ranked = await run_heavy_cpu(rank_candidates, aid, source, list(pool.values()))
        best = automatic(ranked)
        fresh = miss and miss.checked_at > utcnow() - timedelta(days=self.settings.ozon_negative_cache_ttl_days)
        queries = search_queries(aid, source)
        if best and not force:
            return _matched(source, "cache", best)
        if queries and (force or not fresh):
            if miss:
                async with self.factory.begin() as session:
                    await _clear_miss(session, scope, normalized)
            remote = await self.remote(scope, queries)
            pool.update((e.dictionary_value_id, e) for e in remote if e.dictionary_value_id not in rejected)
            ranked = await run_heavy_cpu(rank_candidates, aid, source, list(pool.values()))
            best = automatic(ranked)
            if not ranked:
                async with self.factory.begin() as session:
                    await begin_immediate_if_sqlite(session)
                    await session.merge(Miss(
                        ozon_category_id=scope[0], ozon_type_id=scope[1], attribute_id=aid,
                        normalized_query=normalized, checked_at=utcnow(),
                    ))
            if best:
                return _matched(source, "ozon", best)
        if ranked:
            return Decision(source=source, status="yellow", reason="ambiguous", candidates=ranked[:50])
        return None

    async def cached_selection(self, scope: Scope, source: str, selected_id: int) -> Entry | None:
        async with self.factory() as session:
            cached = await session.get(Cache, (*scope, selected_id))
            alias = await session.get(Alias, (*scope, normalize_search_text(source)))
        rejected = alias and alias.is_stale and alias.dictionary_value_id == selected_id
        if cached and cached.value_text == source and not rejected:
            return Entry(selected_id, source)
        return None

    async def check_field(
        self, target: Target, attr: Attribute, item: Item, choices: dict, force: bool,
        imported: list[dict] | None = None,
    ) -> DictionaryField | None:
        aid = attr.attribute_id
        scope = (*target.pair, aid)
        required = attr.is_required or str(aid) in target.shop_required
        if str(aid) in target.constants:
            decision = await self.configured(scope, attr, target.constants[str(aid)], fixed=True)
            if decision is None:
                decision = Decision(source="", status="red", reason="invalid_constant")
            return DictionaryField(name=attr.name, required=required, values=[decision])

        inputs = sources(item, attr)
        fallback = target.fallbacks.get(str(aid)) if attr.is_required else None
        if not inputs and not required and aid != 8229:
            return None
        decisions = []
        for index, source in enumerate(inputs or [""]):
            decision = None
            if source and attr.dictionary_id:
                choice = choices.get(str(index))
                if choice and choice["source"] != source:
                    choice = None
                manual_id = None
                if choice and choice.get("reason") == "selected":
                    entry = await self.cached_selection(scope, source, choice["dictionary_value_id"])
                    if entry:
                        decision = _matched(source, "selected", entry)
                elif choice:
                    manual_id = choice["dictionary_value_id"]
                exclusions = (item.field_meta_json or {}).get("rejected_dictionary_ids", {})
                excluded = exclusions.get(":".join(map(str, (*scope, source))))
                if not choice and not force and imported and index < len(imported):
                    original = imported[index]
                    original_id = positive_id(original.get("dictionary_value_id"))
                    if original_id and original_id != excluded and trimmed_text(original.get("value")) == source:
                        async with self.factory() as session:
                            alias = await session.get(Alias, (*scope, normalize_search_text(source)))
                        if not alias or (alias.is_stale and alias.dictionary_value_id != original_id):
                            decision = _matched(source, "imported", Entry(original_id, source))
                if decision is None and manual_id is None and not force and aid in {9356, 10755}:
                    selected = (item.extra_attributes_json or {}).get(str(aid))
                    if isinstance(selected, dict) and selected.get("value") == source:
                        selected_id = positive_id(selected.get("dictionary_value_id"))
                        if selected_id and selected_id != excluded:
                            entry = await self.cached_selection(scope, source, selected_id)
                            if entry:
                                decision = _matched(source, "cache", entry)
                if decision is None:
                    decision = await self.resolve(scope, source, force=force, manual_id=manual_id, excluded=excluded)
            elif source:
                decision = Decision(source=source, status="green", reason="text", value=source)
            elif aid == 8229:
                # The default type value must actually exist in this pair's dictionary.
                decision = await self.configured(scope, attr, {"dictionary_value_id": target.pair[1]})
            if not decision and fallback:
                decision = await self.configured(scope, attr, fallback)
                if decision:
                    decision = Decision(source=source, status="yellow", reason="fallback",
                                        value=decision.value, dictionary_value_id=decision.dictionary_value_id)
            decisions.append(decision or missing(source, required))
        return DictionaryField(name=attr.name, required=required, values=decisions)

    async def configured(
        self, scope: Scope, attr: Attribute, raw: object, *, fixed: bool = False,
    ) -> Decision | None:
        value = raw.get("value") if isinstance(raw, dict) else raw
        text = trimmed_text(value)
        key = positive_id(raw.get("dictionary_value_id") if isinstance(raw, dict) else raw)
        if fixed and isinstance(raw, dict) and "dictionary_value_id" in raw and (not key or not attr.dictionary_id):
            return None
        if not attr.dictionary_id:
            if fixed and attr.attr_type == "Boolean":
                text = str(value).lower() if isinstance(value, bool) else (text or "").lower()
                if text not in {"true", "false"}:
                    return None
            return Decision(source="", status="green", reason="constant", value=text) if text else None
        if key:
            async with self.factory() as session:
                entries = await _entries(session, scope, [key])
            if entries:
                return _matched("", "constant", entries[0])
            # Old profiles can configure the official brand placeholder by ID alone.
            # Its label is only a search term. The response still has to contain the configured ID.
            search_text = text or ("Нет бренда" if attr.attribute_id == 85 else "")
            queries = search_queries(attr.attribute_id, search_text)
            if attr.attribute_id in COMPACT or queries:
                for entry in await self.remote(scope, queries):
                    if entry.dictionary_value_id == key:
                        return _matched("", "constant", entry)
            return None
        if text:
            result = await self.resolve(scope, text)
            if result and result.status == "green":
                return _matched("", "constant", result)
        return None


def _matched(source, reason, candidate) -> Decision:
    return Decision(source=source, status="green", reason=reason,
                    dictionary_value_id=candidate.dictionary_value_id, value=candidate.value)


async def _entries(
    session: AsyncSession, scope: Scope, ids: list[int] | None = None, *, normalized: str | None = None,
) -> list[Entry]:
    stmt = select(Cache.dictionary_value_id, Cache.value_text, Cache.used_in_shop, Cache.has_picture).where(
        *_scope(Cache, scope))
    if normalized is not None:
        stmt = stmt.where(Cache.normalized_text == normalized)
    if ids is not None:
        stmt = stmt.where(Cache.dictionary_value_id.in_(ids))
    return [Entry(*row) for row in await session.execute(stmt)]


async def _clear_miss(session: AsyncSession, scope: Scope, query: str) -> None:
    await session.execute(delete(Miss).where(*_scope(Miss, scope), Miss.normalized_query == query))


async def _context(
    session: AsyncSession, item_id: str, account_id: int, *, write: bool = False, publishing: bool = False,
) -> tuple[Item, OzonAccount, Target]:
    stmt = select(Item).where(Item.id == item_id, Item.deleted_at.is_(None)).options(
        selectinload(Item.book_details), selectinload(Item.listings),
    )
    item = (await lock_for_write(session, stmt)).scalar_one_or_none() if write else await session.scalar(stmt)
    if not item:
        raise UnknownItem
    listing = next((row for row in item.listings if row.account_id == account_id), None)
    if not listing:
        raise ReviewConflict("Изменилась привязка к кабинету")
    if write and not publishing and await _has_active_ozon_flight(session, item):
        raise ReviewConflict("Уже идёт выгрузка или восстановление")
    profile = await session.get(CategoryProfile, item.category_code)
    account = await session.get(OzonAccount, account_id)
    target = target_for(item, listing, profile, account)
    return item, account, target


async def search(
    factory: Factory, settings: Settings, item_id: str, account_id: int, attribute_id: int, query: str,
) -> list[Candidate]:
    async with factory() as session:
        _, account, target = await _context(session, item_id, account_id)
        scope = (*target.pair, attribute_id)
        attr = await session.get(Attribute, scope)
        if not attr or not attr.dictionary_id:
            raise ValueError("Нет такого справочника для этой категории и типа")
    if not query.strip() and attribute_id not in GIANT:
        if attribute_id in COMPACT:
            try:
                async with AsyncExitStack() as stack:
                    entries = await Lookup(factory, settings, account, stack).remote(scope, [])
            except OzonError:
                async with factory() as session:
                    entries = await _entries(session, scope)
                if not entries:
                    raise
        else:
            async with factory() as session:
                entries = await _entries(session, scope)
            if not entries:
                async with OzonClient.for_account(account, settings) as client:
                    page, _ = await client.dictionary_page(*scope, limit=200)
                values = {}
                for row in page:
                    value_id, text = positive_id(row.get("id")), trimmed_text(row.get("value"))
                    if value_id and text:
                        values[(*scope, value_id)] = DictionaryValue(
                            text, bool(row["picture"]) if "picture" in row else None, False,
                        )
                if values:
                    async with factory.begin() as session:
                        await begin_immediate_if_sqlite(session)
                        await write_dictionary(session, values)
                        await session.flush()
                        entries = await _entries(session, scope, [key[-1] for key in values])
        return [
            Candidate(dictionary_value_id=entry.dictionary_value_id, value=entry.value,
                      used_in_shop=entry.used_in_shop, has_picture=entry.has_picture, score=0, initials_conflict=False)
            for entry in sorted(entries, key=lambda row: row.value.casefold())[:50]
        ]
    queries = search_queries(attribute_id, query)
    if not queries:
        raise ValueError("Введите не менее двух символов")
    async with AsyncExitStack() as stack:
        entries = await Lookup(factory, settings, account, stack).remote(scope, queries)
    ranked = await run_heavy_cpu(rank_candidates, attribute_id, query, entries, True)
    if attribute_id in COMPACT:
        needle = normalize_search_text(query)
        ranked = [c for c in ranked if c.score >= YELLOW or needle in normalize_search_text(c.value)]
    return ranked[:50]


def _scoped_fields(previous: dict | None, review: DictionaryReview) -> dict:
    if previous and (previous["account_id"], previous["ozon_category_id"], previous["ozon_type_id"]) == (
        review.account_id, review.ozon_category_id, review.ozon_type_id,
    ):
        return previous["fields"]
    return {}


def _save(item: Item, review: DictionaryReview) -> int:
    review.summarize()
    meta = dict(item.field_meta_json or {})
    previous = meta.get("dictionaries")
    remember_manual_choices(meta, item.id, previous)
    prior_fields = _scoped_fields(previous, review)
    for key, field in review.fields.items():
        prior = prior_fields.get(key, {}).get("values", [])
        for old, new in zip(prior, field.values):
            if old["reason"] == "ozon" and new.reason == "cache" and (
                old["source"], old["dictionary_value_id"], old["value"],
            ) == (new.source, new.dictionary_value_id, new.value):
                new.reason = "ozon"
    meta["dictionaries"] = review.model_dump()
    remember_manual_choices(meta, item.id, meta["dictionaries"])
    refresh_missing(item, previous, meta["dictionaries"], item.manual_locks_json or [])
    item.field_meta_json = meta
    if previous != meta["dictionaries"]:
        item.version += 1
        item.review_confirmed = False
    return item.version


async def _check_applied_aliases(session: AsyncSession, review: DictionaryReview) -> None:
    expected = [
        ((int(attribute_id), normalize_search_text(value.source)), value.dictionary_value_id)
        for attribute_id, field in review.fields.items()
        for value in field.values
        if value.reason in {"alias", "manual"}
    ]
    if not expected:
        return
    columns = (Alias.attribute_id, Alias.normalized_source_text)
    stmt = select(Alias).where(
        Alias.ozon_category_id == review.ozon_category_id,
        Alias.ozon_type_id == review.ozon_type_id,
        Alias.is_stale.is_(False),
        tuple_(*columns).in_([key for key, _ in expected]),
    ).order_by(*columns)
    rows = (await lock_for_write(session, stmt)).scalars()
    current = {(row.attribute_id, row.normalized_source_text): row.dictionary_value_id for row in rows}
    if any(current.get(key) != value_id for key, value_id in expected):
        raise ReviewConflict("Синоним справочника изменился. Повторите проверку")


def imported_people(item: Item, account_id: int, target: Target, raw: dict) -> dict[int, list[dict]]:
    listing = next(row for row in item.listings if row.account_id == account_id)
    if not listing.ozon_product_id or (listing.ozon_category_id, listing.ozon_type_id) != target.pair:
        return {}
    details = raw.get("attributes") or {}
    if not isinstance(details, dict) or details.get("id", listing.ozon_product_id) != listing.ozon_product_id:
        return {}
    if (details.get("description_category_id", target.pair[0]), details.get("type_id", target.pair[1])) != target.pair:
        return {}
    attrs = product_attributes(details)
    result = {}
    for aid in (105, 112, 118):
        values = attrs.get(aid)
        if not values and f"extra_attributes_json.{aid}" not in (item.field_meta_json or {}):
            values = (item.extra_attributes_json or {}).get(str(aid))
        if isinstance(values, list):
            result[aid] = [v for v in values if isinstance(v, dict) and trimmed_text(v.get("value"))]
    return result


async def resolve_item(
    factory: Factory, settings: Settings, item_id: str, account_id: int, *, recheck: int | None = None,
    publishing: bool = False,
) -> tuple[int, DictionaryReview]:
    async with factory() as session:
        item, account, target = await _context(session, item_id, account_id)
        raw = await session.scalar(select(ItemRawSnapshot.raw_ozon_payload).where(
            ItemRawSnapshot.item_id == item_id,
        )) if any(row.ozon_product_id for row in item.listings) else None
        imported = imported_people(item, account_id, target, raw or {})
        attrs = (await session.scalars(select(Attribute).where(
            Attribute.ozon_category_id == target.pair[0], Attribute.ozon_type_id == target.pair[1],
        ).order_by(Attribute.attribute_id))).all()
    if not attrs:
        raise ReviewConflict("Сначала синхронизируйте схему категории Ozon")
    if recheck is not None and not any(a.attribute_id == recheck and a.dictionary_id for a in attrs):
        raise ValueError("Нет такого справочника для этой категории и типа")
    review = DictionaryReview(account_id=account_id, ozon_category_id=target.pair[0],
                              ozon_type_id=target.pair[1], fields={}, append_missing=target.append_missing,
                              settings_hash=target.settings_hash())
    meta = dict(item.field_meta_json or {})
    remember_manual_choices(meta, item.id, meta.get("dictionaries"))
    choices = manual_fields(meta, item.id, account_id, target.pair)
    async with AsyncExitStack() as stack:
        lookup = Lookup(factory, settings, account, stack)
        for attr in attrs:
            key = str(attr.attribute_id)
            if not (attr.dictionary_id or attr.is_required or key in target.shop_required or key in target.constants):
                continue
            field = await lookup.check_field(
                target, attr, item, choices.get(key, {}), attr.attribute_id == recheck, imported.get(attr.attribute_id),
            )
            if field:
                review.fields[key] = field
    async with factory.begin() as session:
        current, _, actual = await _context(session, item_id, account_id, write=True, publishing=publishing)
        if current.version != item.version or actual != target:
            raise ReviewConflict("Карточка или настройки изменились. Повторите проверку")
        await _check_applied_aliases(session, review)
        return _save(current, review), review


async def _choice_context(
    session: AsyncSession, item_id: str, account_id: int, version: int,
    attribute_id: int, dictionary_value_id: int,
) -> tuple[Item, Target, DictionaryReview, Attribute, Cache]:
    item, _, target = await _context(session, item_id, account_id, write=True)
    saved = (item.field_meta_json or {}).get("dictionaries")
    if not saved or item.version != version:
        raise ReviewConflict("Повторите проверку для текущей версии карточки")
    review = DictionaryReview.model_validate(saved)
    if review.account_id != account_id or (review.ozon_category_id, review.ozon_type_id) != target.pair:
        raise ReviewConflict("Изменилась категория, тип или кабинет")
    if str(attribute_id) in target.constants:
        raise ValueError("Для поля задана фиксированная константа профиля")
    scope = (*target.pair, attribute_id)
    attr = await session.get(Attribute, scope)
    row = await session.get(Cache, (*scope, dictionary_value_id))
    if not attr or not attr.dictionary_id or not row:
        raise ValueError("Значение не принадлежит справочнику или полю")
    return item, target, review, attr, row


async def select_value(
    factory: Factory, item_id: str, account_id: int, version: int,
    attribute_id: int, index: int, dictionary_value_id: int,
) -> tuple[int, DictionaryReview]:
    async with factory.begin() as session:
        item, target, review, attr, row = await _choice_context(
            session, item_id, account_id, version, attribute_id, dictionary_value_id,
        )
        field = review.fields.get(str(attribute_id))
        if not field or not 0 <= index < len(field.values):
            raise ValueError("Значение не принадлежит справочнику или полю")
        inputs = sources(item, attr)
        source = field.values[index].source
        if index >= len(inputs) or inputs[index] != source:
            raise ReviewConflict("Сначала сохраните исходное значение поля и повторите проверку")
        normalized = normalize_search_text(source)
        if len(normalized) > 512:
            raise ValueError("Слишком длинное значение для синонима")
        scope = (*target.pair, attribute_id)
        await session.merge(Alias(
            ozon_category_id=scope[0], ozon_type_id=scope[1], attribute_id=attribute_id,
            normalized_source_text=normalized, dictionary_value_id=dictionary_value_id,
            resolved_text=row.value_text, is_stale=False,
        ))
        await _clear_miss(session, scope, normalized)
        field.values[index] = _matched(source, "manual", Entry(dictionary_value_id, row.value_text))
        review.append_missing = target.append_missing
        version = _save(item, review)
        if any(listing.ozon_product_id is not None for listing in item.listings):
            item.field_meta_json = {**item.field_meta_json, "has_unpublished_changes": True}
        now = utcnow()
        item.updated_at = now
        item.shift_activity_at = now
        return version, review


def _replacement_fields(
    item: Item, attr: Attribute, book_field: str | None, collection: bool, index: int, row: Cache,
) -> dict:
    aid = attr.attribute_id
    extra_key = f"extra_attributes_json.{aid}"
    raw = getattr(item.book_details, book_field, None) if book_field else (item.extra_attributes_json or {}).get(str(aid))
    value = row.value_text
    if aid in {9356, 10755}:
        fields = {extra_key: {"value": value, "dictionary_value_id": row.dictionary_value_id}}
        if book_field:
            fields[book_field] = value
        return fields
    if collection:
        entries = list(raw) if isinstance(raw, list) else ([raw] if names([raw]) else [])
        positions = [position for position, entry in enumerate(entries) if names([entry])]
        if index < len(positions):
            entries[positions[index]] = value
        else:
            entries.append(value)
        return {book_field or extra_key: entries}
    return {book_field or extra_key: value}


async def replace_value(
    factory: Factory, item_id: str, account_id: int, version: int,
    attribute_id: int, index: int, dictionary_value_id: int,
) -> None:
    async with factory.begin() as session:
        item, target, _, attr, row = await _choice_context(
            session, item_id, account_id, version, attribute_id, dictionary_value_id,
        )
        inputs = sources(item, attr)
        book_field = BOOK_ATTRIBUTES.get(attribute_id) if item.category_code in {"BK", "MG"} else None
        collection = book_field in PERSON_FIELDS if book_field else attr.is_collection
        if not (0 <= index <= len(inputs)) or (index > 0 and not collection):
            raise ValueError("Недопустимая позиция значения")
        if index == len(inputs) and attr.max_value_count and index >= attr.max_value_count:
            raise ValueError("Достигнут предел числа значений")
        if collection and index == len(inputs) and row.value_text in inputs:
            return
        await patch_item(
            session, item_id, base_version=version, expected_account_id=account_id,
            dirty_fields=_replacement_fields(item, attr, book_field, collection, index, row), commit=False,
        )
        meta = dict(item.field_meta_json)
        store_selected_value(meta, item.id, account_id, target.pair, attribute_id, index, row.value_text, dictionary_value_id)
        item.field_meta_json = meta
