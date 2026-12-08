"""Worker orchestration for full and quick Ozon catalog sync."""

from __future__ import annotations

import logging
from dataclasses import asdict
from itertools import batched

from sqlalchemy import select

from backend.db.models import BackgroundJob, CategoryProfile, Item, OzonAccount, OzonListing
from backend.db.session import lock_for_write
from backend.services.ozon_client import OzonClient, OzonError, OzonResponseError, OzonRow
from backend.services.worker import JobExecutionContext

from .batches import ListingRevision, save_products
from .cards import effective_profiles, profile_targets
from .dictionaries import (
    collect_used_values, load_cached_pictures, refresh_schemas, resolve_pictures,
)
from .runtime import check_running
from .types import CatalogProduct, CatalogSyncResult, DictionaryKey, positive_id

logger = logging.getLogger(__name__)
_CATALOG_BATCH_SIZE = 100


async def _catalog_index(ctx: JobExecutionContext, client: OzonClient) -> dict[int, OzonRow]:
    catalog: dict[int, OzonRow] = {}
    for visibility in ("ALL", "ARCHIVED"):
        async for page in client.catalog_pages(visibility):
            await check_running(ctx)
            for row in page:
                product_id = positive_id(row.get("product_id"))
                if product_id is None:
                    raise OzonResponseError("Ozon /v3/product/list: неверный product_id")
                previous = catalog.get(product_id)
                if previous is None or row.get("archived") is True or row.get("is_archived") is True:
                    catalog[product_id] = row
    return catalog


async def _products(
    client: OzonClient, catalog: dict[int, OzonRow], ids: tuple[int, ...],
    known_ids: set[int] | None = None,
) -> list[CatalogProduct]:
    if not ids:
        return []
    info = {row.get("id"): row for row in await client.product_info(product_ids=ids)}
    attribute_ids = [
        product_id for product_id in ids
        if known_ids is None or product_id not in known_ids
        or not CatalogProduct(product_id, catalog[product_id], info.get(product_id, {}), {}).archived
    ]
    details = {row.get("id"): row for row in await client.product_attributes(attribute_ids, "ALL")}
    remaining = [product_id for product_id in attribute_ids if product_id not in details]
    if remaining:
        details.update({row.get("id"): row for row in await client.product_attributes(remaining, "ARCHIVED")})
    return [
        CatalogProduct(product_id, catalog[product_id], info.get(product_id, {}), details.get(product_id, {}))
        for product_id in ids
    ]


async def _quick_batch(
    ctx: JobExecutionContext, catalog: dict[int, OzonRow], ids: tuple[int, ...],
) -> tuple[tuple[int, ...], dict[int, ListingRevision]]:
    async with ctx.session_factory() as session:
        rows = (await session.execute(select(
            OzonListing.ozon_product_id, OzonListing.id, OzonListing.updated_at,
            OzonListing.ozon_status, Item.version, Item.workflow_status,
        ).join(Item).where(
            OzonListing.account_id == ctx.account_id, OzonListing.ozon_product_id.in_(ids),
        ))).all()

    revisions = {product_id: ListingRevision(listing_id, updated_at, version)
                 for product_id, listing_id, updated_at, _, version, _ in rows}
    stable_archive = {
        product_id for product_id, _, _, status, _, workflow in rows
        if status == "archived" and workflow == "archived"
        and (catalog[product_id].get("archived") is True
             or catalog[product_id].get("is_archived") is True)
    }
    return tuple(product_id for product_id in ids if product_id not in stable_archive), revisions


async def _barcode_permission(client: OzonClient, account: OzonAccount) -> bool | None:
    if not account.auto_generate_barcode:
        return None
    try:
        return await client.can_generate_barcode()
    except OzonError as exc:
        logger.warning("Не удалось проверить разрешение на генерацию штрихкода для кабинета %s: %s", account.id, exc)
        return None


async def sync_catalog(ctx: JobExecutionContext) -> CatalogSyncResult:
    """Worker handler. Can be run again after an interrupted import."""
    if ctx.account_id is None or ctx.item_id is not None:
        raise ValueError("Для импорта Ozon нужен кабинет без привязки к карточке")
    async with ctx.session_factory() as session:
        account = await session.get(OzonAccount, ctx.account_id)
        configured_profiles = list(await session.scalars(select(CategoryProfile)))
    if account is None:
        raise ValueError("Кабинет Ozon не найден")

    profiles = effective_profiles(configured_profiles, account)
    targets = profile_targets(list(profiles.values()))
    result = CatalogSyncResult()
    quick = ctx.payload.get("mode") == "quick"
    async with OzonClient.for_account(account, ctx.settings) as client:
        await check_running(ctx)
        known_pictures: dict[DictionaryKey, bool | None] = {}
        if not quick:
            result.barcode_generation_allowed = await _barcode_permission(client, account)
            known_pictures.update(await refresh_schemas(ctx, client, targets))
        catalog = await _catalog_index(ctx, client)
        for ids in batched(catalog, _CATALOG_BATCH_SIZE):
            await check_running(ctx)
            revisions = None
            if quick:
                ids, revisions = await _quick_batch(ctx, catalog, ids)
                if not ids:
                    continue
            products = await _products(client, catalog, ids, None if revisions is None else set(revisions))
            dictionary = collect_used_values(products)
            if quick:
                await load_cached_pictures(ctx, dictionary, known_pictures)
            await resolve_pictures(ctx, client, dictionary, known_pictures)
            await check_running(ctx)
            await save_products(ctx, products, profiles, targets, dictionary, result, revisions=revisions)

    async with ctx.session_factory() as session:
        job = (await lock_for_write(session, select(BackgroundJob).where(
            BackgroundJob.id == ctx.job_id,
        ))).scalar_one_or_none()
        if job is not None and job.status == "running":
            job.payload_json = {**job.payload_json, "result": asdict(result)}
            await session.commit()
    return result
