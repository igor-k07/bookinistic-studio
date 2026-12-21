"""Short publication transactions. Always lock the physical copy before its Ozon binding."""

from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import (
    CategoryProfile, Item, ItemRawSnapshot, OzonAccount, OzonCategoryAttribute, OzonListing, WorkLog, utcnow,
)
from backend.services.dictionaries import mark_alias_stale, resolve_item
from backend.services.dictionary_choices import manual_fields
from backend.services.dictionary_fields import target_for
from backend.services.item_patch.storage import _load_item_context_for_write
from backend.services.ozon_sync.batches import apply_photo_state, fresh_observation, sync_remote_photos, update_quarantine
from backend.services.sku import assign_sku_to_listing, commit_pending_sku_rename, prepare_pending_sku_rename
from backend.services.templates import refresh_missing
from backend.services.upload_payload import PublicationError, build_payload, effective_attribute_mapping, field_name
from backend.services.worker import JobExecutionContext
from backend.db.session import lock_for_write


@dataclass
class Card:
    item: Item
    listing: OzonListing
    profile: CategoryProfile
    account: OzonAccount

    @property
    def state(self) -> dict:
        return (self.listing.last_error_json or {}).get("publication") or {}

    @property
    def template(self) -> str:
        overrides = (self.account.profile_overrides_json or {}).get(self.item.category_code, {})
        return (overrides.get("template_image_url", self.profile.template_image_url) or "").strip()


async def lock_card(session: AsyncSession, item_id: str, account_id: int) -> Card:
    item, profile, account, _ = await _load_item_context_for_write(session, item_id)
    if not item or item.deleted_at or not profile or not account or account.id != account_id or len(item.listings) != 1:
        raise PublicationError("Карточка недоступна в этом кабинете.")
    listing = (await lock_for_write(session, select(OzonListing).where(
        OzonListing.item_id == item_id, OzonListing.account_id == account_id,
    ))).scalar_one()
    return Card(item, listing, profile, account)


@asynccontextmanager
async def transaction(ctx: JobExecutionContext):
    async with ctx.session_factory.begin() as session:
        card = await lock_card(session, ctx.item_id, ctx.account_id)
        yield session, card


def resolve_old_price_mode(state: dict) -> str:
    """Distinguish explicit set, omit, and clear modes in current and legacy checkpoints."""
    mode = state.get("old_price_mode")
    if mode in {"set", "omit", "clear"}:
        return mode
    old_price = state.get("old_price")
    if old_price is None:
        return "omit"
    return "set" if str(old_price).strip() else "clear"


def parse_observed_old_price(raw: object) -> int | None:
    """Parse actual `old_price` returned by Ozon `/v3/product/info/list` (empty/0 -> None)."""
    if raw is None or raw == "":
        return None
    try:
        dec = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return int(dec.to_integral_value(rounding=ROUND_HALF_UP))


def checkpoint(card: Card, state: dict) -> None:
    keep = {k: v for k, v in (card.listing.last_error_json or {}).items() if k in {"price_quarantine", "observed_price", "reset_old_urls"}}
    card.listing.last_error_json = {**keep, "publication": deepcopy(state)}


