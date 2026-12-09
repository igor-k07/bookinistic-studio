"""Edition-specific bibliographic sources. Providers return names and facts only."""

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.book_year import normalize_book_year
from backend.db.models import BookDetails, Item, ItemIsbn
from backend.services.isbn import isbn_forms

PERSON_FIELDS = {"authors_json", "translators_json", "illustrators_json"}
BOOK_FIELDS = PERSON_FIELDS | {
    "publisher", "year", "pages", "print_run", "binding", "series", "language", "genre", "age_restriction",
}


def names(values: object, key: str = "value") -> list[str]:
    result = []
    for entry in values if isinstance(values, list) else []:
        name = entry.get(key) if isinstance(entry, dict) else entry
        if isinstance(name, str) and name.strip():
            result.append(name.strip())
    return result


def book_facts(item: Item) -> dict[str, Any]:
    facts = {"base_title": item.base_title or item.title}
    if book := item.book_details:
        for field_name in sorted(BOOK_FIELDS):
            value = getattr(book, field_name)
            if field_name == "year":
                value = normalize_book_year(value)
            if field_name in PERSON_FIELDS:
                value = names(value)
            facts[field_name] = value
    return {k: v for k, v in facts.items() if v not in (None, "", [])}


@dataclass
class Reference:
    source: str
    fields: dict[str, Any]
    description: str | None = None
    local_item_id: str | None = None
    banner: str | None = None


@dataclass
class Lookup:
    references: list[Reference] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_json(self) -> list[dict]:
        return [asdict(reference) for reference in self.references]


async def local_lookup(session: AsyncSession, item_id: str, forms: tuple[str, ...]) -> list[Reference]:
    query = select(Item).where(
        Item.id != item_id, Item.deleted_at.is_(None),
        or_(Item.isbns.any(ItemIsbn.isbn_clean.in_(forms)),
            Item.book_details.has(BookDetails.isbn_clean.in_(forms))),
    ).options(selectinload(Item.book_details), selectinload(Item.listings)).order_by(Item.updated_at.desc(), Item.id)
    result = []
    for item in await session.scalars(query):
        statuses = {listing.ozon_status for listing in item.listings}
        banner = "Найдено в базе"
        if "active" in statuses:
            banner = "Найдено в активных"
        elif "archived" in statuses:
            banner = "Найдено в архиве"
        result.append(Reference("local", book_facts(item), item.annotation_plot, item.id, banner))
    return result


def _reference(source: str, title, authors, publisher, date, pages, description=None, language=None):
    year = re.search(r"\b[0-9]{4}\b", date) if isinstance(date, str) else None
    fields = {
        "base_title": title, "authors_json": authors, "publisher": publisher,
        "year": normalize_book_year(int(year[0])) if year else None,
        "pages": pages if type(pages) is int and 0 < pages <= 2**31 - 1 else None,
        "language": language,
    }
    for key in ("base_title", "publisher", "language"):
        value = fields[key]
        fields[key] = value.strip() if isinstance(value, str) else None
    return Reference(source, {k: v for k, v in fields.items() if v not in (None, "", [])},
                     description if isinstance(description, str) else None)


type Provider = Callable[[httpx.AsyncClient, str], Awaitable[Reference | None]]


async def google_books(http: httpx.AsyncClient, isbn: str) -> Reference | None:
    response = await http.get("https://www.googleapis.com/books/v1/volumes", params={"q": f"isbn:{isbn}"})
    response.raise_for_status()
    for volume in response.json().get("items", []):
        info = volume["volumeInfo"]
        if not any(row.get("identifier") in isbn_forms(isbn) for row in info.get("industryIdentifiers", [])):
            continue
        return _reference("Google Books", info.get("title"), names(info.get("authors")), info.get("publisher"),
                          info.get("publishedDate"), info.get("pageCount"), info.get("description"), info.get("language"))
    return None


async def open_library(http: httpx.AsyncClient, isbn: str) -> Reference | None:
    key = f"ISBN:{isbn}"
    response = await http.get("https://openlibrary.org/api/books", params={"bibkeys": key, "format": "json", "jscmd": "data"})
    response.raise_for_status()
    if not (info := response.json().get(key)):
        return None
    publishers = names(info.get("publishers"), "name")
    return _reference("OpenLibrary", info.get("title"), names(info.get("authors"), "name"),
                      ", ".join(publishers), info.get("publish_date"), info.get("number_of_pages"), info.get("notes"))


async def external_lookup(isbn: str, providers: Sequence[Provider] = (google_books, open_library),
                          *, google_api_key: str = "") -> Lookup:
    async with httpx.AsyncClient(timeout=3.5) as http:
        # Attach the optional Google credential exclusively to Google Books requests.
        async def authenticate(request: httpx.Request) -> None:
            if google_api_key and request.url.host == "www.googleapis.com":
                request.headers["X-Goog-Api-Key"] = google_api_key
        http.event_hooks["request"].append(authenticate)

        async def fetch(provider: Provider):
            try:
                async with asyncio.timeout(4):
                    return await provider(http, isbn)
            except (TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
                return f"Источник ISBN недоступен: {provider.__name__}"

        results = await asyncio.gather(*(fetch(provider) for provider in providers))
    return Lookup([r for r in results if isinstance(r, Reference)], [r for r in results if isinstance(r, str)])
