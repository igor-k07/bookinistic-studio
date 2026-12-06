"""Portable full-text & multi-tier search repository (`items_fts` FTS5 -> PostgreSQL tsvector).

Implements ARCHITECTURE.md §3.2 #2 & #13 and AGENTS.md invariants #8, #9, #11:
- Normalizes Cyrillic `ё -> е`, Unicode `NFC` (handling macOS `NFD` decomposed `е\\u0308` / `и\\u0306`
  while preserving `й` distinct from `и`), and lowercase whitespace-collapsed tokens.
- Isolates SQLite FTS5 (`items_fts` + `bm25`) behind `SearchRepository` with a clean
  PostgreSQL `to_tsvector('simple', ...)` backend branch.
- Search priority:
    1. Exact match: `item_isbns.isbn_clean` / `book_details.isbn_clean` /
       `ozon_listings.offer_id` (`pending_offer_id`) / `sku_history.old_offer_id` (`new_offer_id`)
    2. Full-text search (`items_fts` on SQLite / `tsvector` on PostgreSQL): words in any order + prefix
    3. Typo-tolerant fallback: `RapidFuzz` executed off the FastAPI event loop via
       `asyncio.to_thread` under the unified `MEDIA_MAX_CONCURRENT_JOBS` CPU semaphore.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
import weakref
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import sqlalchemy as sa
from rapidfuzz import fuzz
from sqlalchemy import Connection, Select, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.config import get_settings
from backend.db.models import (
    BookDetails,
    Item,
    ItemIsbn,
    OzonListing,
    SkuHistory,
)
from backend.db.session import is_postgresql, is_sqlite

SearchTier = Literal["exact", "fts", "fuzzy"]

_WORD_TOKEN_RE = re.compile(r"[\w]+", flags=re.UNICODE)
_ISBN_PREFIX_RE = re.compile(r"^isbn[\s:\-]*", flags=re.IGNORECASE)
_ISBN_STRIP_RE = re.compile(r"[\s\-\u2010-\u2015]+")
_ISBN_CANDIDATE_RE = re.compile(r"^[0-9]{9}[0-9X]$|^[0-9]{13}$")

_LOOP_CPU_SEMAPHORES: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    tuple[int, asyncio.Semaphore],
] = weakref.WeakKeyDictionary()

# SQLite FTS5 DDL statements shared between Alembic migration 0002 and test helpers.
# Notice `item_id` is indexed so updates/deletes locate rows in O(log N) via inverted index
# (`items_fts MATCH 'item_id : "..."'`) without relying on volatile SQLite rowids across VACUUM INTO.
SQLITE_FTS_CREATE_TABLE_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    item_id,
    search_text,
    tokenize='unicode61'
)
""".strip()

SQLITE_FTS_TRIGGER_AI_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_items_fts_ai
AFTER INSERT ON items
BEGIN
    INSERT INTO items_fts (item_id, search_text)
    VALUES (NEW.id, COALESCE(NEW.search_text, ''));
END
""".strip()

SQLITE_FTS_TRIGGER_AU_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_items_fts_au
AFTER UPDATE OF id, search_text ON items
BEGIN
    DELETE FROM items_fts
    WHERE rowid IN (
        SELECT rowid FROM items_fts
        WHERE items_fts MATCH 'item_id : "' || replace(OLD.id, '"', '""') || '"'
          AND item_id = OLD.id
    );
    INSERT INTO items_fts (item_id, search_text)
    VALUES (NEW.id, COALESCE(NEW.search_text, ''));
END
""".strip()

SQLITE_FTS_TRIGGER_AD_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_items_fts_ad
AFTER DELETE ON items
BEGIN
    DELETE FROM items_fts
    WHERE rowid IN (
        SELECT rowid FROM items_fts
        WHERE items_fts MATCH 'item_id : "' || replace(OLD.id, '"', '""') || '"'
          AND item_id = OLD.id
    );