async def prepare(ctx: JobExecutionContext, restoring: bool) -> tuple[Card, dict]:
    async with transaction(ctx) as (_, card):
        saved = card.item.field_meta_json.get("dictionaries") or {}
        target = target_for(card.item, card.listing, card.profile, card.account)
        stale = (saved.get("account_id") != ctx.account_id or saved.get("settings_hash") != target.settings_hash()
                 or (saved.get("ozon_category_id"), saved.get("ozon_type_id")) != target.pair)
    if stale:
        await resolve_item(ctx.session_factory, ctx.settings, ctx.item_id, ctx.account_id, publishing=True)
    async with transaction(ctx) as (session, card):
        item, listing = card.item, card.listing
        if restoring:
            if not listing.ozon_product_id or not listing.offer_id or not item.field_meta_json.get("restoration"):
                raise PublicationError("Сначала откройте архивную карточку для проверки.")
            if (item.field_meta_json.get("annotation_plot") or {}).get("legacy_ozon_annotation"):
                raise PublicationError("Выделите чистый сюжет из старой аннотации.", field="annotation_plot")
            if not item.review_confirmed:
                raise PublicationError("Сверьте переменные поля и подтвердите восстановление.")
        elif listing.ozon_status == "archived" or listing.restore_stage != "none" or item.field_meta_json.get("restoration"):
            raise PublicationError("Для архивной карточки используйте восстановление.")
        payload = await build_payload(session, item, listing, card.profile, card.account, batch=bool(ctx.payload.get("batch")))
        if (restoring or not listing.ozon_product_id) and not card.template:
            raise PublicationError("Укажите URL шаблона фото в настройках категории.")
        if restoring or not listing.ozon_product_id:
            args = dict(item_id=item.id, account_id=card.account.id, user_id=ctx.triggered_by_user_id, commit=False)
            if restoring:
                await prepare_pending_sku_rename(session, **args)
            else:
                await assign_sku_to_listing(session, publishing_job_id=ctx.job_id, **args)
        if not listing.offer_id or len(listing.offer_id) > 50:
            raise PublicationError("Проверьте артикул товара.")
        payload["offer_id"] = listing.offer_id
        return card, payload


async def save_rename(ctx: JobExecutionContext, confirmed: str) -> None:
    async with transaction(ctx) as (session, card):
        if card.listing.pending_offer_id:
            await commit_pending_sku_rename(session, item_id=ctx.item_id, account_id=ctx.account_id,
                                            expected_new_offer_id=confirmed, commit=False)
        if card.listing.offer_id != confirmed:
            raise PublicationError("Новый артикул не подтверждён.")
        card.listing.restore_stage = "offer_id_updated"


async def finish(ctx: JobExecutionContext, state: dict, info: dict, warning: str | None) -> None:
    async with transaction(ctx) as (session, card):
        item, listing = card.item, card.listing
        if (card.state.get("task_id") != state["task_id"] or listing.offer_id != info["offer_id"]
                or listing.ozon_product_id not in (None, info["id"])):
            raise PublicationError("Привязка изменилась во время отправки.")
        meta = deepcopy(item.field_meta_json)
        if item.version == state["version"]:
            meta.pop("has_unpublished_changes", None)
            mode = resolve_old_price_mode(state)
            if mode == "omit":
                item.old_price = parse_observed_old_price(info.get("old_price"))
            elif mode == "clear":
                item.old_price = None
            else:
                item.old_price = int(state["old_price"])
        else:
            meta["has_unpublished_changes"] = True
        if state["restore"]:
            meta.pop("restoration", None)
            for entry in meta.values():
                if isinstance(entry, dict) and entry.pop("restore_review", False):
                    if entry.get("status") == "yellow" and not entry.get("warnings") and not entry.get("soft_warnings"):
                        entry["status"] = "green"
        item.field_meta_json = meta
        listing.ozon_product_id = info["id"]
        listing.ozon_category_id, listing.ozon_type_id = state["pair"]
        listing.ozon_status, listing.restore_stage = "active", "none"
        now = utcnow()
        listing.synced_at = now
        item.shift_activity_at = now
        listing.last_error_json = {k: v for k, v in listing.last_error_json.items() if k in {"price_quarantine", "observed_price", "reset_old_urls"}}
        if warning:
            listing.last_error_json["warning"] = warning
        update_quarantine(listing, info)
        if isinstance(info.get("barcodes"), list):
            listing.ozon_barcodes_json = info["barcodes"]
        if state.get("template") and state["restore"]:
            old_urls = [url for url in state.get("previous_urls", []) if url != state["template"]]
            listing.last_error_json = {**listing.last_error_json, "reset_old_urls": old_urls}
        observation = fresh_observation(listing, info)
        if state.get("template"):
            listing.last_pushed_template_url = state["template"]
            listing.last_pushed_template_cdn_url = None
            listing.has_live_photos = False
            if observation and state["template"] in observation.cdn_urls:
                listing.last_pushed_template_cdn_url = state["template"]
        apply_photo_state(item, listing, observation, archived=False)
        if observation is not None or state.get("template"):
            await sync_remote_photos(session, item, item.photos, observation.cdn_urls if observation else ())
        snapshot = await session.get(ItemRawSnapshot, item.id)
        if not snapshot:
            snapshot = ItemRawSnapshot(item_id=item.id)
            session.add(snapshot)
        snapshot.raw_ozon_payload = {**(snapshot.raw_ozon_payload or {}), "info": info}
        session.add(WorkLog(item_id=item.id, account_id=ctx.account_id, user_id=state["user_id"],
                            operation_type=state["operation"], offer_id=listing.offer_id))


