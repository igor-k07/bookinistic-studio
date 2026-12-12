"""Authenticated dictionary review, explicit retry, autocomplete and selection."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.api.auth import DbSession
from backend.api.items import AccountId
from backend.services import dictionaries
from backend.services.dictionary_fields import DictionaryReview
from backend.services.dictionary_matching import Candidate
from backend.services.ozon_client import OzonCredentialsError, OzonError

router = APIRouter(prefix="/api/dictionaries/{item_id}", tags=["dictionaries"])
OzonId = Annotated[int, Field(gt=0, le=2**63 - 1)]


class ReviewResponse(BaseModel):
    version: int
    dictionaries: DictionaryReview


class DictionaryChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    attribute_id: OzonId
    index: int = Field(ge=0)
    dictionary_value_id: OzonId


async def _run(session: DbSession, action, *args, **kwargs):
    await session.rollback()  # Close the authentication read before any network request.
    try:
        return await action(*args, **kwargs)
    except dictionaries.UnknownItem as exc:
        raise HTTPException(404, "Карточка не найдена") from exc
    except dictionaries.ReviewConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OzonCredentialsError as exc:
        raise HTTPException(409, "Проверьте реквизиты кабинета Ozon") from exc
    except OzonError as exc:
        raise HTTPException(502, "Не удалось проверить справочник Ozon. Повторите позже.") from exc


@router.post("/resolve")
async def resolve_dictionaries(
    request: Request, session: DbSession, item_id: UUID, account_id: AccountId,
    recheck: OzonId | None = None,
) -> ReviewResponse:
    """Проверить поля карточки. recheck — ID атрибута для кнопки «Проверить снова»."""
    version, review = await _run(
        session, dictionaries.resolve_item, request.app.state.session_factory, request.app.state.settings,
        str(item_id), account_id, recheck=recheck,
    )
    return ReviewResponse(version=version, dictionaries=review)


@router.get("/search")
async def search_dictionary(
    request: Request, session: DbSession, item_id: UUID, account_id: AccountId,
    attribute_id: OzonId, q: Annotated[str, Query(max_length=512)] = "",
) -> list[Candidate]:
    """Поиск в Ozon для ручного выбора без изменения карточки."""
    return await _run(
        session, dictionaries.search, request.app.state.session_factory, request.app.state.settings,
        str(item_id), account_id, attribute_id, q,
    )


@router.post("/select")
async def select_dictionary_value(
    request: Request, session: DbSession, item_id: UUID, account_id: AccountId, body: DictionaryChoice,
) -> ReviewResponse:
    """Сохранить выбор для конкретной позиции списка и запомнить синоним."""
    version, review = await _run(
        session, dictionaries.select_value, request.app.state.session_factory, str(item_id), account_id,
        **body.model_dump(),
    )
    return ReviewResponse(version=version, dictionaries=review)


@router.post("/replace", status_code=204)
async def replace_dictionary_value(
    request: Request, session: DbSession, item_id: UUID, account_id: AccountId, body: DictionaryChoice,
) -> None:
    """Set a card value and its Ozon ID without recording a synonym."""
    await _run(
        session, dictionaries.replace_value, request.app.state.session_factory, str(item_id), account_id,
        **body.model_dump(),
    )
