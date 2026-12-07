"""Pure text normalization, tokenization, ISBN cleaning, and query builders for search.

Zero database I/O: handles Unicode `NFC` + Cyrillic `ё -> е` normalization,
safe SQLite FTS5 `MATCH` expressions, PostgreSQL `'simple'` `tsquery` strings,
and deterministic composition of `items.search_text`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from backend.db.models import (
    BookDetails,
    Item,
    ItemIsbn,
    OzonListing,
    SkuHistory,
)

_WORD_TOKEN_RE = re.compile(r"[\w]+", flags=re.UNICODE)
_ISBN_PREFIX_RE = re.compile(r"^isbn[\s:\-]*", flags=re.IGNORECASE)
_ISBN_STRIP_RE = re.compile(r"[\s\-\u2010-\u2015]+")
_ISBN_CANDIDATE_RE = re.compile(r"^[0-9]{9}[0-9X]$|^[0-9]{13}$")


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
