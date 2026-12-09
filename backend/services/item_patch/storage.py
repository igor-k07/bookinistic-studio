"""ORM field access, ISBN sync, soft-delete filter, and write-locked item loading."""

from __future__ import annotations

import copy
from typing import Any, Literal

from sqlalchemy import Select, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.db.models import (
    BackgroundJob,
    BookDetails,
    CategoryProfile,
    Item,
    ItemIsbn,
    OzonAccount,
    OzonListing,
    SkuHistory,
)
from backend.db.session import lock_for_write
from backend.services.isbn import isbn_identity
from backend.services.item_patch.errors import InvalidPatchFieldError, ItemConflictError
from backend.services.item_patch.types import (
    ACTIVE_JOB_STATUSES,
    BOOK_DETAILS_EDITABLE_FIELDS,
    ITEM_EDITABLE_FIELDS,
    OZON_BLOCKING_JOB_TYPES,
)


def require_item_account(item: Item, expected_account_id: int | None) -> None:
    if expected_account_id is not None and not any(
        listing.account_id == expected_account_id for listing in item.listings
    ):
        raise ItemConflictError(
            item_id=item.id, current_version=item.version, reason="account_changed",
        )


def apply_soft_delete_filter(
    stmt: Select[Any],
    *,
    include_deleted: bool = False,
    only_deleted: bool = False,
) -> Select[Any]:
    """Filter SQLAlchemy Select query by `Item.deleted_at` (active vs Trash vs all)."""
    if only_deleted:
        return stmt.where(Item.deleted_at.is_not(None))
    if not include_deleted:
        return stmt.where(Item.deleted_at.is_(None))
    return stmt


def _read_current_field_value(
    item: Item,
    book_details: BookDetails | None,
    field_name: str,
) -> Any:
    """Read current persisted value of a direct or `extra_attributes_json.<key>` field."""
    if field_name.startswith("extra_attributes_json."):
        subkey = field_name.split(".", 1)[1]
        return (item.extra_attributes_json or {}).get(subkey)
    if field_name in ITEM_EDITABLE_FIELDS:
        return getattr(item, field_name)
    if field_name in BOOK_DETAILS_EDITABLE_FIELDS:
        if book_details is None:
            if field_name in {"authors_json", "translators_json", "illustrators_json"}:
                return []
            return None
        return getattr(book_details, field_name)
    raise InvalidPatchFieldError(field_name)


def _write_field_value(
    item: Item,
    book_details_holder: list[BookDetails | None],
    session: AsyncSession,
    field_name: str,
    value: Any,
) -> None:
    """Write normalized value onto `Item`, `BookDetails`, or `extra_attributes_json`."""
    if field_name.startswith("extra_attributes_json."):
        subkey = field_name.split(".", 1)[1]
        updated_extra = dict(item.extra_attributes_json or {})
        if value is None or (isinstance(value, str) and not value.strip()):
            updated_extra.pop(subkey, None)
        else:
            updated_extra[subkey] = copy.deepcopy(value)
        item.extra_attributes_json = updated_extra
        return

    if field_name in ITEM_EDITABLE_FIELDS:
        setattr(item, field_name, copy.deepcopy(value))
        return

    if field_name in BOOK_DETAILS_EDITABLE_FIELDS:
        bd = book_details_holder[0]
        if bd is None:
            bd = BookDetails(item_id=item.id)
            item.book_details = bd
            session.add(bd)
            book_details_holder[0] = bd
        if value is None and field_name in {
            "authors_json",
            "translators_json",
            "illustrators_json",
        }:
            setattr(bd, field_name, [])
        else:
            setattr(bd, field_name, copy.deepcopy(value))
        return

    raise InvalidPatchFieldError(field_name)


def _sync_primary_isbn(
    item: Item,
    isbn_clean: str | None,
    isbn_formatted: str | None,
    *,
    source: Literal["barcode", "ocr", "manual"],
) -> None:
    """Keep `item_isbns` primary row aligned when `book_details.isbn_clean` changes."""
    if not isbn_clean:
        for entry in item.isbns:
            if entry.is_primary:
                entry.is_primary = False
        return

    identity = isbn_identity(isbn_clean.upper())
    equivalents = [entry for entry in item.isbns if isbn_identity(entry.isbn_clean.upper()) == identity]
    # Prefer the exact row when old data contains both ISBN forms.
    matched = next((entry for entry in equivalents if entry.isbn_clean == isbn_clean), None)
    if matched is None and equivalents:
        matched = equivalents[0]
    for entry in list(item.isbns):
        if entry is matched:
            if source == "manual":
                entry.source = source
            entry.isbn_clean = isbn_clean
            entry.is_primary = True
            if isbn_formatted:
                entry.isbn_formatted = isbn_formatted
        elif entry in equivalents:
            item.isbns.remove(entry)
        elif entry.is_primary:
            entry.is_primary = False

    if matched is None:
        item.isbns.append(
            ItemIsbn(
                item_id=item.id,
                isbn_clean=isbn_clean,
                isbn_formatted=isbn_formatted,
                is_primary=True,
                source=source,
            )
        )


async def _has_active_ozon_flight(session: AsyncSession, item: Item) -> bool:
    """Return True if item is actively being uploaded/restored to Ozon."""
    if item.workflow_status == "ozon_processing":
        return True
    if any(lst.ozon_status == "processing" for lst in item.listings):
        return True

    active_job_stmt = select(
        exists(
            select(1).where(
                BackgroundJob.item_id == item.id,
                BackgroundJob.job_type.in_(OZON_BLOCKING_JOB_TYPES),
                BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
            )
        )
    )
    return bool(await session.scalar(active_job_stmt))


async def _load_item_context_for_write(
    session: AsyncSession,
    item_id: str,
) -> tuple[
    Item | None,
    CategoryProfile | None,
    OzonAccount | None,
    list[SkuHistory],
]:
    """Acquire write lock and load Item with relations, CategoryProfile, OzonAccount, SkuHistory."""
    stmt = (
        select(Item)
        .where(Item.id == item_id)
        .options(
            selectinload(Item.book_details),
            selectinload(Item.isbns),
            selectinload(Item.photos),
            selectinload(Item.listings).selectinload(OzonListing.account),
        )
    )
    result = await lock_for_write(session, stmt)
    item = result.scalar_one_or_none()
    if item is None:
        return None, None, None, []

    profile = await session.get(
        CategoryProfile,
        item.category_code,
        populate_existing=True,
    )
    account: OzonAccount | None = (
        item.listings[0].account if item.listings else None
    )
    hist_rows = list(
        (
            await session.scalars(
                select(SkuHistory).where(SkuHistory.item_id == item.id)
            )
        ).all()
    )
    return item, profile, account, hist_rows
