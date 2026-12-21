"""Authenticated account, catalog profile, and Excel pool settings."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import copy
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.api.auth import AdminUser, DbSession, require_same_origin, require_user
from backend.api.settings.ozon_binding import build_ozon_binding_router
from backend.api.settings.schemas import (
    AccountCreate,
    AccountResponse,
    AccountValues,
    AttributeResponse,
    CategoryCreate,
    CategoryDuplicate,
    CategoryResponse,
    CategoryStatusUpdate,
    CategoryValues,
    PoolReservation,
    SettingsError,
    ShiftSummary,
    SkuMinDigitsPoolBlocker,
)
from backend.db.models import CategoryProfile, OzonAccount, OzonCategoryAttribute, SkuCounter
from backend.db.session import lock_for_write
from backend.services.ozon_binding import validate_profile_binding_on_save
from backend.services.ozon_key_status import KeyStatus
from backend.services.ozon_sku_check import OzonSkuChecker, credential_slot, env_names
from backend.services.sku.errors import (
    InvalidSkuPrefixError,
    SkuAccountNotFoundError,
    SkuCategoryNotFoundError,
    SkuConflictError,
    SkuPoolRemainderExistsError,
    SkuServiceError,
)
from backend.services.sku.formatting import (
    SKU_PREVIOUS_PREFIXES,
    SKU_SEPARATOR_FIELDS,
    SKU_SEPARATORS,
    resolve_sku_prefix,
)
from backend.services.sku.pool import get_sku_pool_state, reserve_sku_pool
from backend.services.sku.summary import build_shift_sku_summary
from backend.services.sku.types import RemoteSkuChecker, SkuPoolState


def invalid_fields(errors: list) -> HTTPException:
    # Never echo rejected input, including a credential pasted in the wrong field.
    known_fields = (
        AccountCreate.model_fields.keys()
        | CategoryCreate.model_fields.keys()
        | CategoryDuplicate.model_fields.keys()
        | CategoryStatusUpdate.model_fields.keys()
        | PoolReservation.model_fields.keys()
    )
    fields = ", ".join(dict.fromkeys(
        part for error in errors for part in error["loc"][:2] if part in known_fields
    ))
    detail = f"Проверьте значения полей ({fields})" if fields else "Проверьте сочетание значений"
    return HTTPException(422, detail)


class SettingsRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def route(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                raise invalid_fields(exc.errors()) from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return route


router = APIRouter(
    prefix="/api/settings",
    tags=["settings"],
    dependencies=[Depends(require_user), Depends(require_same_origin)],
    route_class=SettingsRoute,
    responses={
        401: {"model": SettingsError, "description": "Требуется сессия"},
        403: {"model": SettingsError, "description": "Доступ запрещён"},
        422: {"model": SettingsError, "description": "Недопустимые параметры"},
    },
)

AccountId = Annotated[int, Path(gt=0, le=2_147_483_647)]
CatalogId = Annotated[int, Path(gt=0, le=2**53 - 1)]


def category_overrides(account: OzonAccount) -> dict[str, dict] | None:
    raw = account.profile_overrides_json
    if raw is None:
        return None

    # The SKU service has also accepted legacy direct prefixes and a sku_codes map.
    legacy = raw.get("sku_codes")
    overrides = {category: {"sku_code": code} for category, code in legacy.items()} if isinstance(legacy, dict) else {}
    for category, value in raw.items():
        if category != "sku_codes" and value is not None:
            current = overrides.setdefault(category, {})
            if isinstance(value, dict):
                current.update({
                    key: entry for key, entry in value.items() if key != SKU_PREVIOUS_PREFIXES
                })
                if current.get("sku_code") is None and isinstance(legacy, dict) and legacy.get(category) is not None:
                    current["sku_code"] = legacy.get(category)
            else:
                current["sku_code"] = value
    return {category: fields for category, fields in overrides.items() if fields}


def account_response(account: OzonAccount) -> AccountResponse:
    values = {field: getattr(account, field) for field in AccountValues.model_fields}
    values["profile_overrides_json"] = category_overrides(account)
    return AccountResponse(
        **values, id=account.id, code=account.code, is_test=account.is_test,
        credential_slot=credential_slot(account),
    )


def apply_values(target: object, values: dict) -> None:
    for field, value in values.items():
        setattr(target, field, value)


def resolve_prefixes(
    account: OzonAccount, profiles: list[CategoryProfile],
) -> dict[str, tuple[str, str, str]]:
    prefixes = {}
    for profile in profiles:
        try:
            prefixes[profile.category_code] = resolve_sku_prefix(account, profile)
        except InvalidSkuPrefixError:
            raise HTTPException(
                422, f"Проверьте префикс и разделители категории «{profile.display_name}» "
                     f"в кабинете {account.code}. Коды и разделители должны занимать до 40 символов",
            ) from None
    return prefixes


def validate_account_profiles(
    account: OzonAccount, profiles: list[CategoryProfile]
) -> dict[str, dict] | None:
    overrides = category_overrides(account) or {}
    if overrides.keys() - {profile.category_code for profile in profiles}:
        raise HTTPException(422, "Переопределения должны использовать внутренние коды категорий")
    normalized_overrides = {}
    for profile in profiles:
        override = overrides.get(profile.category_code)
        if override is not None:
            if "sku_min_digits" in override:
                raise HTTPException(
                    422,
                    "Минимальное число цифр задаётся только в общем профиле категории",
                )
            category_fields = {key: value for key, value in override.items() if key not in SKU_SEPARATOR_FIELDS}
            separators = {key: override[key] for key in SKU_SEPARATOR_FIELDS if key in override}
            if any(value not in SKU_SEPARATORS for value in separators.values()):
                raise HTTPException(422, f"Недопустимый разделитель артикула категории «{profile.display_name}»")
            if category_fields.get("sku_code") is None:
                category_fields.pop("sku_code", None)
            data = CategoryValues.model_validate(profile).model_dump()
            try:
                validated = CategoryValues.model_validate(data | category_fields)
            except ValidationError as exc:
                raise invalid_fields(exc.errors()) from None
            normalized = validated.model_dump()
            if "field_rules_json" in override:
                normalized["field_rules_json"] = {
                    key: rule.model_dump(exclude_unset=True)
                    for key, rule in validated.field_rules_json.items()
                }
            normalized_overrides[profile.category_code] = {
                **{key: normalized[key] for key in category_fields}, **separators,
            }

    prefixes = [category_prefix for _, category_prefix, _ in resolve_prefixes(account, profiles).values()]
    if len(set(prefixes)) != len(prefixes):
        raise HTTPException(409, f"Префиксы категорий повторяются в кабинете {account.code}")
    return normalized_overrides if account.profile_overrides_json is not None else None


def previous_prefixes(account: OzonAccount) -> dict[str, list[str]]:
    return {
        category: fields[SKU_PREVIOUS_PREFIXES]
        for category, fields in (account.profile_overrides_json or {}).items()
        if isinstance(fields, dict) and SKU_PREVIOUS_PREFIXES in fields
    }


async def remember_sku_formats(
    session: DbSession,
    account: OzonAccount,
    profiles: list[CategoryProfile],
    before: dict[str, tuple[str, str, str]],
    history: dict[str, list[str]],
) -> None:
    after = resolve_prefixes(account, profiles)
    changed = [key for key, (_, _, prefix) in after.items() if prefix != before[key][2]]
    if changed:
        await check_reserved_prefixes(session, account.id, changed)
        for category in changed:
            history[category] = list(dict.fromkeys([*history.get(category, []), before[category][2]]))

    if history:
        overrides = category_overrides(account) or {}
        for category, prefixes in history.items():
            overrides.setdefault(category, {})[SKU_PREVIOUS_PREFIXES] = prefixes
        account.profile_overrides_json = overrides


async def check_reserved_prefixes(session: DbSession, account_id: int, changed: list[str]) -> None:
    stmt = select(SkuCounter.category_code).where(
        SkuCounter.account_id == account_id,
        SkuCounter.category_code.in_(changed),
        SkuCounter.pool_mode_enabled.is_(True),
        SkuCounter.pool_end > SkuCounter.last_number,
    ).order_by(SkuCounter.category_code)
    blocked_codes = (await session.scalars(stmt)).all()
    if blocked_codes:
        raise HTTPException(409, detail={
            "code": "sku_pool_active",
            "category_codes": list(blocked_codes),
            "message": "В категории есть действующий пул Excel. Используйте остаток перед сменой префикса или разделителей",
        })


async def active_pool_blockers(
    session: DbSession,
    category_codes: list[str],
    *,
    lock: bool = False,
) -> dict[str, list[SkuMinDigitsPoolBlocker]]:
    if not category_codes:
        return {}
    stmt = (
        select(SkuCounter, OzonAccount)
        .join(OzonAccount, SkuCounter.account_id == OzonAccount.id)
        .where(
            SkuCounter.category_code.in_(category_codes),
            SkuCounter.pool_mode_enabled.is_(True),
            SkuCounter.pool_start.is_not(None),
            SkuCounter.pool_end.is_not(None),
            SkuCounter.pool_end > SkuCounter.last_number,
        )
        .order_by(OzonAccount.id, SkuCounter.category_code)
    )
    rows = (await lock_for_write(session, stmt)).all() if lock else (await session.execute(stmt)).all()
    grouped: dict[str, list[SkuMinDigitsPoolBlocker]] = {}
    for counter, account in rows:
        if counter.pool_start is None or counter.pool_end is None:
            continue
        rem_start = max(counter.last_number + 1, counter.pool_start)
        remaining = counter.pool_end - rem_start + 1
        if remaining <= 0:
            continue
        grouped.setdefault(counter.category_code, []).append(
            SkuMinDigitsPoolBlocker(
                account_id=account.id,
                account_code=account.code,
                account_name=account.name,
                remaining_count=remaining,
            )
        )
    return grouped


async def locked_profiles(session: DbSession) -> list[CategoryProfile]:
    result = await lock_for_write(session, select(CategoryProfile).order_by(CategoryProfile.category_code))
    return list(result.scalars())


@router.get("/accounts", response_model=list[AccountResponse])
async def list_accounts(session: DbSession) -> list[AccountResponse]:
    accounts = await session.scalars(select(OzonAccount).order_by(OzonAccount.id))
    return [account_response(account) for account in accounts]


@router.get("/ozon-key-status", response_model=dict[int, KeyStatus])
async def list_ozon_key_statuses(request: Request, session: DbSession, admin: AdminUser) -> dict[int, KeyStatus]:
    account_ids = await session.scalars(select(OzonAccount.id))
    monitor = request.app.state.ozon_key_monitor
    return {account_id: monitor.status(account_id) for account_id in account_ids}


@router.post("/accounts/{account_id}/check-connection", response_model=KeyStatus)
async def check_ozon_connection(
    account_id: AccountId, request: Request, session: DbSession, admin: AdminUser,
) -> KeyStatus:
    account = await session.get(OzonAccount, account_id)
    if account is None:
        raise HTTPException(404, "Кабинет не найден")
    # Release the transaction used to load the admin and account before calling Ozon.
    session.expunge(account)
    await session.rollback()
    return await request.app.state.ozon_key_monitor.check(account)


@router.post("/accounts", response_model=AccountResponse, status_code=201)
async def create_account(body: AccountCreate, session: DbSession, admin: AdminUser) -> AccountResponse:
    profiles = await locked_profiles(session)
    accounts = list(await session.scalars(select(OzonAccount)))
    if any(account.code == body.code for account in accounts):
        raise HTTPException(409, "Кабинет с таким кодом уже существует")
    if any(credential_slot(account) == body.credential_slot for account in accounts):
        raise HTTPException(409, "Этот комплект реквизитов уже привязан к кабинету")
    client_id_env, api_key_env = env_names(body.credential_slot)
    account = OzonAccount(
        **body.model_dump(exclude={"credential_slot"}),
        client_id_env=client_id_env,
        api_key_env=api_key_env,
        is_test=body.credential_slot == "test",
    )
    account.profile_overrides_json = validate_account_profiles(account, profiles)
    session.add(account)
    try:
        await session.commit()
    except IntegrityError:
        raise HTTPException(409, "Кабинет с таким кодом уже существует") from None
    return account_response(account)


@router.put("/accounts/{account_id}", response_model=AccountResponse)
async def update_account(
    account_id: AccountId, body: AccountValues, session: DbSession, admin: AdminUser
) -> AccountResponse:
    profiles = await locked_profiles(session)
    stmt = select(OzonAccount).where(OzonAccount.id == account_id)
    account = (await lock_for_write(session, stmt)).scalar_one_or_none()
    if account is None:
        raise HTTPException(404, "Кабинет не найден")
    before = resolve_prefixes(account, profiles)
    history = previous_prefixes(account)
    apply_values(account, body.model_dump())
    account.profile_overrides_json = validate_account_profiles(account, profiles)
    await remember_sku_formats(session, account, profiles, before, history)
    await session.commit()
    return account_response(account)


@router.get("/categories", response_model=list[CategoryResponse])
async def list_categories(session: DbSession) -> list[CategoryProfile]:
    stmt = select(CategoryProfile).order_by(CategoryProfile.category_code)
    return list(await session.scalars(stmt))


@router.get(
    "/categories/sku-pool-blockers",
    response_model=dict[str, list[SkuMinDigitsPoolBlocker]],
)
async def list_category_sku_pool_blockers(
    session: DbSession,
) -> dict[str, list[SkuMinDigitsPoolBlocker]]:
    codes = list(await session.scalars(select(CategoryProfile.category_code).order_by(CategoryProfile.category_code)))
    return await active_pool_blockers(session, codes)


async def _validate_new_category(
    session: DbSession,
    existing_profiles: list[CategoryProfile],
    new_profile: CategoryProfile,
) -> None:
    if any(profile.category_code == new_profile.category_code for profile in existing_profiles):
        raise HTTPException(409, "Категория с таким кодом уже существует")
    accounts = list(
        (await lock_for_write(session, select(OzonAccount).order_by(OzonAccount.id))).scalars()
    )
    all_profiles = [*existing_profiles, new_profile]
    if not accounts and any(profile.sku_code == new_profile.sku_code for profile in existing_profiles):
        raise HTTPException(409, "Префикс артикула уже используется другой категорией")
    for account in accounts:
        validate_account_profiles(account, all_profiles)


@router.post("/categories", response_model=CategoryResponse, status_code=201)
async def create_category(
    body: CategoryCreate, session: DbSession, admin: AdminUser,
) -> CategoryProfile:
    profiles = await locked_profiles(session)
    profile = CategoryProfile(
        **body.model_dump(),
        sku_previous_min_digits_json=None,
    )
    await _validate_new_category(session, profiles, profile)
    binding_errors = await validate_profile_binding_on_save(session, profile)
    if binding_errors:
        raise HTTPException(422, "; ".join(binding_errors[:3]))
    session.add(profile)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Категория с таким кодом уже существует") from None
    return profile


@router.post("/categories/{category_code}/duplicate", response_model=CategoryResponse, status_code=201)
async def duplicate_category(
    category_code: str, body: CategoryDuplicate, session: DbSession, admin: AdminUser,
) -> CategoryProfile:
    profiles = await locked_profiles(session)
    source = next((profile for profile in profiles if profile.category_code == category_code), None)
    if source is None:
        raise HTTPException(404, "Категория не найдена")
    copied_values = copy.deepcopy(CategoryValues.model_validate(source).model_dump())
    copied_values["display_name"] = body.display_name
    copied_values["sku_code"] = body.sku_code
    copied_values["is_active"] = True
    clone = CategoryProfile(
        category_code=body.category_code,
        sku_previous_min_digits_json=None,
        **copied_values,
    )
    await _validate_new_category(session, profiles, clone)
    session.add(clone)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Категория с таким кодом уже существует") from None
    return clone


@router.patch("/categories/{category_code}/status", response_model=CategoryResponse)
async def update_category_status(
    category_code: str, body: CategoryStatusUpdate, session: DbSession, admin: AdminUser,
) -> CategoryProfile:
    profiles = await locked_profiles(session)
    profile = next((profile for profile in profiles if profile.category_code == category_code), None)
    if profile is None:
        raise HTTPException(404, "Категория не найдена")
    profile.is_active = body.is_active
    await session.commit()
    return profile


@router.put("/categories/{category_code}", response_model=CategoryResponse)
async def update_category(
    category_code: str, body: CategoryValues, session: DbSession, admin: AdminUser
) -> CategoryProfile:
    profiles = await locked_profiles(session)
    profile = next((profile for profile in profiles if profile.category_code == category_code), None)
    if profile is None:
        raise HTTPException(404, "Категория не найдена")
    accounts = list(
        (await lock_for_write(session, select(OzonAccount).order_by(OzonAccount.id))).scalars()
    )
    before = {account.id: resolve_prefixes(account, profiles) for account in accounts}
    values = body.model_dump()
    if "is_active" not in body.model_fields_set:
        values["is_active"] = profile.is_active
    if "sku_min_digits" not in body.model_fields_set:
        values["sku_min_digits"] = profile.sku_min_digits
    if "annotation_defect_warning" not in body.model_fields_set:
        values["annotation_defect_warning"] = profile.annotation_defect_warning
    if "field_rules_by_pair" not in body.epoch_rules_json.model_fields_set:
        # Older clients send ranges and default without the per-pair settings.
        values["epoch_rules_json"]["field_rules_by_pair"] = (profile.epoch_rules_json or {}).get(
            "field_rules_by_pair", {},
        )
    old_min_digits = profile.sku_min_digits
    if values["sku_min_digits"] != old_min_digits:
        blockers = (await active_pool_blockers(session, [category_code], lock=True)).get(category_code, [])
        if blockers:
            cabinets = ", ".join(
                f"{item.account_name} ({item.account_code}, остаток {item.remaining_count} шт.)"
                for item in blockers
            )
            noun = "кабинете" if len(blockers) == 1 else "кабинетах"
            raise HTTPException(
                409,
                f"В категории «{profile.display_name}» есть действующий пул Excel в {noun}: {cabinets}. "
                "Израсходуйте остаток перед сменой минимума цифр",
            )
        profile.sku_previous_min_digits_json = list(
            dict.fromkeys([*(profile.sku_previous_min_digits_json or []), old_min_digits])
        )
    apply_values(profile, values)
    binding_errors = await validate_profile_binding_on_save(session, profile)
    if binding_errors:
        raise HTTPException(422, "; ".join(binding_errors[:3]))
    for account in accounts:
        validate_account_profiles(account, profiles)
        await remember_sku_formats(session, account, profiles, before[account.id], previous_prefixes(account))
    await session.commit()
    return profile


@router.get("/attributes/{ozon_category_id}/{ozon_type_id}", response_model=list[AttributeResponse])
async def list_attributes(
    ozon_category_id: CatalogId, ozon_type_id: CatalogId, session: DbSession
) -> list[OzonCategoryAttribute]:
    stmt = select(OzonCategoryAttribute).where(
        OzonCategoryAttribute.ozon_category_id == ozon_category_id,
        OzonCategoryAttribute.ozon_type_id == ozon_type_id,
    ).order_by(OzonCategoryAttribute.is_required.desc(), OzonCategoryAttribute.name, OzonCategoryAttribute.attribute_id)
    return list(await session.scalars(stmt))


def sku_checker(request: Request) -> RemoteSkuChecker:
    return OzonSkuChecker(request.app.state.settings)


def pool_error(exc: SkuServiceError) -> HTTPException:
    if isinstance(exc, (SkuAccountNotFoundError, SkuCategoryNotFoundError)):
        return HTTPException(404, "Кабинет или категория не найдены")
    if isinstance(exc, SkuConflictError):
        offers = ", ".join(dict.fromkeys(conflict.offer_id for conflict in exc.conflicts[:5]))
        return HTTPException(409, f"В диапазоне есть занятые артикулы ({offers})")
    if isinstance(exc, SkuPoolRemainderExistsError):
        return HTTPException(409, "У пула есть остаток. Продлите диапазон с его следующего номера")
    return HTTPException(422, "Проверьте параметры пула и префиксы артикулов")


@router.get("/accounts/{account_id}/pools/{category_code}", response_model=SkuPoolState)
async def get_pool(account_id: AccountId, category_code: str, session: DbSession) -> SkuPoolState:
    try:
        return await get_sku_pool_state(session, account_id=account_id, category_code=category_code)
    except SkuServiceError as exc:
        raise pool_error(exc) from None


@router.post("/accounts/{account_id}/pools/{category_code}", response_model=SkuPoolState)
async def reserve_pool(
    account_id: AccountId,
    category_code: str,
    body: PoolReservation,
    session: DbSession,
    checker: Annotated[RemoteSkuChecker, Depends(sku_checker)],
) -> SkuPoolState:
    try:
        return await reserve_sku_pool(
            session,
            account_id=account_id,
            category_code=category_code,
            count=body.count,
            start_number=body.start_number,
            remote_checker=checker,
        )
    except SkuServiceError as exc:
        raise pool_error(exc) from None


@router.get("/accounts/{account_id}/shift-summary", response_model=ShiftSummary)
async def shift_summary(
    account_id: AccountId, request: Request, session: DbSession, shift_date: date | None = None
) -> ShiftSummary:
    try:
        summary = await build_shift_sku_summary(
            session, account_id=account_id, shift_date=shift_date,
            timezone_name=request.app.state.settings.app_timezone,
        )
    except SkuServiceError as exc:
        raise pool_error(exc) from None
    return ShiftSummary(shift_date=summary.shift_date, text=summary.text)


router.include_router(build_ozon_binding_router(SettingsRoute))
