"""Exercise the actual SDK request with an in-memory HTTP transport and SQLite."""

from __future__ import annotations

import asyncio
import json
import secrets
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from backend.config import Settings
from backend.db.models import AiUsageLog
from backend.services import ai_adapter
from backend.services.ai_adapter import (
    AiAdapter,
    AiAdapterError,
    AiDailyLimitError,
    AiInvalidResponseError,
    RecognitionResult,
)
from backend.tests.factories import DbEnv

_RESULT = {
    "attributes": {
        "base_title": "Тестовое издание",
        "authors": [],
        "publisher": None,
        "year": 1985,
        "pages": None,
        "pages_breakdown": [],
        "print_run": None,
        "binding": None,
        "series": None,
        "translators": [],
        "illustrators": [],
        "language": None,
        "genre": None,
        "age_restriction": None,
        "media_attributes": [],
    },
    "text_isbns": [],
    "annotation_plot": None,
    "suggested_defects": [],
    "warnings": [],
}


@pytest.fixture
def ai_settings() -> Settings:
    return Settings(
        _env_file=None,
        ai_api_key=secrets.token_urlsafe(),
        ai_base_url="https://recognition.example/v1",
        ai_proxy_url="socks5h://localhost:1080",
        ai_model="test-vision-model",
        app_timezone="Europe/Moscow",
        ai_daily_request_limit=10,
    )


@pytest.fixture
def mock_transport(monkeypatch: pytest.MonkeyPatch):
    def install(handler):
        client_options = []

        def client(**kwargs):
            client_options.append(kwargs.copy())
            kwargs.pop("proxy")
            return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(ai_adapter, "AsyncClient", client)
        return client_options

    return install


def _completion(result=_RESULT) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "test-completion",
            "object": "chat.completion",
            "created": 1,
            "model": "test-vision-model",
            "usage": {"prompt_tokens": 23, "completion_tokens": 12, "total_tokens": 35, "cost": 0.001},
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": json.dumps(result)},
            }],
        },
    )


async def _usage_rows(db_env: DbEnv) -> list[AiUsageLog]:
    async with db_env[1]() as session:
        rows = await session.scalars(select(AiUsageLog).order_by(AiUsageLog.id))
        return list(rows)


async def test_structured_request_with_images_and_isolated_proxy(
    db_env: DbEnv, ai_settings: Settings, mock_transport, monkeypatch: pytest.MonkeyPatch,
) -> None:
    image = "data:image/jpeg;base64,AA=="
    monkeypatch.setenv("HTTPS_PROXY", "http://global-proxy.example")

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://recognition.example/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {ai_settings.ai_api_key}"
        body = json.loads(request.content)
        assert body["model"] == ai_settings.ai_model
        assert "price" in body["messages"][0]["content"]
        assert body["messages"][1]["content"] == [
            {"type": "text", "text": "Распознай издание"},
            {"type": "image_url", "image_url": {"url": image}},
        ]
        assert body["response_format"]["type"] == "json_schema"
        schema_options = body["response_format"]["json_schema"]
        assert schema_options["strict"] is True
        schema = schema_options["schema"]
        assert schema == RecognitionResult.model_json_schema()
        assert "price" not in json.dumps(schema)
        assert not schema["additionalProperties"]
        assert not schema["$defs"]["RecognitionAttributes"]["additionalProperties"]
        return _completion()

    options = mock_transport(respond)
    adapter = AiAdapter(db_env[1], ai_settings)
    result = await adapter.recognize("Распознай издание", [image])
    assert result.attributes.year == 1985
    assert options[0]["proxy"] == ai_settings.ai_proxy_url
    assert options[0]["trust_env"] is False
    row, = await _usage_rows(db_env)
    assert (row.model, row.status) == (ai_settings.ai_model, "success")
    assert (row.prompt_tokens, row.completion_tokens, row.estimated_cost_usd) == (23, 12, 0.001)


@pytest.mark.parametrize("nested", [False, True])
async def test_gateway_cannot_return_price(
    db_env: DbEnv, ai_settings: Settings, mock_transport, nested: bool,
) -> None:
    result = {**_RESULT, "attributes": {**_RESULT["attributes"]}}
    (result["attributes"] if nested else result)["price"] = 1234
    mock_transport(lambda _: _completion(result))

    with pytest.raises(AiInvalidResponseError):
        await AiAdapter(db_env[1], ai_settings).recognize("Распознай издание")
    row, = await _usage_rows(db_env)
    assert (row.status, row.prompt_tokens, row.completion_tokens) == ("invalid_response", 23, 12)