def error_rows(raw):
    if isinstance(raw, list):
        for row in raw:
            yield from error_rows(row)
    if isinstance(raw, dict):
        yield raw
        for key in ("errors", "details", "causes", "attributes"):
            yield from error_rows(raw.get(key))


async def reject_values(session: AsyncSession, card: Card, state: dict, error: PublicationError) -> list[str]:
    item = card.item
    meta = deepcopy(item.field_meta_json)
    review = meta.get("dictionaries") or {}
    pair = tuple(state.get("pair") or (review.get("ozon_category_id"), review.get("ozon_type_id")))
    choices = manual_fields(meta, item.id, card.account.id, pair)
    overrides = (card.account.profile_overrides_json or {}).get(item.category_code) or {}
    mapping = effective_attribute_mapping(card.profile, overrides)
    rejected = False
    messages = []
    for row in error_rows(error.details):
        key = str(row.get("attribute_id", ""))
        if not key.isdecimal() or not all(pair):
            continue
        aid = int(key)
        attr = await session.get(OzonCategoryAttribute, (*pair, aid))
        if attr:
            messages.append(f"Проверьте поле «{attr.name}».")
            error.field = field_name(aid, mapping)
        bad = row.get("dictionary_value_id", row.get("value_id"))
        if not error.rejected or not bad:
            continue
        for index, value in enumerate(review.get("fields", {}).get(key, {}).get("values", [])):
            source, vid = value["source"], value.get("dictionary_value_id")
            if not vid or str(vid) != str(bad) or not source:
                continue
            await mark_alias_stale(session, (*pair, aid), source, vid)
            choice = choices.get(key, {}).get(str(index), {})
            if choice.get("source") == source and choice.get("dictionary_value_id") == vid:
                del choices[key][str(index)]
            meta.setdefault("rejected_dictionary_ids", {})[":".join(map(str, (*pair, aid, source)))] = vid
            rejected = True
    if rejected:
        meta.pop("dictionaries", None)
        refresh_missing(item, review, None, item.manual_locks_json)
        item.field_meta_json = meta
        item.review_confirmed = False
        item.version += 1
    return messages


async def fail(ctx: JobExecutionContext, error: PublicationError) -> str:
    async with transaction(ctx) as (session, card):
        listing, item = card.listing, card.item
        state = card.state
        messages = await reject_values(session, card, state, error)
        message = " ".join(dict.fromkeys([str(error), *messages]))
        if error.rejected:
            if state.get("restore") and listing.restore_stage == "attributes_submitted":
                listing.restore_stage = "unarchived"
            state = {k: v for k, v in state.items() if k == "previous_urls"}
            listing.last_task_id = None
        item.workflow_status = "error"
        item.shift_activity_at = utcnow()
        if listing.ozon_status == "processing" and not state.get("task_id"):
            listing.ozon_status = "error" if listing.ozon_product_id else "draft"
        checkpoint(card, state)
        listing.last_error_json.update(message=message, field=error.field, details=error.details,
                                       fallback=error.fallback and bool(item.field_meta_json.get("restoration")))
        return message
