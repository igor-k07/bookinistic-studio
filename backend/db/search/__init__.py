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

from backend.db.search.fuzzy import get_heavy_cpu_semaphore
from backend.db.search.repository import (
    SQLITE_FTS_CREATE_TABLE_SQL,
    SQLITE_FTS_DROP_SQL_STATEMENTS,
    SQLITE_FTS_TRIGGER_AD_SQL,
    SQLITE_FTS_TRIGGER_AI_SQL,
    SQLITE_FTS_TRIGGER_AU_SQL,
    SearchMatch,
    SearchRepository,
    SearchTier,
    ensure_sqlite_fts5_schema,
)
from backend.db.search.text import (
    build_fts5_match_query,
    build_postgres_tsquery,
    clean_isbn_query,
    compose_item_search_text,
    extract_search_tokens,
    normalize_search_text,
)

__all__ = [
    "SQLITE_FTS_CREATE_TABLE_SQL",
    "SQLITE_FTS_DROP_SQL_STATEMENTS",
    "SQLITE_FTS_TRIGGER_AD_SQL",
    "SQLITE_FTS_TRIGGER_AI_SQL",
    "SQLITE_FTS_TRIGGER_AU_SQL",
    "SearchMatch",
    "SearchRepository",
    "SearchTier",
    "build_fts5_match_query",
    "build_postgres_tsquery",
    "clean_isbn_query",
    "compose_item_search_text",
    "ensure_sqlite_fts5_schema",
    "extract_search_tokens",
    "get_heavy_cpu_semaphore",
    "normalize_search_text",
]