@pytest.mark.parametrize("base_url", ["", "  ", "/v1", "ftp://recognition.example/v1"])
async def test_invalid_base_url_is_rejected_before_transport(
    db_env: DbEnv, ai_settings: Settings, mock_transport, base_url: str,
) -> None:
    ai_settings.ai_base_url = base_url
    options = mock_transport(lambda _: pytest.fail("The adapter contacted the provider"))

    with pytest.raises(AiAdapterError, match="AI_BASE_URL"):
        await AiAdapter(db_env[1], ai_settings).recognize("Распознай издание")

    assert options == []
    assert await _usage_rows(db_env) == []


@pytest.mark.parametrize("usage", ["unavailable", {"prompt_tokens": "unavailable", "completion_tokens": 12}])
async def test_invalid_usage_keeps_valid_result(
    db_env: DbEnv, ai_settings: Settings, mock_transport, usage: str | dict[str, object],
) -> None:
    body = _completion().json()
    body["usage"] = usage
    mock_transport(lambda _: httpx.Response(200, json=body))

    result = await AiAdapter(db_env[1], ai_settings).recognize("Распознай издание")

    assert result.attributes.year == 1985
    row, = await _usage_rows(db_env)
    assert row.status == "success"
    assert row.prompt_tokens == 0
    assert row.completion_tokens == (12 if isinstance(usage, dict) else 0)


@pytest.mark.parametrize("choices", [[None], [{}], [{"finish_reason": "stop", "message": None}]])
async def test_invalid_choice_is_logged_as_invalid_response(
    db_env: DbEnv, ai_settings: Settings, mock_transport, choices: list[object],
) -> None:
    body = _completion().json()
    body["choices"] = choices
    mock_transport(lambda _: httpx.Response(200, json=body))

    with pytest.raises(AiInvalidResponseError):
        await AiAdapter(db_env[1], ai_settings).recognize("Распознай издание")

    row, = await _usage_rows(db_env)
    assert row.status == "invalid_response"


@pytest.mark.parametrize(
    ("outcomes", "limit", "expected_error", "delays"),
    [
        (["network", 429, 200], 3, None, [2, 5]),
        ([503, 429, 429], 10, AiAdapterError, [2, 5]),
        ([401], 10, AiAdapterError, []),
        ([429], 1, AiDailyLimitError, [2]),
    ],
)
async def test_retries_and_budget_per_attempt(
    db_env: DbEnv, ai_settings: Settings, mock_transport, monkeypatch: pytest.MonkeyPatch,
    outcomes, limit, expected_error, delays,
) -> None:
    remaining = iter(outcomes)

    def respond(request: httpx.Request) -> httpx.Response:
        outcome = next(remaining)
        if outcome == "network":
            raise httpx.ReadTimeout("timeout", request=request)
        if outcome == 200:
            return _completion()
        return httpx.Response(outcome, json={"error": {"message": "provider details"}})

    async def sleep(_: float) -> None:
        rows = await _usage_rows(db_env)
        assert rows[-1].status == "failed"

    # Patch only the sleep used by the adapter, leaving SDK and worker timing intact.
    patched_sleep = AsyncMock(side_effect=sleep)
    monkeypatch.setattr(ai_adapter, "sleep", patched_sleep)
    mock_transport(respond)
    ai_settings.ai_daily_request_limit = limit
    adapter = AiAdapter(db_env[1], ai_settings)
    if expected_error is None:
        await adapter.recognize("Распознай издание")
    else:
        with pytest.raises(expected_error) as caught:
            await adapter.recognize("Распознай издание")
        assert "provider details" not in str(caught.value)

    assert [call.args[0] for call in patched_sleep.await_args_list] == delays
    assert [row.status for row in await _usage_rows(db_env)] == [
        "success" if outcome == 200 else "failed" for outcome in outcomes
    ]


async def test_quota_is_atomic_and_resets_at_local_midnight(
    db_env: DbEnv, ai_settings: Settings, mock_transport, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Both attempts on either side of Moscow midnight are on the same UTC date.
    now = datetime(2026, 12, 9, 20, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(ai_adapter, "utcnow", lambda: now)
    entered_provider = asyncio.Event()
    release_provider = asyncio.Event()

    async def respond(_: httpx.Request) -> httpx.Response:
        entered_provider.set()
        await release_provider.wait()
        return _completion()

    mock_transport(respond)
    ai_settings.ai_daily_request_limit = 1
    first_adapter = AiAdapter(db_env[1], ai_settings)
    second_adapter = AiAdapter(db_env[1], ai_settings)
    first = asyncio.create_task(first_adapter.recognize("Первый запрос"))
    try:
        await asyncio.wait_for(entered_provider.wait(), timeout=2)
        assert [row.status for row in await _usage_rows(db_env)] == ["reserved"]
        with pytest.raises(AiDailyLimitError):
            await asyncio.wait_for(second_adapter.recognize("Второй запрос"), timeout=2)
    finally:
        release_provider.set()
        await first

    now += timedelta(seconds=1)
    await second_adapter.recognize("Запрос после полуночи")
    assert [row.status for row in await _usage_rows(db_env)] == ["success", "success"]
