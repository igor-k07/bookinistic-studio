"""Authenticated local photo upload, movement, preview and removal."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from backend.api.auth import CurrentUser, DbSession
from backend.db.models import Item, ItemPhoto
from backend.services import media
from backend.services.item_patch import ItemConflictError, ItemNotFoundError

router = APIRouter(tags=["photos"])
ExpectedAccountId = Annotated[int, Query(gt=0, le=2_147_483_647)]


class PhotoResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    item_id: str | None
    local_path: str | None
    thumb_path: str | None
    ai_path: str | None
    remote_url: str | None
    photo_role: str
    slot_type: str | None
    sort_order: int
    taken_at: datetime | None
    sha256: str | None
    is_cover: bool


class PhotoMoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_item_id: UUID
    create_target: bool = False


def _photo_error(exc: media.MediaError | ItemConflictError | ItemNotFoundError) -> HTTPException:
    if isinstance(exc, ItemConflictError) and exc.reason == "account_changed":
        return HTTPException(409, {"reason": exc.reason})
    if isinstance(exc, ItemNotFoundError):
        return HTTPException(404, "Карточка не найдена")
    if isinstance(exc, media.PhotoNotFoundError):
        return HTTPException(404, str(exc))
    if isinstance(exc, media.InvalidPhotoError):
        return HTTPException(422, str(exc))
    return HTTPException(409, str(exc))


@router.post(
    "/api/items/{item_id}/photos",
    response_model=PhotoResponse,
    status_code=201,
    responses={200: {"model": PhotoResponse, "description": "Повторная загрузка снимка"}},
)
async def upload_photo(
    item_id: UUID, request: Request, response: Response, session: DbSession,
    file: Annotated[UploadFile, File()],
    expected_account_id: ExpectedAccountId | None = None,
) -> ItemPhoto:
    settings = request.app.state.settings
    try:
        photo, created = await media.ingest_photo(
            session, settings.resolved_data_dir, item_id=str(item_id), stream=file.file,
            timezone=ZoneInfo(settings.app_timezone),
            expected_account_id=expected_account_id,
        )
    except (media.MediaError, ItemConflictError, ItemNotFoundError) as exc:
        raise _photo_error(exc) from exc
    if not created:
        response.status_code = 200
    return photo


@router.post("/api/photos/{photo_id}/move", response_model=PhotoResponse)
async def move_photo(
    photo_id: UUID, body: PhotoMoveRequest, session: DbSession, user: CurrentUser,
    expected_account_id: ExpectedAccountId | None = None, expected_item_id: UUID | None = None,
) -> ItemPhoto:
    if body.create_target and (
        expected_account_id is None or expected_item_id is None
        or body.target_item_id == expected_item_id or body.target_item_id.version != 4
    ):
        raise HTTPException(422, "Для новой карточки укажите UUID черновика, исходную карточку и кабинет")
    try:
        return await media.move_photo(
            session, str(photo_id), str(body.target_item_id),
            expected_account_id=expected_account_id,
            expected_item_id=str(expected_item_id) if expected_item_id is not None else None,
            create_for_user=user.id if body.create_target else None,
        )
    except (media.MediaError, ItemConflictError, ItemNotFoundError) as exc:
        raise _photo_error(exc) from exc


@router.put("/api/photos/{photo_id}/cover", response_model=PhotoResponse)
async def set_cover(
    photo_id: UUID, session: DbSession,
    expected_account_id: ExpectedAccountId | None = None, expected_item_id: UUID | None = None,
) -> ItemPhoto:
    try:
        return await media.set_cover_photo(
            session, str(photo_id), expected_account_id=expected_account_id,
            expected_item_id=str(expected_item_id) if expected_item_id is not None else None,
        )
    except (media.MediaError, ItemConflictError, ItemNotFoundError) as exc:
        raise _photo_error(exc) from exc


@router.delete("/api/photos/{photo_id}", status_code=204)
async def delete_photo(
    photo_id: UUID, request: Request, session: DbSession,
    expected_account_id: ExpectedAccountId | None = None, expected_item_id: UUID | None = None,
) -> None:
    try:
        await media.delete_photo(
            session, request.app.state.settings.resolved_data_dir, str(photo_id),
            expected_account_id=expected_account_id,
            expected_item_id=str(expected_item_id) if expected_item_id is not None else None,
        )
    except (media.MediaError, ItemConflictError, ItemNotFoundError) as exc:
        raise _photo_error(exc) from exc


@router.get(
    "/api/photos/{photo_id}/file/{variant}",
    response_class=FileResponse,
    responses={200: {"content": {"image/jpeg": {}}}},
)
async def get_photo_file(
    photo_id: UUID, variant: media.PhotoVariant, request: Request, session: DbSession,
) -> FileResponse:
    photo = await session.scalar(
        select(ItemPhoto).join(Item).where(ItemPhoto.id == str(photo_id), Item.deleted_at.is_(None))
    )
    if photo is not None:
        path = media.resolve_photo_file(request.app.state.settings.resolved_data_dir, photo, variant)
        if path is not None and path.is_file():
            return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
    raise HTTPException(404, "Фото не найдено")
