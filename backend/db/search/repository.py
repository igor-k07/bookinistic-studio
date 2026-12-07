"""SQLite FTS5 DDL helpers and dialect-agnostic `SearchRepository` (Exact -> FTS -> Fuzzy)."""

from __future__ import annotations

import asyncio
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy import Connection, Select, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.db.models import (
    BookDetails,
    Item,
    ItemIsbn,
    OzonListing,
    SkuHistory,
)
from backend.db.search.fuzzy import (
    _score_fuzzy_candidates_sync,
    get_heavy_cpu_semaphore,
)
from backend.db.search.text import (
    build_fts5_match_query,
    build_postgres_tsquery,
    clean_isbn_query,
    compose_item_search_text,
    extract_search_tokens,
    normalize_search_text,
)
from backend.db.session import is_postgresql, is_sqlite

SearchTier = Literal["exact", "fts", "fuzzy"]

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
            return [(str(row[0]), float(-row[1])) for row in rows]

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
