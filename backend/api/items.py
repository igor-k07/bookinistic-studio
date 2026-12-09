"""Draft CRUD and recognition queue entry points for the employee session."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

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
from backend.db.models import BackgroundJob, CategoryProfile, Item, ItemRawSnapshot, OzonAccount, OzonListing, utcnow
from backend.db.session import begin_immediate_if_sqlite
from backend.services.isbn import isbn_identity
from backend.services.item_patch import (
    ACTIVE_JOB_STATUSES,
    InvalidPatchFieldError,
    ItemConflictError,
    ItemDeletedError,
    ItemNotFoundError,
    compute_photos_hash,
    patch_item,
    reevaluate_item_soft_validations,
    soft_delete_item,
)
from backend.services.item_patch.storage import (
    _has_active_ozon_flight,
    _load_item_context_for_write,
    require_item_account,
)
from backend.services.recognition import RecognitionMode, lookup_code
from backend.services.sku import SkuAccountNotFoundError, SkuInvalidStateError, transfer_draft_to_account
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


class ListingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_id: int
    ozon_status: str
    offer_id: str | None
    ozon_product_id: int | None


class ItemResponse(ItemFields):
    id: str
    version: int
    created_by: int | None
    created_at: datetime
    updated_at: datetime
    workflow_status: str
    manual_locks_json: list[str]
    field_meta_json: dict[str, Any]
    book_details: BookFields | None
    listings: list[ListingResponse]
    photos: list[PhotoResponse]
    photos_hash: str


class ItemPatchResponse(ItemResponse):
    applied_fields: list[str]
    merged_over_newer_version: bool


def _item_response(item: Item) -> ItemResponse:
    values = {name: getattr(item, name) for name in ItemResponse.model_fields if name != "photos_hash"}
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

    item = Item(
        id=draft_id, category_code=body.category_code, created_by=user_id, book_details=None, photos=[],
        listings=[OzonListing(account_id=body.account_id, ozon_status="draft")],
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
    session: DbSession, account_id: Annotated[AccountId, Query()],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    draft_only: bool = False,
) -> list[ItemResponse]:
    listing = OzonListing.account_id == account_id
    if draft_only:
        listing &= OzonListing.ozon_status == "draft"
        listing &= OzonListing.ozon_product_id.is_(None)
    stmt = _item_stmt().where(Item.listings.any(listing)).order_by(Item.updated_at.desc(), Item.id).limit(limit).offset(offset)
    return [_item_response(item) for item in await session.scalars(stmt)]


@router.get("/{item_id}", response_model=ItemResponse)
async def get_item(item_id: UUID, session: DbSession) -> ItemResponse:
    return _item_response(await _get_item(session, str(item_id)))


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
    item.updated_at = utcnow()
    await session.commit()
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.notify()
    return job
