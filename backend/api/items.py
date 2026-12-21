"""Draft CRUD and recognition queue entry points for the employee session."""

from __future__ import annotations

from datetime import datetime, time
from typing import Annotated, Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import UUID4, BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.api.auth import CurrentUser, DbSession
from backend.api.jobs import BackgroundJobResponse
from backend.api.photos import PhotoResponse
from backend.book_year import BOOK_YEAR_MAX, BOOK_YEAR_MIN, normalize_book_year
from backend.db.models import (
    BackgroundJob, CategoryProfile, Item, ItemRawSnapshot, OzonAccount, OzonListing, utcnow,
)
from backend.db.session import begin_immediate_if_sqlite, lock_for_write
from backend.services.isbn import isbn_identity, sync_photo_isbns
from backend.services.item_patch import (
    ACTIVE_JOB_STATUSES,
    InvalidPatchFieldError,
    ItemConflictError,
    ItemDeletedError,
    ItemNotFoundError,
    calculate_old_price,
    compute_photos_hash,
    patch_item,
    reevaluate_item_soft_validations,
    restore_deleted_item,
    soft_delete_item,
)
from backend.services.item_patch.storage import (
    _has_active_ozon_flight,
    _load_item_context_for_write,
    _read_current_field_value,
    require_item_account,
)
from backend.services.item_patch.types import ALL_DIRECT_EDITABLE_FIELDS
from backend.services.ozon_sync.batches import active_ozon_items
from backend.services.recognition import RecognitionMode, lookup_code
from backend.services.sku import (
    SkuAccountNotFoundError,
    SkuInvalidStateError,
    SkuPoolExhaustedError,
    SkuPoolNotConfiguredError,
    SkuServiceError,
    assign_sku_to_listing,
    transfer_draft_to_account,
)
from backend.services.templates import build_title, effective_text_profile
from backend.services.worker import cancel_active_item_jobs, enqueue_job
from backend.services.worker.queue import invalidate_recognition

router = APIRouter(prefix="/api/items", tags=["items"])
AccountId = Annotated[int, Field(gt=0, le=2_147_483_647)]
CategoryCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]
PositiveCount = Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]
NonnegativeAmount = Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
UnsignedYear = Annotated[int, Field(strict=True, ge=BOOK_YEAR_MIN, le=BOOK_YEAR_MAX)]


class ItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: AccountId
    category_code: CategoryCode = "BK"
    draft_id: UUID4 | None = None


