"""Queue publication, mark an archive for review, or create a permitted fallback draft."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.api.auth import CurrentUser, DbSession
from backend.api.items import AccountId, ItemResponse, RESTORE_REVIEW_FIELDS, _get_item, _item_response
from backend.api.jobs import BackgroundJobResponse
from backend.db.models import Item, OzonListing, utcnow
from backend.services.item_patch import patch_item
from backend.services.item_patch.storage import _read_current_field_value
from backend.services.item_patch.types import ALL_DIRECT_EDITABLE_FIELDS, BOOK_DETAILS_EDITABLE_FIELDS
from backend.services.ozon_sync.batches import active_ozon_items
from backend.services.sku import SkuServiceError, abort_pending_sku_rename, assign_sku_to_listing
from backend.services.templates import build_title
from backend.services.upload_payload import PublicationError
from backend.services.upload_state import lock_card
from backend.services.worker import DuplicateActiveJobError
from backend.services.worker.publication import queue_publications

router = APIRouter(prefix="/api/uploads", tags=["uploads"])


class UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: AccountId
    item_ids: list[UUID] = Field(min_length=1)
    action: Literal["upload", "batch", "restore", "poll"]


@router.post("", response_model=list[BackgroundJobResponse], status_code=202)
async def upload(body: UploadRequest, request: Request, session: DbSession, user: CurrentUser):
    ids = list(map(str, body.item_ids))
    if len(set(ids)) != len(ids) or (len(ids) != 1 and body.action != "batch"):
        raise HTTPException(422, "Проверьте список карточек.")
    try:
        jobs = await queue_publications(session, body.account_id, ids, body.action, user.id)
        await session.commit()
    except (PublicationError, DuplicateActiveJobError) as exc:
        raise HTTPException(409, str(exc)) from exc
    request.app.state.worker.notify()
    return jobs


async def available(session, item_id, account_id):
    try:
        card = await lock_card(session, str(item_id), account_id)
    except PublicationError as exc:
        raise HTTPException(404, str(exc)) from exc
    if await active_ozon_items(session, {card.item.id}):
        raise HTTPException(409, "Дождитесь завершения операции.")
    return card


@router.post("/{item_id}/review")
async def review_archive(item_id: UUID, account_id: Annotated[AccountId, Query()], session: DbSession) -> ItemResponse:
    card = await available(session, item_id, account_id)
    item, listing = card.item, card.listing
    if item.field_meta_json.get("restoration"):
        return _item_response(item)
    if listing.ozon_status != "archived" or not listing.ozon_product_id or listing.restore_stage != "none":
        raise HTTPException(409, "Карточка недоступна для восстановления.")
    meta = {**item.field_meta_json, "restoration": {"from_archive": True}}
    for name in RESTORE_REVIEW_FIELDS:
        meta[name] = {**meta.get(name, {}), "status": "yellow", "restore_review": True}
    item.dimensions_include_packaging = True
    item.field_meta_json = meta
    item.review_confirmed = False
    item.workflow_status = "review"
    item.version += 1
    now = utcnow()
    item.updated_at = now
    item.shift_activity_at = now
    await session.commit()
    return _item_response(item)


@router.post("/{item_id}/fallback")
async def fallback(item_id: UUID, account_id: Annotated[AccountId, Query()],
                   session: DbSession, user: CurrentUser) -> ItemResponse:
    card = await available(session, item_id, account_id)
    item, listing = card.item, card.listing
    error = listing.last_error_json or {}
    if error.get("fallback_item_id"):
        return _item_response(await _get_item(session, error["fallback_item_id"]))
    if not error.get("fallback") or not item.field_meta_json.get("restoration"):
        raise HTTPException(409, "Нет подтверждённого отказа Ozon по артикулу или категории.")
    now = utcnow()
    draft = Item(category_code=item.category_code, created_by=user.id, field_meta_json={"cloned_from": item.id},
                 listings=[OzonListing(account_id=account_id)], book_details=None, isbns=[], photos=[],
                 shift_activity_at=now, created_at=now, updated_at=now)
    session.add(draft)
    await session.flush()
    copy_fields = ALL_DIRECT_EDITABLE_FIELDS - {
        "category_code", "old_price", "review_confirmed", "stock_status", "storage_location", "hall_external_id",
    }
    if item.book_details is None:
        copy_fields -= BOOK_DETAILS_EDITABLE_FIELDS
    # PATCH rebuilds generated texts unless they are supplied as manual edits.
    copy_fields -= {"title", "annotation_final"}.difference(item.manual_locks_json or ())
    fields = {name: _read_current_field_value(item, item.book_details, name) for name in copy_fields}
    if "title" not in fields and fields["base_title"] is None:
        fields["base_title"] = build_title(item.title, False, card.profile)
    await patch_item(session, draft.id, base_version=draft.version, dirty_fields=fields, commit=False)
    try:
        await assign_sku_to_listing(session, item_id=draft.id, account_id=account_id, user_id=user.id, commit=False)
        await abort_pending_sku_rename(session, item_id=item.id, account_id=account_id, commit=False)
    except SkuServiceError as exc:
        raise HTTPException(409, "Проверьте резерв номеров для нового артикула.") from exc
    listing.restore_stage = "none"
    listing.ozon_status = "active"
    listing.last_task_id = None
    listing.last_error_json = {"fallback_item_id": draft.id, "price_quarantine": bool(error.get("price_quarantine"))}
    if "observed_price" in error:
        listing.last_error_json["observed_price"] = error["observed_price"]
    item.field_meta_json = {k: v for k, v in item.field_meta_json.items() if k != "restoration"}
    item.shift_activity_at = now
    await session.commit()
    return _item_response(await _get_item(session, draft.id))
