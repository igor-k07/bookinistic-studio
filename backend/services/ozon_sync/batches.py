"""Persist imported catalog batches in short, guarded transactions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import (
    BackgroundJob, CategoryProfile, Item, ItemPhoto, ItemRawSnapshot, OzonListing, utcnow,
)
from backend.db.search.text import compose_item_search_text
from backend.db.session import begin_immediate_if_sqlite, lock_for_write
from backend.services.item_patch import ACTIVE_JOB_STATUSES, OZON_BLOCKING_JOB_TYPES
from backend.services.worker import JobExecutionContext

from .cards import category_code_for, make_item, product_attributes, product_barcodes
from .dictionaries import write_dictionary
from .photos import PhotoObservation, attribute_photo_urls, read_photo_observation
from .types import CatalogProduct, CatalogSyncResult, DictionaryKey, DictionaryValue, ProfileTargets, object_rows

_STABLE_WORKFLOWS = {"archived", "ready", "ozon_needs_photos"}


@dataclass(frozen=True)
class ListingRevision:
    listing_id: int
    updated_at: datetime
    item_version: int

    def matches(self, item: Item, listing: OzonListing) -> bool:
        return self == ListingRevision(listing.id, listing.updated_at, item.version)


def protected_item(item: Item, listings: list[OzonListing], in_flight: bool) -> bool:
    return (
        item.deleted_at is not None or item.workflow_status not in _STABLE_WORKFLOWS or in_flight
        or any(listing.pending_offer_id or listing.ozon_status == "processing"
               or listing.restore_stage not in (None, "none") for listing in listings)
    )


async def active_ozon_items(session: AsyncSession, item_ids: set[str]) -> set[str]:
    return set(await session.scalars(select(BackgroundJob.item_id).where(
        BackgroundJob.item_id.in_(item_ids),
        BackgroundJob.job_type.in_(OZON_BLOCKING_JOB_TYPES),
        BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
    )))


async def save_products(
    ctx: JobExecutionContext, products: list[CatalogProduct], profiles: dict[str, CategoryProfile],
    targets: ProfileTargets, dictionary: dict[DictionaryKey, DictionaryValue],
    result: CatalogSyncResult, *, revisions: dict[int, ListingRevision] | None = None,
) -> None:
    async with ctx.session_factory() as session:
        await begin_immediate_if_sqlite(session)
        product_ids = {product.product_id for product in products}
        offers = {product.offer_id for product in products if product.offer_id}
        candidate_items = select(OzonListing.item_id).where(
            OzonListing.account_id == ctx.account_id,
            OzonListing.ozon_product_id.in_(product_ids) | OzonListing.offer_id.in_(offers)
            | OzonListing.pending_offer_id.in_(offers),
        ).distinct()
        item_ids = list(await session.scalars(candidate_items))
        items: dict[str, Item] = {}
        rows: list[OzonListing] = []
        if item_ids:
            # Card and SKU writes lock Item before reading or writing its listings.
            item_query = select(Item).where(Item.id.in_(item_ids)).order_by(Item.id)
            items = {item.id: item for item in (await lock_for_write(session, item_query)).scalars()}
            if items:
                listing_query = select(OzonListing).where(
                    OzonListing.item_id.in_(items),
                ).order_by(OzonListing.item_id, OzonListing.id)
                rows = list((await lock_for_write(session, listing_query)).scalars())

        by_item: dict[str, list[OzonListing]] = {}
        for row in rows:
            by_item.setdefault(row.item_id, []).append(row)
        account_rows = [row for row in rows if row.account_id == ctx.account_id]
        by_id = {row.ozon_product_id: row for row in account_rows if row.ozon_product_id in product_ids}
        occupied = {offer for row in account_rows for offer in (row.offer_id, row.pending_offer_id) if offer}
        item_ids = {row.item_id for row in by_id.values()}
        flight = await active_ozon_items(session, item_ids)
        snapshots = {row.item_id: row for row in await session.scalars(
            select(ItemRawSnapshot).where(ItemRawSnapshot.item_id.in_(item_ids)),
        )}
        photos_by_item: dict[str, list[ItemPhoto]] = {}
        for photo in await session.scalars(select(ItemPhoto).where(ItemPhoto.item_id.in_(item_ids)).order_by(
            ItemPhoto.sort_order, ItemPhoto.id,
        )):
            photos_by_item.setdefault(photo.item_id, []).append(photo)

        for product in products:
            listing = by_id.get(product.product_id)
            is_new = listing is None
            if revisions is not None:
                revision = revisions.get(product.product_id)
                if ((listing is None and revision is not None)
                        or (listing is not None and (revision is None or
                            not revision.matches(items[listing.item_id], listing)))):
                    result.skipped += 1
                    continue
            quick_archive = revisions is not None and product.archived
            attributes_requested = not quick_archive or is_new
            if attributes_requested and not product.details:
                result.without_attributes += 1
            # Retry a new archive ID next time if Ozon did not supply its attributes.
            if not (product.info or product.details) or (quick_archive and is_new and not product.details):
                result.skipped += 1
                continue
            template_url = None
            if listing is None:
                offer = product.offer_id
                if offer and (offer in occupied or len(offer) > 50):
                    result.skipped += 1
                    continue
                attrs = product_attributes(product.details)
                code = category_code_for(product, attrs, targets)
                profile = profiles.get(code)
                template_url = profile.template_image_url if profile else None
                item = make_item(product, attrs, code, profile, ctx.triggered_by_user_id)
                listing = OzonListing(
                    item=item, account_id=ctx.account_id, ozon_product_id=product.product_id, offer_id=offer,
                )
                if offer:
                    occupied.add(offer)
                item.search_text = compose_item_search_text(
                    item, book_details=item.book_details, isbns=item.isbns, listings=(listing,),
                )
                session.add(item)
                result.added += 1
            else:
                item = items[listing.item_id]
                if protected_item(item, by_item[item.id], item.id in flight):
                    result.skipped += 1
                    continue
                result.refreshed += 1

            listing.ozon_category_id = product.category_id or listing.ozon_category_id
            listing.ozon_type_id = product.type_id or listing.ozon_type_id
            barcodes = product_barcodes(product)
            if barcodes is not None:
                listing.ozon_barcodes_json = barcodes
            listing.synced_at = utcnow()
            listing.ozon_status = "archived" if product.archived else "active"
            snapshot = snapshots.get(item.id)
            if snapshot is None:
                snapshot = ItemRawSnapshot(item=item)
                session.add(snapshot)
            await _refresh_observation(
                session, item, listing, snapshot, product, photos_by_item.get(item.id, []),
                is_new=is_new, initial_template_url=template_url,
            )

        await write_dictionary(session, dictionary)
        await session.commit()


async def _refresh_observation(
    session: AsyncSession, item: Item, listing: OzonListing, snapshot: ItemRawSnapshot,
    product: CatalogProduct, photos: list[ItemPhoto], *, is_new: bool, initial_template_url: str | None,
) -> None:
    raw = snapshot.raw_ozon_payload or {}
    observation = fresh_observation(listing, product.info)
    apply_photo_state(item, listing, observation, archived=product.archived, initial_template_url=initial_template_url)

    update_quarantine(listing, product.info)

    snapshot.raw_ozon_payload = {
        "list": product.listed,
        "info": product.info or raw.get("info"),
        "attributes": product.details or raw.get("attributes"),
    }
    if is_new:
        urls = observation.cdn_urls if observation is not None else attribute_photo_urls(product.details)
        if urls:
            item.photos = [ItemPhoto(
                remote_url=url, photo_role="ozon_remote", is_cover=index == 0, sort_order=index,
            ) for index, url in enumerate(urls)]
    elif observation is not None:
        await sync_remote_photos(session, item, photos, observation.cdn_urls)


def update_quarantine(listing: OzonListing, info: dict) -> None:
    if info.get("price") and info.get("currency_code", "RUB") == "RUB":
        listing.last_error_json = {**(listing.last_error_json or {}), "observed_price": str(info["price"])}
    availabilities = info.get("availabilities")
    if isinstance(availabilities, list):
        reason_groups = [row.get("reasons") if isinstance(row, dict) else None for row in availabilities]
        quarantined = any(reason.get("id") == 17 for group in reason_groups for reason in object_rows(group))
        complete = all(isinstance(group, list) and all(isinstance(reason, dict) for reason in group)
                       for group in reason_groups)
        if quarantined or complete:
            errors = dict(listing.last_error_json or {})
            if quarantined:
                errors["price_quarantine"] = True
            else:
                errors.pop("price_quarantine", None)
            listing.last_error_json = errors or None


def fresh_observation(listing: OzonListing, info: dict) -> PhotoObservation | None:
    observation = read_photo_observation(info)
    previous = (listing.last_error_json or {}).get("reset_old_urls", [])
    if observation and previous:
        if set(observation.cdn_urls).intersection(previous):
            return None
        if observation.cdn_urls:
            listing.last_error_json = {k: v for k, v in listing.last_error_json.items() if k != "reset_old_urls"}
    return observation


def apply_photo_state(
    item: Item, listing: OzonListing, observation: PhotoObservation | None,
    *, archived: bool, initial_template_url: str | None = None,
) -> None:
    if observation is not None:
        if initial_template_url and initial_template_url in observation.cdn_urls:
            listing.last_pushed_template_url = initial_template_url
        listing.has_live_photos, learned_template_cdn = observation.classify(
            template_url=listing.last_pushed_template_url,
            template_cdn_url=listing.last_pushed_template_cdn_url,
        )
        if learned_template_cdn is not None:
            listing.last_pushed_template_cdn_url = learned_template_cdn

    if archived:
        status = "archived"
    elif observation is None and item.workflow_status in {"ready", "ozon_needs_photos"}:
        status = item.workflow_status
    elif listing.has_live_photos:
        status = "ready"
    else:
        status = "ozon_needs_photos"
    if item.workflow_status is not None and item.workflow_status != status:
        item.version += 1
    item.workflow_status = status


async def sync_remote_photos(
    session: AsyncSession, item: Item, photos: list[ItemPhoto], urls: tuple[str, ...],
) -> None:
    local = [photo for photo in photos if photo.photo_role != "ozon_remote"]
    remote = {photo.remote_url: photo for photo in reversed(photos) if photo.photo_role == "ozon_remote"}
    start = max((photo.sort_order for photo in local), default=-1) + 1
    local_has_cover = any(photo.is_cover for photo in local)
    retained = set()
    for index, url in enumerate(urls):
        photo = remote.get(url)
        if photo is None:
            photo = ItemPhoto(item_id=item.id, remote_url=url, photo_role="ozon_remote")
            session.add(photo)
        photo.sort_order = start + index
        photo.is_cover = index == 0 and not local_has_cover
        retained.add(photo)
    for photo in photos:
        if photo.photo_role == "ozon_remote" and photo not in retained:
            await session.delete(photo)