class BookFields(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    authors_json: list[JsonValue] | None = None
    publisher: str | None = None
    year: UnsignedYear | None = None
    isbn_clean: str | None = Field(default=None, max_length=32)
    isbn_formatted: str | None = Field(default=None, max_length=32)
    pages: NonnegativeAmount | None = None
    pages_breakdown_json: list[NonnegativeAmount] | None = None
    print_run: NonnegativeAmount | None = None
    binding: str | None = Field(default=None, max_length=128)
    series: str | None = None
    translators_json: list[JsonValue] | None = None
    illustrators_json: list[JsonValue] | None = None
    language: str | None = Field(default=None, max_length=128)
    genre: str | None = None
    age_restriction: str | None = Field(default=None, max_length=32)


class ItemFields(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    category_code: CategoryCode = "BK"
    title: str | None = None
    base_title: str | None = None
    price: NonnegativeAmount | None = None
    old_price: NonnegativeAmount | None = None
    length_mm: PositiveCount | None = None
    width_mm: PositiveCount | None = None
    height_mm: PositiveCount | None = None
    weight_g: PositiveCount | None = None
    dimensions_include_packaging: bool = Field(default=False, strict=True)
    is_bundle: bool = Field(default=False, strict=True)
    bundle_count: PositiveCount = 1
    defect_chips_json: list[str] = Field(default_factory=list)
    defect_notes: str | None = None
    has_defect: bool = Field(default=False, strict=True)
    annotation_plot: str | None = None
    annotation_final: str | None = None
    extra_attributes_json: dict[str, JsonValue] = Field(default_factory=dict)
    review_confirmed: bool = Field(default=False, strict=True)
    stock_status: Literal["in_stock", "sold", "written_off"] = "in_stock"
    storage_location: Literal["ozon_warehouse", "offline_hall", "shared"] = "ozon_warehouse"
    hall_external_id: str | None = Field(default=None, max_length=128)


class ItemPatchFields(ItemFields, BookFields):
    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)

    @model_validator(mode="after")
    def check_attribute_keys(self) -> ItemPatchFields:
        for name in self.model_extra or {}:
            if not name.startswith("extra_attributes_json.") or not name.split(".", 1)[1].strip():
                raise ValueError(f"Поле {name!r} недоступно для изменения")
        if any(not name.strip() for name in self.extra_attributes_json):
            raise ValueError("Ключ атрибута не может быть пустым")
        if self.pages_breakdown_json and sum(self.pages_breakdown_json) > 2_147_483_647:
            raise ValueError("Сумма страниц комплекта выходит за допустимый диапазон")
        return self


class ItemPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_version: int = Field(ge=1)
    dirty_fields: ItemPatchFields
    unlock_fields: list[str] = Field(default_factory=list)
    client_id: str | None = Field(default=None, max_length=128)


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_account_id: AccountId


CLONE_FIELDS = ALL_DIRECT_EDITABLE_FIELDS - {
    "category_code", "isbn_clean", "isbn_formatted", "old_price", "review_confirmed",
    "stock_status", "storage_location", "hall_external_id",
}
DEFAULT_CLONE_FIELDS = (
    "authors_json", "length_mm", "width_mm", "height_mm", "weight_g",
    "dimensions_include_packaging", "extra_attributes_json",
)
RESTORE_FIELDS = ("price", "has_defect", "defect_chips_json", "defect_notes")
RESTORE_REVIEW_FIELDS = ("price", "defect_chips_json", "defect_notes", "title", "annotation_final")


class CloneRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: AccountId
    copy_fields: list[str] = Field(default_factory=lambda: list(DEFAULT_CLONE_FIELDS), max_length=50)
    draft_id: UUID4 | None = None

    @model_validator(mode="after")
    def check_fields(self) -> CloneRequest:
        if unknown := set(self.copy_fields) - CLONE_FIELDS:
            raise ValueError(f"Недоступные для копирования поля: {', '.join(sorted(unknown))}")
        return self


class PrepareRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: AccountId
    target_item_id: UUID
    base_version: int = Field(ge=1)


class ListingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_id: int
    ozon_status: str
    offer_id: str | None
    ozon_product_id: int | None
    price_quarantine: bool = False
    restore_stage: str
    pending_offer_id: str | None
    last_task_id: int | None
    can_poll: bool
    publication_error: str | None
    error_field: str | None
    error_details: JsonValue | None
    publication_warning: str | None
    can_fallback: bool
    observed_price: str | None


class ItemResponse(ItemFields):
    id: str
    version: int
    created_by: int | None
    created_at: datetime
    updated_at: datetime
    shift_activity_at: datetime | None = None
    deleted_at: datetime | None
    workflow_status: str
    publishing: bool = False
    manual_locks_json: list[str]
    field_meta_json: dict[str, Any]
    book_details: BookFields | None
    listings: list[ListingResponse]
    photos: list[PhotoResponse]
    photos_hash: str


class ItemPatchResponse(ItemResponse):
    applied_fields: list[str]
    merged_over_newer_version: bool


def _item_response(item: Item, *, publishing: bool = False) -> ItemResponse:
    values = {name: getattr(item, name) for name in ItemResponse.model_fields if name not in {"photos_hash", "publishing"}}
    values["publishing"] = publishing
    values["listings"] = [
        ListingResponse(
            account_id=listing.account_id, ozon_status=listing.ozon_status,
            offer_id=listing.offer_id, ozon_product_id=listing.ozon_product_id,
            price_quarantine=state.get("price_quarantine") is True,
            restore_stage=listing.restore_stage, pending_offer_id=listing.pending_offer_id,
            last_task_id=listing.last_task_id, can_poll=bool((state.get("publication") or {}).get("task_id")),
            publication_error=state.get("message"), error_field=state.get("field"), error_details=state.get("details"),
            publication_warning=state.get("warning"), can_fallback=state.get("fallback") is True,
            observed_price=state.get("observed_price"),
        )
        for listing in item.listings for state in [listing.last_error_json or {}]
    ]
    values["photos"] = sorted(item.photos, key=lambda photo: (photo.sort_order, photo.id))
    book = item.book_details
    if book is not None and book.year is not None and normalize_book_year(book.year) is None:
        # Older imports could store years outside the API range. Normalize the response only.
        book_fields = {name: getattr(book, name) for name in BookFields.model_fields}
        book_fields["year"] = None
        values["book_details"] = book_fields
    return ItemResponse(photos_hash=compute_photos_hash(item.photos), **values)


def _item_stmt(*, include_deleted: bool = False):
    stmt = select(Item).options(selectinload(Item.book_details), selectinload(Item.photos), selectinload(Item.listings))
    return stmt if include_deleted else stmt.where(Item.deleted_at.is_(None))


async def _get_item(session: AsyncSession, item_id: str) -> Item:
    item = await session.scalar(_item_stmt().where(Item.id == item_id))
    if item is None:
        raise HTTPException(404, "Карточка не найдена")
    return item


def _item_error(exc: ItemNotFoundError | ItemDeletedError | ItemConflictError) -> HTTPException:
    if isinstance(exc, ItemConflictError):
        return HTTPException(
            409,
            detail={
                "reason": exc.reason,
                "current_version": exc.current_version,
                "conflicting_fields": exc.conflicting_fields,
            },
        )
    return HTTPException(404, "Карточка не найдена")


async def _replay_draft(session: AsyncSession, item_id: str, user_id: int, account_id: int) -> Item | None:
    item = await session.scalar(_item_stmt(include_deleted=True).where(Item.id == item_id))
    if item is None:
        return None
    if item.deleted_at is not None or item.created_by != user_id:
        raise HTTPException(404, "Карточка не найдена")
    try:
        require_item_account(item, account_id)
    except ItemConflictError as exc:
        raise _item_error(exc) from exc
    return item


@router.post("", response_model=ItemResponse, status_code=201)
async def create_item(body: ItemCreate, session: DbSession, user: CurrentUser) -> ItemResponse:
    draft_id = str(body.draft_id) if body.draft_id is not None else None
    user_id = user.id
    if draft_id is not None:
        await begin_immediate_if_sqlite(session)
        existing = await _replay_draft(session, draft_id, user_id, body.account_id)
        if existing is not None:
            return _item_response(existing)
    account = await session.get(OzonAccount, body.account_id)
    if account is None:
        raise HTTPException(404, "Кабинет Ozon не найден")
    profile = await session.get(CategoryProfile, body.category_code)
    if profile is None:
        raise HTTPException(422, "Категория не найдена")
    if not profile.is_active:
        raise HTTPException(422, "Категория отключена. Выберите активную категорию или включите её в настройках")

    now = utcnow()
    item = Item(
        id=draft_id, category_code=body.category_code, created_by=user_id, book_details=None, photos=[],
        listings=[OzonListing(account_id=body.account_id, ozon_status="draft")],
        shift_activity_at=now, created_at=now, updated_at=now,
    )
    session.add(item)
    try:
        await session.flush()
        reevaluate_item_soft_validations(item, profile, account)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if draft_id is None:
            raise
        existing = await _replay_draft(session, draft_id, user_id, body.account_id)
        if existing is None:
            raise
        return _item_response(existing)
    return _item_response(item)


@router.get("", response_model=list[ItemResponse])
async def list_items(
    request: Request, session: DbSession, account_id: Annotated[AccountId, Query()],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    draft_only: bool = False,
    shift_filter: Literal["today", "attention", "photos", "trash"] | None = None,
    since: Annotated[datetime | None, Query()] = None,
) -> list[ItemResponse]:
    listing = OzonListing.account_id == account_id
    if draft_only:
        listing &= OzonListing.ozon_status == "draft"
        listing &= OzonListing.ozon_product_id.is_(None)
    stmt = _item_stmt(include_deleted=shift_filter == "trash").where(Item.listings.any(listing))
    if shift_filter == "trash":
        stmt = stmt.where(Item.deleted_at.is_not(None))
    elif shift_filter == "attention":
        stmt = stmt.where(Item.workflow_status.in_(("draft", "review", "error")))
    elif shift_filter == "photos":
        stmt = stmt.where(Item.workflow_status == "ozon_needs_photos")
    elif shift_filter == "today":
        if since is not None and since.utcoffset() is None:
            raise HTTPException(422, "Передайте начало смены с часовым поясом")
        if since is None:
            timezone = ZoneInfo(request.app.state.settings.app_timezone)
            since = datetime.combine(utcnow().astimezone(timezone).date(), time.min, timezone)
        stmt = stmt.where(Item.shift_activity_at.is_not(None), Item.shift_activity_at >= since)
    if shift_filter == "today":
        stmt = stmt.order_by(Item.shift_activity_at.desc(), Item.id)
    else:
        stmt = stmt.order_by(Item.updated_at.desc(), Item.id)
    stmt = stmt.limit(limit).offset(offset)
    items = list(await session.scalars(stmt))
    active = await active_ozon_items(session, {item.id for item in items})
    return [_item_response(item, publishing=item.id in active) for item in items]


@router.get("/{item_id}", response_model=ItemResponse)
async def get_item(item_id: UUID, session: DbSession) -> ItemResponse:
    item = await _get_item(session, str(item_id))
    return _item_response(item, publishing=bool(await active_ozon_items(session, {item.id})))


@router.patch("/{item_id}", response_model=ItemPatchResponse)
async def patch_item_endpoint(
    item_id: UUID, body: ItemPatch, session: DbSession, expected_account_id: AccountId | None = None,
) -> ItemPatchResponse:
    dirty_fields = body.dirty_fields.model_dump(exclude_unset=True)
    category_code = dirty_fields.get("category_code")
    if category_code and await session.get(CategoryProfile, category_code) is None:
        raise HTTPException(422, "Категория не найдена")

    try:
        result = await patch_item(
            session, str(item_id), base_version=body.base_version, dirty_fields=dirty_fields,
            unlock_fields=body.unlock_fields, client_id=body.client_id,
            expected_account_id=expected_account_id,
        )
    except InvalidPatchFieldError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (ItemNotFoundError, ItemDeletedError, ItemConflictError) as exc:
        raise _item_error(exc) from exc
    return ItemPatchResponse(
        **_item_response(result.item).model_dump(),
        applied_fields=result.applied_fields,
        merged_over_newer_version=result.merged_over_newer_version,
    )


@router.post("/{item_id}/assign-sku", response_model=ItemResponse)
async def assign_item_sku(
    item_id: UUID, account_id: Annotated[AccountId, Query()], session: DbSession, user: CurrentUser,
) -> ItemResponse:
    try:
        await assign_sku_to_listing(
            session, item_id=str(item_id), account_id=account_id, user_id=user.id, draft_only=True,
        )
    except (ItemNotFoundError, ItemDeletedError) as exc:
        raise _item_error(exc) from exc
    except (SkuPoolNotConfiguredError, SkuPoolExhaustedError) as exc:
        raise HTTPException(409, "Забронируйте номера для этой категории в пуле Excel") from exc
    except SkuServiceError as exc:
        raise HTTPException(409, "Не удалось присвоить артикул. Проверьте кабинет, статус карточки и настройки формата") from exc
    return await get_item(item_id, session)


@router.post("/{item_id}/transfer", response_model=ItemResponse)
async def transfer_item(
    item_id: UUID, body: TransferRequest, session: DbSession, user: CurrentUser,
) -> ItemResponse:
    try:
        result = await transfer_draft_to_account(
            session, item_id=str(item_id), target_account_id=body.target_account_id, user_id=user.id,
            commit=False,
        )
    except (ItemNotFoundError, ItemDeletedError) as exc:
        raise _item_error(exc) from exc
    except SkuAccountNotFoundError as exc:
        raise HTTPException(404, "Кабинет Ozon не найден") from exc
    except SkuInvalidStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    item = await _get_item(session, str(item_id))
    if result.from_account_id != result.to_account_id:
        await invalidate_recognition(session, item, reason="Кабинет карточки изменился")
    await session.commit()
    return _item_response(item)


@router.post("/{item_id}/clone", response_model=ItemResponse, status_code=201)
async def clone_item(item_id: UUID, body: CloneRequest, session: DbSession, user: CurrentUser) -> ItemResponse:
    source, profile, account, _ = await _load_item_context_for_write(session, str(item_id))
    if source is None or source.deleted_at is not None:
        raise HTTPException(404, "Карточка не найдена")
    try:
        require_item_account(source, body.account_id)
    except ItemConflictError as exc:
        raise _item_error(exc) from exc
    if profile is None or account is None or len(source.listings) != 1:
        raise HTTPException(409, "Не удалось определить профиль карточки")

    draft_id = str(body.draft_id) if body.draft_id else None
    if draft_id:
        existing = await _replay_draft(session, draft_id, user.id, body.account_id)
        if existing is not None:
            if existing.field_meta_json.get("cloned_from") != source.id:
                raise HTTPException(409, "Идентификатор черновика уже используется")
            return _item_response(existing)

    if not profile.is_active:
        raise HTTPException(422, "Категория отключена. Выберите активную категорию или включите её в настройках")

    now = utcnow()
    item = Item(
        id=draft_id, category_code=source.category_code, created_by=user.id, book_details=None, photos=[], isbns=[],
        listings=[OzonListing(account_id=body.account_id, ozon_status="draft")],
        field_meta_json={"cloned_from": source.id},
        shift_activity_at=now, created_at=now, updated_at=now,
    )
    session.add(item)
    await session.flush()
    reevaluate_item_soft_validations(item, profile, account)
    fields = {name: _read_current_field_value(source, source.book_details, name) for name in body.copy_fields}
    if {"base_title", "title"}.intersection(fields):
        # PATCH will build the displayed title from the new item's defects.
        fields.pop("title", None)
        fields["base_title"] = source.base_title or build_title(
            source.title, False, effective_text_profile(profile, account) or profile,
        )
    if "extra_attributes_json" in fields:
        # Imported attributes may contain the Ozon ISBN and barcode in addition to the local BookDetails.
        fields["extra_attributes_json"] = {
            key: value for key, value in (fields["extra_attributes_json"] or {}).items() if key != "4184"
        }
    if fields:
        result = await patch_item(session, item.id, base_version=item.version, dirty_fields=fields, commit=False)
        item = result.item
    await session.commit()
    return _item_response(item)


@router.post("/{item_id}/prepare-restore", response_model=ItemResponse)
async def prepare_restore(item_id: UUID, body: PrepareRestoreRequest, session: DbSession) -> ItemResponse:
    source_id, target_id = str(item_id), str(body.target_item_id)
    if source_id == target_id:
        raise HTTPException(422, "Выберите архивную карточку")
    await lock_for_write(session, select(Item).where(Item.id.in_((source_id, target_id))).order_by(Item.id))
    source, _, _, _ = await _load_item_context_for_write(session, source_id)
    target, _, _, history = await _load_item_context_for_write(session, target_id)
    if source is None or target is None or target.deleted_at is not None:
        raise HTTPException(404, "Карточка не найдена")
    try:
        require_item_account(source, body.account_id)
        require_item_account(target, body.account_id)
    except ItemConflictError as exc:
        raise _item_error(exc) from exc
    if source.deleted_at is not None and source.field_meta_json.get("restore_target_id") == target_id:
        return _item_response(target)
    if source.deleted_at is not None or len(source.listings) != 1 or len(target.listings) != 1:
        raise HTTPException(409, "Карточки недоступны для восстановления")
    draft, archive = source.listings[0], target.listings[0]
    if (
        source.version != body.base_version or draft.ozon_status != "draft" or draft.ozon_product_id is not None
        or archive.ozon_status != "archived" or archive.ozon_product_id is None or archive.restore_stage != "none"
        or archive.pending_offer_id is not None or target.field_meta_json.get("restoration")
        or await _has_active_ozon_flight(session, source) or await _has_active_ozon_flight(session, target)
    ):
        raise HTTPException(409, "Карточки изменились или заняты. Обновите список.")

    fields = {
        name: getattr(source, name)
        for name in RESTORE_FIELDS
        if name in source.manual_locks_json or name in source.field_meta_json
    }
    if source.price is None and "price" not in source.manual_locks_json:
        fields.pop("price", None)
    fields["dimensions_include_packaging"] = True
    if "price" in fields:
        fields["old_price"] = calculate_old_price(fields["price"], archive.account)
    result = await patch_item(
        session, target_id, base_version=target.version, dirty_fields=fields,
        unlock_fields=["old_price"] if "price" in fields else [], commit=False,
    )
    target = result.item
    target_photos = list(target.photos)
    known_hashes = {photo.sha256 for photo in target_photos if photo.sha256}
    order = max((photo.sort_order for photo in target_photos), default=-1) + 1
    for photo in sorted(source.photos, key=lambda row: (row.sort_order, row.id)):
        if photo.photo_role == "ozon_remote" or (photo.sha256 and photo.sha256 in known_hashes):
            continue
        photo.item = target
        photo.sort_order = order
        photo.is_cover = order == 0
        order += 1
        if photo.sha256:
            known_hashes.add(photo.sha256)
    if any(photo.barcode_isbns_json for photo in target.photos):
        sync_photo_isbns(session, target, list(target.photos), history)

    meta = dict(target.field_meta_json)
    meta["restoration"] = {"source_item_id": source_id}
    for name in RESTORE_REVIEW_FIELDS:
        meta[name] = {**meta.get(name, {}), "status": "yellow", "restore_review": True}
    target.field_meta_json = meta
    target.workflow_status = "review"
    target.review_confirmed = False
    now = utcnow()
    target.updated_at = now
    target.shift_activity_at = now
    source = await soft_delete_item(session, source_id, commit=False)
    source.field_meta_json = {**source.field_meta_json, "restore_target_id": target_id}
    await session.commit()
    return _item_response(target)


@router.post("/{item_id}/restore-deleted", response_model=ItemResponse)
async def restore_from_trash(
    item_id: UUID, session: DbSession, account_id: Annotated[AccountId, Query()],
) -> ItemResponse:
    item, _, _, _ = await _load_item_context_for_write(session, str(item_id))
    if item is None:
        raise HTTPException(404, "Карточка не найдена")
    try:
        require_item_account(item, account_id)
        if item.field_meta_json.get("restore_target_id"):
            raise HTTPException(409, "Данные черновика уже перенесены в восстановление")
        item = await restore_deleted_item(session, str(item_id))
    except (ItemNotFoundError, ItemConflictError) as exc:
        raise _item_error(exc) from exc
    return _item_response(item)


@router.delete("/{item_id}", status_code=204)
async def delete_item(item_id: UUID, session: DbSession) -> None:
    try:
        await soft_delete_item(session, str(item_id))
    except (ItemNotFoundError, ItemConflictError) as exc:
        raise _item_error(exc) from exc


@router.post("/{item_id}/recognize", response_model=BackgroundJobResponse, status_code=202)
async def recognize_item(
    item_id: UUID, request: Request, session: DbSession, user: CurrentUser,
    expected_account_id: AccountId | None = None,
    mode: RecognitionMode = "keep_manual",
    repeat: bool = False,
) -> BackgroundJob:
    item, _, _, _ = await _load_item_context_for_write(session, str(item_id))
    if item is None or item.deleted_at is not None:
        raise HTTPException(404, "Карточка не найдена")
    try:
        require_item_account(item, expected_account_id)
    except ItemConflictError as exc:
        raise _item_error(exc) from exc
    if len(item.listings) != 1 or await _has_active_ozon_flight(session, item):
        raise HTTPException(409, "Карточка недоступна для распознавания")
    if item.workflow_status not in {"draft", "review", "error", "recognizing"}:
        raise HTTPException(409, "Распознавание доступно для черновика или карточки на проверке")

    photos_hash = compute_photos_hash(item.photos)
    snapshot = await session.get(ItemRawSnapshot, item.id)
    code = lookup_code(item, photos_hash, snapshot)
    if mode != "annotation" and not photos_hash and not code:
        raise HTTPException(422, "Загрузите фото или введите ISBN")
    if mode == "annotation" and not (item.base_title or item.title or item.book_details or item.annotation_plot):
        raise HTTPException(422, "Сначала заполните данные для аннотации")

    active_job = await session.scalar(
        select(BackgroundJob).where(
            BackgroundJob.item_id == item.id, BackgroundJob.job_type == "recognize_item",
            BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
        )
    )
    account_id = item.listings[0].account_id
    if active_job is not None:
        if active_job.payload_json.get("photos_hash") == photos_hash and active_job.account_id == account_id:
            if active_job.payload_json.get("mode", "keep_manual") != mode:
                raise HTTPException(409, "Уже выполняется другая операция распознавания")
            return active_job
        await cancel_active_item_jobs(session, item_id=item.id, job_type="recognize_item")

    if mode != "annotation" and not repeat and snapshot and snapshot.last_ai_photos_hash == photos_hash:
        previous_code = (snapshot.isbn_raw_json or {}).get("isbn")
        if photos_hash or (
            code is not None and isinstance(previous_code, str) and isbn_identity(code) == isbn_identity(previous_code)
        ):
            raise HTTPException(409, detail={"reason": "already_recognized", "photos_hash": photos_hash})

    previous = item.workflow_status
    if previous == "recognizing":
        previous = active_job.payload_json.get("previous_workflow_status", "draft") if active_job else "draft"

    job = await enqueue_job(
        session, job_type="recognize_item", item_id=item.id, account_id=account_id,
        triggered_by_user_id=user.id,
        payload={"photos_hash": photos_hash, "previous_workflow_status": previous,
                 "base_version": item.version, "mode": mode},
    )
    item.workflow_status = "recognizing"
    item.version += 1
    now = utcnow()
    item.updated_at = now
    item.shift_activity_at = now
    await session.commit()
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.notify()
    return job
