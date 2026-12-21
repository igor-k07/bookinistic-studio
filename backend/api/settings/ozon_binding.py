"""Settings API endpoints for browsing Ozon categories/types, syncing attributes, and validating bindings."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from backend.api.auth import AdminUser, DbSession
from backend.api.settings.schemas import AttributeResponse, FieldRule, OzonId
from backend.db.models import OzonAccount
from backend.services.ozon_binding import (
    AttributeDictionaryValuesResponse,
    BindingCompatibilityReport,
    OzonCategoryTypeResponse,
    check_binding_compatibility,
    list_attribute_values,
    search_category_types,
    sync_pair_attributes,
)
from backend.services.ozon_client import OzonCredentialsError, OzonError

AccountId = Annotated[int, Query(gt=0, le=2_147_483_647)]
CatalogId = Annotated[int, Path(gt=0, le=2**53 - 1)]
JsonObject = dict[str, JsonValue]


class BindingCompatibilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ozon_category_id: OzonId
    ozon_type_id: OzonId
    constants_json: JsonObject = Field(default_factory=dict)
    fallbacks_json: JsonObject = Field(default_factory=dict)
    field_rules_json: dict[str, FieldRule] = Field(default_factory=dict)
    verify_remote: bool = True


async def _load_account_and_release(session: DbSession, account_id: int) -> OzonAccount:
    account = await session.get(OzonAccount, account_id)
    if account is None:
        raise HTTPException(404, "Кабинет Ozon не найден")
    session.expunge(account)
    await session.rollback()
    return account


def _ozon_http_error(exc: OzonError, fallback_message: str) -> HTTPException:
    if isinstance(exc, OzonCredentialsError):
        return HTTPException(409, str(exc))
    return HTTPException(502, fallback_message)


def build_ozon_binding_router(route_class) -> APIRouter:
    router = APIRouter(prefix="/ozon", route_class=route_class)

    @router.get("/category-types", response_model=list[OzonCategoryTypeResponse])
    async def get_ozon_category_types(
        request: Request,
        session: DbSession,
        account_id: AccountId,
        q: Annotated[str, Query(max_length=200)] = "",
        description_category_id: Annotated[int | None, Query(gt=0, le=2**53 - 1)] = None,
        type_id: Annotated[int | None, Query(gt=0, le=2**53 - 1)] = None,
        include_disabled: bool = False,
        refresh: bool = False,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
    ) -> list[OzonCategoryTypeResponse]:
        account = await _load_account_and_release(session, account_id)
        try:
            return await search_category_types(
                account,
                request.app.state.settings,
                q=q,
                description_category_id=description_category_id,
                type_id=type_id,
                include_disabled=include_disabled,
                refresh=refresh,
                limit=limit,
            )
        except OzonError as exc:
            raise _ozon_http_error(
                exc, "Не удалось загрузить справочник категорий Ozon. Повторите попытку позже.",
            ) from None

    @router.post(
        "/attributes/{ozon_category_id}/{ozon_type_id}/sync",
        response_model=list[AttributeResponse],
    )
    async def sync_ozon_attributes(
        ozon_category_id: CatalogId,
        ozon_type_id: CatalogId,
        request: Request,
        session: DbSession,
        admin: AdminUser,
        account_id: AccountId,
    ) -> list:
        account = await _load_account_and_release(session, account_id)
        try:
            return await sync_pair_attributes(
                request.app.state.session_factory,
                request.app.state.settings,
                account,
                ozon_category_id,
                ozon_type_id,
            )
        except OzonError as exc:
            raise _ozon_http_error(
                exc, "Не удалось загрузить характеристики выбранного типа Ozon. Повторите попытку позже.",
            ) from None

    @router.get(
        "/attributes/{ozon_category_id}/{ozon_type_id}/{attribute_id}/values",
        response_model=AttributeDictionaryValuesResponse,
    )
    async def get_ozon_attribute_values(
        ozon_category_id: CatalogId,
        ozon_type_id: CatalogId,
        attribute_id: CatalogId,
        request: Request,
        session: DbSession,
        account_id: AccountId,
        q: Annotated[str, Query(max_length=200)] = "",
        refresh: bool = False,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
    ) -> AttributeDictionaryValuesResponse:
        account = await _load_account_and_release(session, account_id)
        try:
            return await list_attribute_values(
                request.app.state.session_factory,
                request.app.state.settings,
                account,
                ozon_category_id,
                ozon_type_id,
                attribute_id,
                q=q,
                refresh=refresh,
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except OzonError as exc:
            raise _ozon_http_error(
                exc, "Не удалось загрузить допустимые значения справочника Ozon. Повторите попытку позже.",
            ) from None

    @router.post("/check-compatibility", response_model=BindingCompatibilityReport)
    async def check_ozon_binding_compatibility(
        body: BindingCompatibilityRequest,
        request: Request,
        session: DbSession,
        admin: AdminUser,
        account_id: Annotated[int | None, Query(gt=0, le=2_147_483_647)] = None,
    ) -> BindingCompatibilityReport:
        account = None
        if account_id is not None:
            account = await _load_account_and_release(session, account_id)
        else:
            await session.rollback()
        try:
            return await check_binding_compatibility(
                request.app.state.session_factory,
                request.app.state.settings,
                account,
                body.ozon_category_id,
                body.ozon_type_id,
                constants=body.constants_json,
                fallbacks=body.fallbacks_json,
                field_rules={k: v.model_dump() for k, v in body.field_rules_json.items()},
                verify_remote=body.verify_remote and account is not None,
            )
        except OzonError as exc:
            raise _ozon_http_error(
                exc, "Не удалось проверить совместимость значений со справочником Ozon. Повторите попытку позже.",
            ) from None

    return router

