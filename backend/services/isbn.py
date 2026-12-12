"""ISBN identities and barcode evidence attached to individual uploaded photos."""

from collections.abc import Iterable

import zxingcpp
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import BookDetails, Item, ItemIsbn, ItemPhoto, SkuHistory
from backend.db.search import clean_isbn_query, compose_item_search_text
from backend.services.templates import invalidate_dictionaries


def book_code(raw: str | None) -> str | None:
    code = clean_isbn_query(raw)
    return code if code and (len(code) == 10 or code.startswith(("978", "979"))) else None


def _check13(body: str) -> str:
    return str(-sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(body)) % 10)


def _check10(body: str) -> str:
    digit = -sum(int(d) * (10 - i) for i, d in enumerate(body)) % 11
    return "X" if digit == 10 else str(digit)


def isbn_forms(raw: str | None) -> tuple[str, ...]:
    """Valid ISBN-13 first, followed by its ISBN-10 equivalent when one exists."""
    code = book_code(raw)
    if not code:
        return ()
    if len(code) == 10:
        if _check10(code[:9]) != code[-1]:
            return ()
        body = "978" + code[:9]
        return body + _check13(body), code
    if _check13(code[:12]) != code[-1]:
        return ()
    if code.startswith("979"):
        return (code,)
    body = code[3:12]
    return code, body + _check10(body)


def isbn_identity(code: str) -> str:
    forms = isbn_forms(code)
    return forms[0] if forms else code


def checksum_warning(code: str) -> str:
    return f"ISBN {code}: неверная контрольная цифра"


def read_book_barcodes(image: Image.Image) -> list[str]:
    codes = set()
    for barcode in zxingcpp.read_barcodes(image, return_errors=True):
        code = book_code(barcode.text)
        if code and len(code) == 13 and (barcode.valid or not isbn_forms(code)):
            codes.add(code)
    return sorted(codes, key=lambda code: (not isbn_forms(code), code))


def photo_barcode_codes(photos: Iterable[ItemPhoto]) -> dict[str, str]:
    """Return the codes still evidenced by local photos, keyed by ISBN identity."""
    return {
        isbn_identity(code): code
        for photo in sorted(photos, key=lambda photo: (photo.sort_order, photo.id))
        if photo.local_path
        for code in photo.barcode_isbns_json or []
    }


def reconcile_barcode_isbns(
    session: AsyncSession, item: Item, codes: dict[str, str],
) -> None:
    """Keep the existing selection when a local barcode corroborates OCR."""
    locks = set(item.manual_locks_json or [])
    book = item.book_details
    removed_primary = False
    known = set()
    for entry in list(item.isbns):
        identity = isbn_identity(entry.isbn_clean)
        if identity in codes and entry.source == "ocr":
            entry.source = "barcode"
        elif identity not in codes and entry.source == "barcode":
            if entry.is_primary and {"isbn_clean", "isbn_formatted"} & locks:
                entry.source = "manual"
            else:
                removed_primary |= entry.is_primary
                item.isbns.remove(entry)
                continue
        known.add(identity)
    for identity, code in codes.items():
        if identity not in known:
            item.isbns.append(ItemIsbn(isbn_clean=code, isbn_formatted=code, source="barcode", is_primary=False))
    if not any(row.is_primary for row in item.isbns) and not {"isbn_clean", "isbn_formatted"} & locks:
        if removed_primary or not book or not book.isbn_clean:
            primary = next(iter(sorted(item.isbns, key=lambda row: not isbn_forms(row.isbn_clean))), None)
            if primary:
                primary.is_primary = True
                if book is None:
                    book = item.book_details = BookDetails(item_id=item.id)
                    session.add(book)
            if book:
                book.isbn_clean = primary.isbn_clean if primary else None
                book.isbn_formatted = primary.isbn_formatted if primary else None


def sync_photo_isbns(
    session: AsyncSession, item: Item, photos: Iterable[ItemPhoto], history: list[SkuHistory],
) -> None:
    codes = photo_barcode_codes(photos)
    old_code = item.book_details.isbn_clean if item.book_details else None
    reconcile_barcode_isbns(session, item, codes)
    meta = dict(item.field_meta_json or {})
    if old_code != (item.book_details.isbn_clean if item.book_details else None):
        invalidate_dictionaries(item, meta, {"isbn_clean"}, item.manual_locks_json or [])
    warnings = [checksum_warning(code) for code in codes.values() if not isbn_forms(code)]
    if warnings:
        meta["barcode"] = {"status": "yellow", "warnings": warnings}
        item.review_confirmed = False
    else:
        meta.pop("barcode", None)
    item.field_meta_json = meta
    item.search_text = compose_item_search_text(
        item, book_details=item.book_details, isbns=item.isbns, listings=item.listings, sku_history_entries=history,
    )
