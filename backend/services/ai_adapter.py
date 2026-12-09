"""OpenAI-compatible recognition with an isolated transport and a daily request budget."""

from __future__ import annotations

from asyncio import CancelledError, sleep
from collections.abc import Sequence
from datetime import UTC, datetime, time, timedelta
from json import JSONDecodeError
from sys import float_info
from zoneinfo import ZoneInfo

from httpx import URL, AsyncClient, InvalidURL
from openai import APIConnectionError, APIError, APIStatusError, AsyncOpenAI
from openai.types import CompletionUsage
from openai.types.chat import ChatCompletion, ChatCompletionContentPartParam, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings
from backend.db.models import AiUsageLog, utcnow
from backend.db.session import begin_immediate_if_sqlite, is_postgresql

_RETRY_DELAYS_SECONDS = (2, 5)
_SYSTEM_PROMPT = (
    "Извлеки данные об экземпляре из фото и переданной справки. "
    "Никогда не определяй, не предлагай и не возвращай цену или поле price. "
    "Не додумывай сюжет или неизвестные сведения. Для неизвестных данных верни null, "
    "для списков без найденных значений используй пустой список."
)


class MediaAttribute(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attribute_id: int
    values: list[str]


class RecognitionAttributes(BaseModel):
    """Fields the model can propose based on the photos and context."""

    model_config = ConfigDict(extra="forbid", strict=True)

    base_title: str | None
    authors: list[str]
    publisher: str | None
    year: int | None
    pages: int | None
    pages_breakdown: list[int]
    print_run: int | None
    binding: str | None
    series: str | None
    translators: list[str]
    illustrators: list[str]
    language: str | None
    genre: str | None
    age_restriction: str | None
    media_attributes: list[MediaAttribute]


class RecognitionResult(BaseModel):
    """Validated combined Vision/LLM response."""

    model_config = ConfigDict(extra="forbid", strict=True)

    attributes: RecognitionAttributes
    text_isbns: list[str]
    annotation_plot: str | None
    suggested_defects: list[str]
    warnings: list[str]


class AiAdapterError(RuntimeError):
    """Safe error to surface in a background job."""


class AiDailyLimitError(AiAdapterError):
    """No more attempts are allowed until the next local day."""


class AiInvalidResponseError(AiAdapterError):
    """The provider did not produce a valid recognition result."""


class AiAdapter:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._timezone = ZoneInfo(settings.app_timezone)

    async def recognize(
        self,
        prompt: str,
        image_urls: Sequence[str] = (),
        *,
        item_id: str | None = None,
    ) -> RecognitionResult:
        """Send one multimodal request, accepting image URLs or inline data URLs."""
        api_key = self._settings.ai_api_key.strip()
        if not api_key:
            raise AiAdapterError("Укажите AI_API_KEY в .env.")
        try:
            base_url = URL(self._settings.ai_base_url.strip())
        except InvalidURL:
            raise AiAdapterError("Укажите корректный AI_BASE_URL в .env.") from None
        if base_url.scheme not in ("http", "https") or not base_url.host:
            raise AiAdapterError("Укажите полный HTTP(S)-адрес провайдера в AI_BASE_URL.")

        content: list[ChatCompletionContentPartParam] = [{"type": "text", "text": prompt}]
        content.extend(
            {"type": "image_url", "image_url": {"url": url}}
            for url in image_urls
        )
        try:
            transport = AsyncClient(
                proxy=self._settings.ai_proxy_url.strip() or None,
                trust_env=False,
                timeout=90.0,
            )
        except (ValueError, ImportError):
            raise AiAdapterError("Не удалось настроить AI_PROXY_URL.") from None

        retry_delays = iter(_RETRY_DELAYS_SECONDS)
        async with transport, AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            http_client=transport,
            max_retries=0,
        ) as client:
            while True:
                try:
                    return await self._attempt(client, content, item_id)
                except APIError as exc:
                    delay = next(retry_delays, None)
                    if delay is None or not _is_retryable(exc):
                        detail = (
                            f"HTTP {exc.status_code}" if isinstance(exc, APIStatusError)
                            else type(exc).__name__
                        )
                        raise AiAdapterError(f"Ошибка запроса к ИИ ({detail}).") from None
                await sleep(delay)

    async def _attempt(
        self,
        client: AsyncOpenAI,
        content: list[ChatCompletionContentPartParam],
        item_id: str | None,
    ) -> RecognitionResult:
        usage_id = await self._reserve_attempt(item_id)
        usage: CompletionUsage | None = None
        status = "failed"
        try:
            completion = await client.chat.completions.create(
                model=self._settings.ai_model,
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": content},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "recognition_result",
                        "strict": True,
                        "schema": RecognitionResult.model_json_schema(),
                    },
                },
            )
            if not isinstance(completion, ChatCompletion):
                raise AiInvalidResponseError("ИИ вернул ответ в неподдерживаемом формате.")
            if isinstance(completion.usage, CompletionUsage):
                usage = completion.usage
            result = _read_recognition_result(completion)
            status = "success"
            return result
        except AiInvalidResponseError:
            status = "invalid_response"
            raise
        except JSONDecodeError:
            status = "invalid_response"
            raise AiInvalidResponseError("ИИ вернул некорректный JSON.") from None
        except CancelledError:
            status = "cancelled"
            raise
        finally:
            await self._finish_attempt(usage_id, status, usage)

    async def _reserve_attempt(self, item_id: str | None) -> int:
        async with self._session_factory.begin() as session:
            await begin_immediate_if_sqlite(session)
            if is_postgresql(session):
                # The quota also needs a lock when no usage rows exist for the day.
                await session.execute(text("LOCK TABLE ai_usage_log IN SHARE ROW EXCLUSIVE MODE"))

            now = utcnow()
            local_date = now.astimezone(self._timezone).date()
            start = datetime.combine(local_date, time.min, self._timezone).astimezone(UTC)
            end = datetime.combine(
                local_date + timedelta(days=1), time.min, self._timezone,
            ).astimezone(UTC)
            result = await session.execute(
                select(func.count()).select_from(AiUsageLog).where(
                    AiUsageLog.created_at >= start,
                    AiUsageLog.created_at < end,
                ),
            )
            if result.scalar_one() >= self._settings.ai_daily_request_limit:
                raise AiDailyLimitError(
                    f"Дневной лимит ИИ ({self._settings.ai_daily_request_limit}) исчерпан. "
                    f"Новый день начинается в 00:00 ({self._timezone.key}).",
                )
            attempt = AiUsageLog(
                item_id=item_id, model=self._settings.ai_model, status="reserved", created_at=now,
            )
            session.add(attempt)
            await session.flush()
            return attempt.id

    async def _finish_attempt(
        self,
        usage_id: int,
        status: str,
        usage: CompletionUsage | None,
    ) -> None:
        # Some gateways include the USD charge in usage.cost.
        cost = (usage.model_extra or {}).get("cost") if usage else None
        async with self._session_factory.begin() as session:
            await session.execute(
                update(AiUsageLog).where(AiUsageLog.id == usage_id).values(
                    status=status,
                    prompt_tokens=_token_count(getattr(usage, "prompt_tokens", None)),
                    completion_tokens=_token_count(getattr(usage, "completion_tokens", None)),
                    estimated_cost_usd=(
                        cost if type(cost) in (float, int) and 0 <= cost <= float_info.max
                        else 0.0
                    ),
                ),
            )


def _token_count(value: object) -> int:
    # Keep counters representable by the PostgreSQL Integer columns as well.
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else 0


def _read_recognition_result(completion: ChatCompletion) -> RecognitionResult:
    error_message = "Ответ ИИ не соответствует схеме распознавания."
    choices = getattr(completion, "choices", None)
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Choice):
        raise AiInvalidResponseError(error_message)
    choice = choices[0]
    message = getattr(choice, "message", None)
    if (
        getattr(choice, "finish_reason", None) != "stop"
        or not isinstance(message, ChatCompletionMessage)
        or message.refusal
        or not isinstance(message.content, str)
        or not message.content
    ):
        raise AiInvalidResponseError(error_message)
    try:
        return RecognitionResult.model_validate_json(message.content)
    except ValidationError:
        raise AiInvalidResponseError(error_message) from None


def _is_retryable(exc: APIError) -> bool:
    return isinstance(exc, APIConnectionError) or (
        isinstance(exc, APIStatusError) and (exc.status_code == 429 or 500 <= exc.status_code < 600)
    )
