"""A point photo check with a fresh binding check after the network request."""

from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings
from backend.db.models import Item, ItemPhoto, OzonAccount, OzonListing, utcnow
from backend.db.session import begin_immediate_if_sqlite, lock_for_write
from backend.services.ozon_client import OzonClient

from .batches import (
    ListingRevision, active_ozon_items, apply_photo_state, protected_item,
    sync_remote_photos, update_quarantine,
)
from .photos import read_photo_observation

PhotoCheckOutcome = Literal["checked", "incomplete", "unavailable"]


async def check_photos(
    factory: async_sessionmaker[AsyncSession], settings: Settings, item_id: str, account_id: int,
) -> PhotoCheckOutcome:
    async with factory() as session:
        candidate = (await session.execute(
            select(Item, OzonListing, OzonAccount)
            .join(OzonListing, OzonListing.item_id == Item.id)
            .join(OzonAccount, OzonAccount.id == OzonListing.account_id)
            .where(Item.id == item_id, Item.deleted_at.is_(None), OzonAccount.id == account_id)
        )).one_or_none()
        if candidate is None:
            return "unavailable"
        item, listing, account = candidate
        product_id = listing.ozon_product_id
        if product_id is None or item.workflow_status != "ozon_needs_photos" or listing.ozon_status != "active":
            return "unavailable"
        if protected_item(item, [listing], bool(await active_ozon_items(session, {item_id}))):
            return "unavailable"
        revision = ListingRevision(listing.id, listing.updated_at, item.version)

    async with OzonClient.for_account(account, settings) as client:
        rows = await client.product_info(product_ids=[product_id])
    info = next((row for row in rows if row.get("id") == product_id), {})

    async with factory() as session:
        await begin_immediate_if_sqlite(session)
        item = (await lock_for_write(session, select(Item).where(Item.id == item_id))).scalar_one_or_none()
        if item is None:
            return "unavailable"
        listings = list((await lock_for_write(session, select(OzonListing).where(
            OzonListing.item_id == item_id,
        ).order_by(OzonListing.id))).scalars())
        listing = next((row for row in listings if row.account_id == account_id), None)
        if (listing is None or listing.ozon_product_id != product_id or not revision.matches(item, listing)
                or protected_item(item, listings, bool(await active_ozon_items(session, {item_id})))):
            return "unavailable"

        observation = read_photo_observation(info)
        if observation is None:
            return "incomplete"
        archived = info.get("is_archived") is True
        listing.ozon_status = "archived" if archived else "active"
        listing.synced_at = utcnow()
        update_quarantine(listing, info)
        apply_photo_state(item, listing, observation, archived=archived)
        photos = list(await session.scalars(select(ItemPhoto).where(ItemPhoto.item_id == item_id)
                                          .order_by(ItemPhoto.sort_order, ItemPhoto.id)))
        await sync_remote_photos(session, item, photos, observation.cdn_urls)
        await session.commit()
    return "checked"
