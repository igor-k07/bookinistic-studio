"""PIN login, session checks, and employee administration."""

from __future__ import annotations

import hmac
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import User
from backend.db.session import (
    begin_immediate_if_sqlite,
    for_update_if_supported,
    get_db_session,
)
from backend.services.auth import (
    SESSION_COOKIE,
    SESSION_LIFETIME_SECONDS,
    issue_session,
    session_user_id,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])
users_router = APIRouter(prefix="/api/users", tags=["users"])

DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SessionToken = Annotated[
    str | None,
    Depends(APIKeyCookie(name=SESSION_COOKIE, auto_error=False)),
]
MAX_USER_ID = 2_147_483_647


class EmployeeChoice(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class EmployeeResponse(EmployeeChoice):
    role: Literal["manager", "owner", "admin"]
    is_active: bool


class LoginRequest(BaseModel):
    pin: SecretStr
    user_id: int = Field(gt=0, le=MAX_USER_ID)


class EmployeeCreateRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


async def require_user(request: Request, token: SessionToken, session: DbSession) -> User:
    if token:
        user_id = session_user_id(request.app.state.signing_key, token)
        if user_id is not None:
            user = await session.get(User, user_id)
            if user is not None and user.is_active:
                return user

    raise HTTPException(status_code=401, detail="Войдите в приложение")


CurrentUser = Annotated[User, Depends(require_user)]


def require_admin(user: CurrentUser) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="Требуются права администратора")
    return user


AdminUser = Annotated[User, Depends(require_admin)]


def require_same_origin(request: Request) -> None:
    # Browser requests to the app (including through Vite's proxy) are same-origin.
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        raise HTTPException(status_code=403, detail="Запрос с другого сайта запрещён")


@router.get("/employees", response_model=list[EmployeeChoice])
async def login_choices(response: Response, session: DbSession) -> list[User]:
    response.headers["Cache-Control"] = "no-store"
    stmt = select(User).where(User.is_active.is_(True)).order_by(User.name, User.id)
    return list(await session.scalars(stmt))


@router.post("/login", response_model=EmployeeResponse, dependencies=[Depends(require_same_origin)])
async def login(
    body: LoginRequest, request: Request, response: Response, session: DbSession
) -> User:
    pin = request.app.state.settings.app_pin
    if not pin:
        raise HTTPException(status_code=503, detail="Укажите APP_PIN в .env и перезапустите сервер")
    if not hmac.compare_digest(body.pin.get_secret_value().encode("utf-8"), pin.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Неверный PIN")

    user = await session.get(User, body.user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Сотрудник недоступен")

    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        SESSION_COOKIE,
        issue_session(request.app.state.signing_key, user.id),
        max_age=SESSION_LIFETIME_SECONDS,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
    )
    return user


@router.get("/me", response_model=EmployeeResponse)
async def current_user(response: Response, user: CurrentUser) -> User:
    response.headers["Cache-Control"] = "no-store"
    return user


@router.post("/logout", status_code=204, dependencies=[Depends(require_same_origin)])
async def logout(request: Request, response: Response) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="strict",
    )


@users_router.get("", response_model=list[EmployeeResponse])
async def list_employees(response: Response, session: DbSession, admin: AdminUser) -> list[User]:
    response.headers["Cache-Control"] = "no-store"
    return list(await session.scalars(select(User).order_by(User.name, User.id)))


@users_router.post(
    "", response_model=EmployeeResponse, status_code=201,
    dependencies=[Depends(require_same_origin)],
)
async def create_employee(body: EmployeeCreateRequest, session: DbSession, admin: AdminUser) -> User:
    user = User(name=body.name)
    session.add(user)
    await session.commit()
    return user


@users_router.delete("/{user_id}", status_code=204, dependencies=[Depends(require_same_origin)])
async def deactivate_employee(
    user_id: Annotated[int, Path(gt=0, le=MAX_USER_ID)],
    session: DbSession,
    admin: AdminUser,
) -> None:
    # Serialize account deactivations, including two admins deactivating each other.
    await begin_immediate_if_sqlite(session)
    stmt = select(User).where(User.id.in_((admin.id, user_id))).order_by(User.id)
    locked_stmt = for_update_if_supported(stmt, session).execution_options(
        populate_existing=True
    )
    users = {user.id: user for user in await session.scalars(locked_stmt)}
    if not users[admin.id].is_active:
        raise HTTPException(status_code=401, detail="Войдите в приложение")
    if user_id == admin.id:
        raise HTTPException(status_code=409, detail="Нельзя деактивировать свой профиль")
    user = users.get(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")

    user.is_active = False
    await session.commit()