END
""".strip()

SQLITE_FTS_DROP_SQL_STATEMENTS: tuple[str, ...] = (
    "DROP TRIGGER IF EXISTS trg_items_fts_ad",
    "DROP TRIGGER IF EXISTS trg_items_fts_au",
    "DROP TRIGGER IF EXISTS trg_items_fts_ai",
    "DROP TABLE IF EXISTS items_fts",
)


def get_heavy_cpu_semaphore(max_concurrency: int | None = None) -> asyncio.Semaphore:
    """Return per-event-loop semaphore enforcing `MEDIA_MAX_CONCURRENT_JOBS` (AGENTS.md #9)."""
    limit = max(1, max_concurrency or get_settings().media_max_concurrent_jobs)
    loop = asyncio.get_running_loop()
    cached = _LOOP_CPU_SEMAPHORES.get(loop)
    if cached is not None and cached[0] == limit:
        return cached[1]
    sem = asyncio.Semaphore(limit)
    _LOOP_CPU_SEMAPHORES[loop] = (limit, sem)
    return sem


def normalize_search_text(text: str | None) -> str:
    """Normalize text for storage in `items.search_text` and search queries.

    1. Converts Unicode to precomposed `NFC` (so macOS `NFD` `'е\\u0308'` -> `'ё'`
       and `'и\\u0306'` -> `'й'`).
    2. Lowercases and maps `'ё' -> 'е'` while preserving `'й'` distinct from `'и'`.
    3. Collapses consecutive whitespace into single spaces.
    """
    if not text:
        return ""
    composed = unicodedata.normalize("NFC", text)
    lowered = composed.lower().replace("ё", "е")
    return " ".join(lowered.split())


def extract_search_tokens(text: str | None) -> list[str]:
    """Extract normalized alphanumeric Unicode word tokens (`ё->е`, punctuation stripped)."""
    normalized = normalize_search_text(text)
    if not normalized:
        return []
    return _WORD_TOKEN_RE.findall(normalized)


def clean_isbn_query(raw: str | None) -> str | None:
    """Return canonical uppercase stripped ISBN-10/ISBN-13 if `raw` resembles an ISBN, else None."""
    if not raw:
        return None
    stripped = _ISBN_PREFIX_RE.sub("", raw.strip())
    compact = _ISBN_STRIP_RE.sub("", stripped).upper()
    if _ISBN_CANDIDATE_RE.match(compact):
        return compact
    return None


def build_fts5_match_query(query: str | None) -> str | None:
    """Build safe SQLite FTS5 `MATCH` expression scoped strictly to `search_text`.

    Every word token is double-quoted with a prefix wildcard (`"token"*`), preventing
    syntax injection from hyphens (`978-5-...`), parentheses `(дефект)`, quotes, colons,
    or reserved FTS5 operators (`AND`, `OR`, `NOT`, `NEAR`).
    """
    tokens = extract_search_tokens(query)
    if not tokens:
        return None
    quoted_terms = [f'"{tok.replace(chr(34), chr(34) * 2)}"*' for tok in tokens]
    return f"search_text : ({' '.join(quoted_terms)})"


def build_postgres_tsquery(query: str | None) -> str | None:
    """Build safe PostgreSQL `'simple'` prefix `tsquery` string (`tok1:* & tok2:*`)."""
    tokens = extract_search_tokens(query)
    if not tokens:
        return None
    return " & ".join(f"{tok}:*" for tok in tokens)


def _flatten_searchable_values(value: Any, out: list[str]) -> None:
    """Recursively extract human-searchable strings and numbers from JSON structures."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            out.append(stripped)
        return
    if isinstance(value, (int, float)):
        out.append(str(value))
        return
    if isinstance(value, Mapping):
        for k, sub in value.items():
            # Skip internal numeric dictionary IDs while indexing human text fields
            if k in {"dictionary_value_id", "id"} and isinstance(sub, int):
                continue
            _flatten_searchable_values(sub, out)
        return
    if isinstance(value, (list, tuple, set)):
        for elem in value:
            _flatten_searchable_values(elem, out)


def compose_item_search_text(
    item: Item,
    *,
    book_details: BookDetails | None = None,
    isbns: Iterable[ItemIsbn] = (),
    listings: Iterable[OzonListing] = (),
    sku_history_entries: Iterable[SkuHistory] = (),
) -> str:
    """Compose deterministic normalized `search_text` (`ё->е`) across an Item and its relations."""
    parts: list[str] = []

    for text_val in (
        item.title,
        item.base_title,
        item.annotation_plot,
        item.defect_notes,
        item.hall_external_id,
    ):
        if text_val:
            parts.append(text_val)

    if item.defect_chips_json:
        _flatten_searchable_values(item.defect_chips_json, parts)

    if book_details is not None:
        _flatten_searchable_values(book_details.authors_json, parts)
        for bd_val in (
            book_details.publisher,
            str(book_details.year) if book_details.year is not None else None,
            book_details.isbn_clean,
            book_details.isbn_formatted,
            book_details.series,
            book_details.binding,
            book_details.language,
            book_details.genre,
            book_details.age_restriction,
        ):
            if bd_val:
                parts.append(bd_val)
        _flatten_searchable_values(book_details.translators_json, parts)
        _flatten_searchable_values(book_details.illustrators_json, parts)

    for isbn_entry in isbns:
        if isbn_entry.isbn_clean:
            parts.append(isbn_entry.isbn_clean)
        if isbn_entry.isbn_formatted:
            parts.append(isbn_entry.isbn_formatted)

    for listing in listings:
        if listing.offer_id:
            parts.append(listing.offer_id)
        if listing.pending_offer_id:
            parts.append(listing.pending_offer_id)
        if listing.ozon_product_id is not None:
            parts.append(str(listing.ozon_product_id))

    for hist in sku_history_entries:
        if hist.old_offer_id:
            parts.append(hist.old_offer_id)
        if hist.new_offer_id:
            parts.append(hist.new_offer_id)

    if item.extra_attributes_json:
        _flatten_searchable_values(item.extra_attributes_json, parts)

    # Deduplicate normalized segments while preserving first-appearance order
    seen: set[str] = set()
    unique_segments: list[str] = []
    for raw_part in parts:
        norm = normalize_search_text(raw_part)
        if norm and norm not in seen:
            seen.add(norm)
            unique_segments.append(norm)

    return " ".join(unique_segments)


def ensure_sqlite_fts5_schema(sync_conn: Connection) -> None:
    """Create `items_fts` virtual table, triggers, and backfill if missing on SQLite."""
    if sync_conn.dialect.name != "sqlite":
        return

    exists_row = sync_conn.execute(
        sa.text(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'items_fts'"
        )
    ).first()
    already_existed = exists_row is not None

    sync_conn.exec_driver_sql(SQLITE_FTS_CREATE_TABLE_SQL)
    sync_conn.exec_driver_sql(SQLITE_FTS_TRIGGER_AI_SQL)
    sync_conn.exec_driver_sql(SQLITE_FTS_TRIGGER_AU_SQL)
    sync_conn.exec_driver_sql(SQLITE_FTS_TRIGGER_AD_SQL)

    if not already_existed:
        sync_conn.exec_driver_sql(
            "INSERT INTO items_fts (item_id, search_text) "
            "SELECT id, COALESCE(search_text, '') FROM items"
        )


def _score_fuzzy_candidates_sync(
    normalized_query: str,
    query_tokens: Sequence[str],
    candidates: Sequence[tuple[str, str, str]],
    threshold: float,
    limit: int,
) -> list[tuple[str, float]]:
    """CPU-bound RapidFuzz typo scorer executed outside the event loop via `asyncio.to_thread`."""
    scored: list[tuple[str, float]] = []
    for item_id, search_text, norm_title in candidates:
        haystack = search_text or norm_title
        if not haystack:
            continue

        haystack_tokens = _WORD_TOKEN_RE.findall(haystack)
        if query_tokens and haystack_tokens:
            # Every query token must fuzzy-match at least one word in the item (prevents unrelated partial hits)
            per_token_best: list[float] = []
            for q_tok in query_tokens:
                best_tok_score = max(
                    fuzz.ratio(q_tok, h_tok) for h_tok in haystack_tokens
                )
                if len(q_tok) >= 4:
                    prefix_scores = [
                        fuzz.ratio(q_tok, h_tok[: len(q_tok) + 1])
                        for h_tok in haystack_tokens
                        if len(h_tok) >= len(q_tok)
                    ]
                    if prefix_scores:
                        best_tok_score = max(best_tok_score, max(prefix_scores))
                per_token_best.append(best_tok_score)
            token_avg = sum(per_token_best) / len(per_token_best)
            token_min = min(per_token_best)
        else:
            token_avg = 0.0
            token_min = 0.0

        wratio_title = fuzz.WRatio(normalized_query, norm_title) if norm_title else 0.0
        best_score = max(token_avg, wratio_title * 0.95)

        if token_min >= threshold - 10.0 and best_score >= threshold:
            scored.append((item_id, float(best_score)))

    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:limit]


@dataclass(slots=True, frozen=True)
class SearchMatch:
    """Single ranked search hit returned by `SearchRepository`."""

    item_id: str
    item: Item
    match_tier: SearchTier
    score: float


class SearchRepository:
    """Dialect-agnostic search interface isolating SQLite FTS5 (`items_fts`) from business code."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        fuzzy_candidate_cap: int = 2000,
    ) -> None:
        self._session = session
        self._fuzzy_candidate_cap = fuzzy_candidate_cap

    async def ensure_index(self) -> None:
        """Ensure underlying FTS index exists (idempotent helper for non-Alembic test setups)."""
        if not is_sqlite(self._session):
            return
        conn = await self._session.connection()
        await conn.run_sync(ensure_sqlite_fts5_schema)

    async def rebuild_index(self) -> int:
        """Recompute normalized `search_text` across all items and rebuild `items_fts`."""
        stmt = select(Item).options(
            selectinload(Item.book_details),
            selectinload(Item.isbns),
            selectinload(Item.listings),
        )
        items = list((await self._session.scalars(stmt)).all())
        if not items:
            if is_sqlite(self._session):
                await self.ensure_index()
                await self._session.execute(sa.text("DELETE FROM items_fts"))
            return 0

        item_ids = [it.id for it in items]
        hist_rows = list(
            (
                await self._session.scalars(
                    select(SkuHistory).where(SkuHistory.item_id.in_(item_ids))
                )
            ).all()
        )
        hist_by_item: dict[str, list[SkuHistory]] = {}
        for h in hist_rows:
            if h.item_id is not None:
                hist_by_item.setdefault(h.item_id, []).append(h)

        for it in items:
            it.search_text = compose_item_search_text(
                it,
                book_details=it.book_details,
                isbns=it.isbns,
                listings=it.listings,
                sku_history_entries=hist_by_item.get(it.id, ()),
            )

        await self._session.flush()

        if is_sqlite(self._session):
            await self.ensure_index()
            await self._session.execute(sa.text("DELETE FROM items_fts"))
            await self._session.execute(
                sa.text(
                    "INSERT INTO items_fts (item_id, search_text) "
                    "SELECT id, COALESCE(search_text, '') FROM items"
                )
            )
        return len(items)

    def _apply_scope_filters(
        self,
        stmt: Select[Any],
        *,
        account_id: int | None,
        only_archived: bool,
        include_deleted: bool,
        only_deleted: bool,
    ) -> Select[Any]:
        """Apply soft-delete, active Ozon account, and archive-only filters consistently."""
        if only_deleted:
            stmt = stmt.where(Item.deleted_at.is_not(None))
        elif not include_deleted:
            stmt = stmt.where(Item.deleted_at.is_(None))

        if account_id is not None:
            stmt = stmt.where(
                exists(
                    select(1).where(
                        OzonListing.item_id == Item.id,
                        OzonListing.account_id == account_id,
                    )
                )
            )

        if only_archived:
            archived_listing_cond = exists(
                select(1).where(
                    OzonListing.item_id == Item.id,
                    OzonListing.ozon_status == "archived",
                    *(
                        [OzonListing.account_id == account_id]
                        if account_id is not None
                        else []
                    ),
                )
            )
            stmt = stmt.where(
                or_(Item.workflow_status == "archived", archived_listing_cond)
            )

        return stmt

    async def _load_items_by_ids(self, ordered_ids: Sequence[str]) -> dict[str, Item]:
        if not ordered_ids:
            return {}
        stmt = (
            select(Item)
            .where(Item.id.in_(ordered_ids))
            .options(
                selectinload(Item.book_details),
                selectinload(Item.isbns),
                selectinload(Item.listings),
            )
        )
        rows = (await self._session.scalars(stmt)).all()
        return {it.id: it for it in rows}

    async def _search_tier1_exact(
        self,
        raw_query: str,
        *,
        account_id: int | None,
        only_archived: bool,
        include_deleted: bool,
        only_deleted: bool,
        limit: int,
    ) -> list[str]:
        """Tier 1: Exact match on `item_isbns.isbn_clean`, `book_details.isbn_clean`, `offer_id`, `sku_history`."""
        trimmed = unicodedata.normalize("NFC", raw_query).strip()
        if not trimmed:
            return []

        lowered_offer = trimmed.lower()
        isbn_candidate = clean_isbn_query(trimmed)

        exact_conditions: list[Any] = []

        if isbn_candidate is not None:
            exact_conditions.append(
                exists(
                    select(1).where(
                        ItemIsbn.item_id == Item.id,
                        func.upper(ItemIsbn.isbn_clean) == isbn_candidate,
                    )
                )
            )
            exact_conditions.append(
                exists(
                    select(1).where(
                        BookDetails.item_id == Item.id,
                        func.upper(BookDetails.isbn_clean) == isbn_candidate,
                    )
                )
            )

        listing_account_clause = (
            [OzonListing.account_id == account_id] if account_id is not None else []
        )
        exact_conditions.append(
            exists(
                select(1).where(
                    OzonListing.item_id == Item.id,
                    or_(
                        func.lower(OzonListing.offer_id) == lowered_offer,
                        func.lower(OzonListing.pending_offer_id) == lowered_offer,
                    ),
                    *listing_account_clause,
                )
            )
        )

        history_account_clause = (
            [SkuHistory.account_id == account_id] if account_id is not None else []
        )
        exact_conditions.append(
            exists(
                select(1).where(
                    SkuHistory.item_id == Item.id,
                    or_(
                        func.lower(SkuHistory.old_offer_id) == lowered_offer,
                        func.lower(SkuHistory.new_offer_id) == lowered_offer,
                    ),
                    *history_account_clause,
                )
            )
        )

        stmt = select(Item.id).where(or_(*exact_conditions))
        stmt = self._apply_scope_filters(
            stmt,
            account_id=account_id,
            only_archived=only_archived,
            include_deleted=include_deleted,
            only_deleted=only_deleted,
        )
        stmt = stmt.order_by(Item.updated_at.desc(), Item.id.asc()).limit(limit)
        return list((await self._session.scalars(stmt)).all())

    async def _search_tier2_fts(
        self,
        raw_query: str,
        *,
        exclude_ids: set[str],
        account_id: int | None,
        only_archived: bool,
        include_deleted: bool,
        only_deleted: bool,
        limit: int,
    ) -> list[tuple[str, float]]:
        """Tier 2: Normalized (`ё->е`) word-order-independent full-text search."""
        if limit <= 0:
            return []

        if is_sqlite(self._session):
            fts_match = build_fts5_match_query(raw_query)
            if fts_match is None:
                return []

            items_fts = sa.table(
                "items_fts",
                sa.column("item_id", sa.String),
                sa.column("search_text", sa.Text),
            )
            bm25_col = sa.literal_column("bm25(items_fts)")
            stmt = (
                select(Item.id, bm25_col.label("rank"))
                .select_from(
                    items_fts.join(Item, items_fts.c.item_id == Item.id)
                )
                .where(sa.literal_column("items_fts").op("MATCH")(fts_match))
            )
            if exclude_ids:
                stmt = stmt.where(Item.id.not_in(exclude_ids))
            stmt = self._apply_scope_filters(
                stmt,
                account_id=account_id,
                only_archived=only_archived,
                include_deleted=include_deleted,
                only_deleted=only_deleted,
            )
            stmt = stmt.order_by(bm25_col.asc(), Item.updated_at.desc()).limit(limit)
            rows = (await self._session.execute(stmt)).all()
            # Convert SQLite negative bm25 (more negative = better) into positive score
            return [( str(row[0]), float(-row[1]) ) for row in rows]

        if is_postgresql(self._session):
            pg_tsq = build_postgres_tsquery(raw_query)
            if pg_tsq is None:
                return []
            tsvec = func.to_tsvector("simple", Item.search_text)
            tsquery = func.to_tsquery("simple", pg_tsq)
            rank_expr = func.ts_rank_cd(tsvec, tsquery)
            stmt = select(Item.id, rank_expr.label("rank")).where(
                tsvec.op("@@")(tsquery)
            )
            if exclude_ids:
                stmt = stmt.where(Item.id.not_in(exclude_ids))
            stmt = self._apply_scope_filters(
                stmt,
                account_id=account_id,
                only_archived=only_archived,
                include_deleted=include_deleted,
                only_deleted=only_deleted,
            )
            stmt = stmt.order_by(rank_expr.desc(), Item.updated_at.desc()).limit(limit)
            rows = (await self._session.execute(stmt)).all()
            return [(str(row[0]), float(row[1])) for row in rows]

        # Generic ORM fallback for any other SQL dialect
        tokens = extract_search_tokens(raw_query)
        if not tokens:
            return []
        stmt = select(Item.id).where(
            *[Item.search_text.contains(tok) for tok in tokens]
        )
        if exclude_ids:
            stmt = stmt.where(Item.id.not_in(exclude_ids))
        stmt = self._apply_scope_filters(
            stmt,
            account_id=account_id,
            only_archived=only_archived,
            include_deleted=include_deleted,
            only_deleted=only_deleted,
        )
        stmt = stmt.order_by(Item.updated_at.desc()).limit(limit)
        ids = (await self._session.scalars(stmt)).all()
        return [(str(item_id), 1.0) for item_id in ids]

    async def _search_tier3_fuzzy(
        self,
        raw_query: str,
        *,
        exclude_ids: set[str],
        account_id: int | None,
        only_archived: bool,
        include_deleted: bool,
        only_deleted: bool,
        threshold: float,
        limit: int,
    ) -> list[tuple[str, float]]:
        """Tier 3: Off-loop `RapidFuzz` typo fallback (`asyncio.to_thread` + CPU semaphore)."""
        normalized_query = normalize_search_text(raw_query)
        query_tokens = extract_search_tokens(normalized_query)
        if not query_tokens or limit <= 0:
            return []

        stmt = select(Item.id, Item.search_text, Item.title)
        if exclude_ids:
            stmt = stmt.where(Item.id.not_in(exclude_ids))
        stmt = self._apply_scope_filters(
            stmt,
            account_id=account_id,
            only_archived=only_archived,
            include_deleted=include_deleted,
            only_deleted=only_deleted,
        )
        stmt = stmt.order_by(Item.updated_at.desc()).limit(self._fuzzy_candidate_cap)
        raw_rows = (await self._session.execute(stmt)).all()
        if not raw_rows:
            return []

        candidates: list[tuple[str, str, str]] = [
            (
                str(r[0]),
                r[1] or "",
                normalize_search_text(r[2]),
            )
            for r in raw_rows
        ]

        sem = get_heavy_cpu_semaphore()
        async with sem:
            return await asyncio.to_thread(
                _score_fuzzy_candidates_sync,
                normalized_query,
                query_tokens,
                candidates,
                threshold,
                limit,
            )

    async def search(
        self,
        query: str,
        *,
        account_id: int | None = None,
        only_archived: bool = False,
        include_deleted: bool = False,
        only_deleted: bool = False,
        limit: int = 50,
        fuzzy_threshold: float = 75.0,
        enable_fuzzy: bool = True,
    ) -> list[SearchMatch]:
        """Search items across Exact -> FTS5 (`ё->е`) -> RapidFuzz fallback."""
        if limit <= 0 or not query or not query.strip():
            return []

        seen_ids: set[str] = set()
        tier_hits: list[tuple[str, SearchTier, float]] = []

        # Tier 1: Exact ISBN / offer_id / sku_history
        exact_ids = await self._search_tier1_exact(
            query,
            account_id=account_id,
            only_archived=only_archived,
            include_deleted=include_deleted,
            only_deleted=only_deleted,
            limit=limit,
        )
        for item_id in exact_ids:
            seen_ids.add(item_id)
            tier_hits.append((item_id, "exact", 1000.0))

        # Tier 2: Full-text search (`items_fts` on SQLite / `tsvector` on PostgreSQL)
        remaining = limit - len(tier_hits)
        if remaining > 0:
            fts_hits = await self._search_tier2_fts(
                query,
                exclude_ids=seen_ids,
                account_id=account_id,
                only_archived=only_archived,
                include_deleted=include_deleted,
                only_deleted=only_deleted,
                limit=remaining,
            )
            for item_id, rank_score in fts_hits:
                seen_ids.add(item_id)
                tier_hits.append((item_id, "fts", rank_score))

        # Tier 3: Fallback RapidFuzz pass when Exact + FTS returned 0 matches (typos)
        if enable_fuzzy and not tier_hits:
            fuzzy_hits = await self._search_tier3_fuzzy(
                query,
                exclude_ids=seen_ids,
                account_id=account_id,
                only_archived=only_archived,
                include_deleted=include_deleted,
                only_deleted=only_deleted,
                threshold=fuzzy_threshold,
                limit=limit,
            )
            for item_id, fscore in fuzzy_hits:
                seen_ids.add(item_id)
                tier_hits.append((item_id, "fuzzy", fscore))

        if not tier_hits:
            return []

        items_map = await self._load_items_by_ids([hid for hid, _, _ in tier_hits])
        return [
            SearchMatch(
                item_id=item_id,
                item=items_map[item_id],
                match_tier=tier,
                score=score,
            )
            for item_id, tier, score in tier_hits
            if item_id in items_map
        ]
