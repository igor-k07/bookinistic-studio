"""Account-scoped catalog search and Ozon refresh operations."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import exists, select

from backend.api.auth import CurrentUser, DbSession
from backend.api.items import AccountId
from backend.api.jobs import BackgroundJobResponse
from backend.db.models import BackgroundJob, Item, ItemPhoto, OzonAccount, OzonListing
from backend.db.search import SearchRepository
from backend.db.session import begin_immediate_if_sqlite
from backend.services.item_patch import ACTIVE_JOB_STATUSES, OZON_BLOCKING_JOB_TYPES
from backend.services.ozon_client import OzonCredentialsError, OzonError
from backend.services.ozon_sync import PhotoCheckOutcome, check_photos
from backend.services.worker import DuplicateActiveJobError, enqueue_job

router = APIRouter(prefix="/api/catalog", tags=["catalog"])


class CatalogItem(BaseModel):
    id: str
    title: str | None
    offer_id: str | None
    workflow_status: str
    ozon_status: str
    cover_url: str | None
    can_check_photos: bool


class PhotoCheckResponse(BaseModel):
    outcome: PhotoCheckOutcome


@router.get("", response_model=list[CatalogItem])
async def search_catalog(
    session: DbSession, account_id: Annotated[AccountId, Query()],
    q: Annotated[str, Query(max_length=250)] = "",
    only_archived: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[CatalogItem]:
    ranked_ids = None
    if q.strip():
        hits = await SearchRepository(session).search(q, account_id=account_id, only_archived=only_archived, limit=limit)
        ranked_ids = [hit.item_id for hit in hits]
        if not ranked_ids:
            return []

    cover = (select(ItemPhoto.remote_url)
             .where(ItemPhoto.item_id == Item.id, ItemPhoto.remote_url.is_not(None))
             .order_by(ItemPhoto.is_cover.desc(), ItemPhoto.sort_order, ItemPhoto.id)
             .limit(1).correlate(Item).scalar_subquery())
    local_cover = (
        select(ItemPhoto.id).where(ItemPhoto.item_id == Item.id, ItemPhoto.thumb_path.is_not(None))
        .order_by(ItemPhoto.is_cover.desc(), ItemPhoto.sort_order, ItemPhoto.id)
        .limit(1).correlate(Item).scalar_subquery()
    )
    has_active_ozon_job = exists(
        select(1).where(
            BackgroundJob.item_id == Item.id,
            BackgroundJob.job_type.in_((*OZON_BLOCKING_JOB_TYPES, "ozon_poll_task")),
            BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
        )
    )
    stmt = select(
        Item.id, Item.title, OzonListing.offer_id, Item.workflow_status,
        OzonListing.ozon_status, cover.label("cover_url"), OzonListing.ozon_product_id,
        local_cover.label("local_cover_id"),
        OzonListing.restore_stage, OzonListing.pending_offer_id,
        has_active_ozon_job.label("has_active_ozon_job"),
    ).join(OzonListing).where(Item.deleted_at.is_(None), OzonListing.account_id == account_id)
    if only_archived:
        stmt = stmt.where(OzonListing.ozon_status == "archived")
    if ranked_ids is None:
        stmt = stmt.order_by(Item.updated_at.desc(), Item.id).limit(limit)
    else:
        stmt = stmt.where(Item.id.in_(ranked_ids))

    items = {
        row.id: CatalogItem(
            id=row.id, title=row.title, offer_id=row.offer_id, workflow_status=row.workflow_status,
            ozon_status=row.ozon_status,
            cover_url=f"/api/photos/{row.local_cover_id}/file/thumb" if row.local_cover_id else row.cover_url,
            can_check_photos=(
                row.workflow_status == "ozon_needs_photos" and row.ozon_status == "active"
                and row.ozon_product_id is not None
                and row.restore_stage in (None, "none")
                and not row.pending_offer_id
                and not row.has_active_ozon_job
            ),
        )
        for row in (await session.execute(stmt)).all()
    }
    return list(items.values()) if ranked_ids is None else [items[item_id] for item_id in ranked_ids if item_id in items]


@router.post("/sync", response_model=BackgroundJobResponse, status_code=202)
async def refresh_catalog(
    request: Request, session: DbSession, user: CurrentUser, account_id: Annotated[AccountId, Query()],
) -> BackgroundJob:
    await begin_immediate_if_sqlite(session)
    if await session.get(OzonAccount, account_id) is None:
        raise HTTPException(404, "Кабинет Ozon не найден")

    active_sync = select(BackgroundJob).where(
        BackgroundJob.account_id == account_id, BackgroundJob.item_id.is_(None),
        BackgroundJob.job_type == "ozon_catalog_sync", BackgroundJob.status.in_(ACTIVE_JOB_STATUSES),
    )
    job = await session.scalar(active_sync)
    if job is None:
        try:
            job = await enqueue_job(
                session, job_type="ozon_catalog_sync", account_id=account_id,
                triggered_by_user_id=user.id, payload={"mode": "quick"},
            )
        except DuplicateActiveJobError:
            job = await session.scalar(active_sync)
            if job is None:
                raise HTTPException(409, "Предыдущая синхронизация завершилась. Повторите обновление.")
    await session.commit()
    worker = getattr(request.app.state, "worker", None)
    if worker is not None:
        worker.notify()
    return job


@router.post("/{item_id}/check-photos", response_model=PhotoCheckResponse)
async def check_catalog_photos(
    item_id: UUID, request: Request, session: DbSession, account_id: Annotated[AccountId, Query()],
) -> PhotoCheckResponse:
    await session.rollback()  # Close the authentication read before calling Ozon.
    try:
        outcome = await check_photos(
            request.app.state.session_factory, request.app.state.settings, str(item_id), account_id,
        )
    except OzonCredentialsError as exc:
        raise HTTPException(409, "Проверьте реквизиты кабинета Ozon") from exc
    except OzonError as exc:
        raise HTTPException(502, "Не удалось получить фото из Ozon. Повторите проверку позже.") from exc
    return PhotoCheckResponse(outcome=outcome)
