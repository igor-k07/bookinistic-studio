"""Soft delete (`deleted_at`) and Trash restore lifecycle operations for items."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import BackgroundJob, Item, utcnow
from backend.db.search import compose_item_search_text
from backend.services.item_patch.errors import ItemConflictError, ItemNotFoundError
from backend.services.item_patch.storage import (
    _has_active_ozon_flight,
    _load_item_context_for_write,
)
from backend.services.item_patch.types import ACTIVE_JOB_STATUSES


async def soft_delete_item(
    session: AsyncSession,
    item_id: str,
    *,
    commit: bool = True,
) -> Item:
    """Soft-delete an item to Trash (`deleted_at = utcnow()`) without losing drafts or SKUs."""
    item, _, _, _ = await _load_item_context_for_write(session, item_id)
    if item is None:
        raise ItemNotFoundError(item_id)

    if item.deleted_at is not None:
        if commit:
            await session.commit()
        return item

    if await _has_active_ozon_flight(session, item):
        raise ItemConflictError(
            item_id=item.id,
            current_version=item.version,
            reason="ozon_in_flight",
        )

    now = utcnow()

    # Cancel any queued/running AI recognition jobs for this item
    active_ai_jobs = list(
        (
            await session.scalars(
                select(BackgroundJob).where(
                    BackgroundJob.item_id == item.id,
                    BackgroundJob.job_type == "recognize_item",
                    BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
                )
            )
        ).all()
    )
    for job in active_ai_jobs:
        job.status = "cancelled"
        job.finished_at = now

    if item.workflow_status == "recognizing":
        item.workflow_status = "draft"

    item.deleted_at = now
    item.updated_at = now
    item.version += 1

    await session.flush()
    if commit:
        await session.commit()
    return item


async def restore_deleted_item(
    session: AsyncSession,
    item_id: str,
    *,
    commit: bool = True,
) -> Item:
    """Restore a soft-deleted item from Trash (`deleted_at = None`) preserving all fields."""
    item, _, _, sku_hist = await _load_item_context_for_write(session, item_id)
    if item is None:
        raise ItemNotFoundError(item_id)

    if item.deleted_at is None:
        if commit:
            await session.commit()
        return item

    now = utcnow()
    item.deleted_at = None
    item.updated_at = now
    item.shift_activity_at = now
    item.version += 1
    item.search_text = compose_item_search_text(
        item,
        book_details=item.book_details,
        isbns=item.isbns,
        listings=item.listings,
        sku_history_entries=sku_hist,
    )

    await session.flush()
    if commit:
        await session.commit()
    return item
