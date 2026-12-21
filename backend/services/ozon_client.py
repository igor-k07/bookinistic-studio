"""Ozon Seller API transport for catalog, publication and SKU checks."""

from __future__ import annotations

from asyncio import sleep
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Any, Literal

import httpx

from backend.config import Settings
from backend.db.models import OzonAccount

CREDENTIAL_SLOTS = ("test", "main", "owner1", "owner2")
PRODUCT_BATCH_LIMIT = 1000
MAX_RETRY_WAIT_SECONDS = 10.0
BARCODE_GENERATE_PATH = "/v1/barcode/generate"
ROLES_PATH = "/v1/roles"
CATEGORY_TREE_PATH = "/v1/description-category/tree"
CATALOG_LIST_PATH = "/v3/product/list"
PRODUCT_INFO_PATH = "/v3/product/info/list"
PRODUCT_ATTRIBUTES_PATH = "/v4/product/info/attributes"
IMPORT_PATH = "/v3/product/import"
IMPORT_STATUS_PATH = "/v1/product/import/info"
UPDATE_PRICE_PATH = "/v1/product/import/prices"
STUDIO_METHODS = frozenset({
    CATALOG_LIST_PATH, PRODUCT_INFO_PATH, PRODUCT_ATTRIBUTES_PATH,
    IMPORT_PATH, IMPORT_STATUS_PATH, UPDATE_PRICE_PATH,
})
Visibility = Literal["ALL", "ARCHIVED"]
OzonRow = dict[str, Any]


@dataclass(frozen=True)
class OzonKeyAccess:
    expires_at: datetime | None
    methods: frozenset[str]
    role_names: frozenset[str]

    @property
    def supports_studio(self) -> bool:
        return STUDIO_METHODS <= self.methods

    @property
    def supports_barcode(self) -> bool:
        return BARCODE_GENERATE_PATH in self.methods

    @property
    def has_studio_roles(self) -> bool:
        required = {"product", "description category"}
        return required <= self.role_names <= required | {"barcode"}


class OzonError(RuntimeError):
    """Sanitized Ozon error that can be stored in a background job."""


class OzonCredentialsError(OzonError):
    pass


class OzonResponseError(OzonError):
    pass


class OzonHTTPError(OzonError):
    def __init__(self, path: str, status_code: int, *, detail: str = "") -> None:
        self.data: dict = {}
        self.status_code = status_code
        super().__init__(f"Ozon {path}: HTTP {status_code}" + (f". {detail}" if detail else ""))


@dataclass
class _RateLimit:
    retry_at: float = 0.0


# The worker and SKU checks can open separate clients for the same Ozon account.
_account_rate_limits: dict[str, _RateLimit] = {}


def env_names(slot: str) -> tuple[str, str]:
    prefix = f"OZON_{slot.upper()}"
    return f"{prefix}_CLIENT_ID", f"{prefix}_API_KEY"


def credential_slot(account: OzonAccount) -> str | None:
    for slot in CREDENTIAL_SLOTS:
        if env_names(slot) == (account.client_id_env, account.api_key_env):
            return slot
    return None


def _credentials(account: OzonAccount, settings: Settings) -> dict[str, str]:
    slot = credential_slot(account)
    if slot is None or (slot == "test") != account.is_test:
        raise OzonCredentialsError("Проверьте источник реквизитов кабинета")
    client_id_env, api_key_env = env_names(slot)
    client_id = getattr(settings, client_id_env.lower())
    api_key = getattr(settings, api_key_env.lower())
    if not client_id or not api_key:
        raise OzonCredentialsError("Укажите реквизиты кабинета в .env и перезапустите сервер")
    return {"Client-Id": client_id, "Api-Key": api_key}


def _rows(value: Any, path: str) -> list[OzonRow]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise OzonResponseError(f"Ozon {path}: неожиданный формат списка")
    return value


def _retry_after_seconds(value: str | None) -> float | None:
    value = value.strip() if value else ""
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return max(0.0, (until - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


def _retry_wait_error(path: str) -> OzonHTTPError:
    return OzonHTTPError(
        path, 429,
        detail=(
            "Пауза по Retry-After превышает доступное время ожидания "
            f"(до {MAX_RETRY_WAIT_SECONDS:g} с на запрос). Повторите попытку позже."
        ),
    )


class OzonClient:
    def __init__(self, http: httpx.AsyncClient, *, rate_limit: _RateLimit | None = None) -> None:
        self._http = http
        self._rate_limit = rate_limit if rate_limit is not None else _RateLimit()

    @classmethod
    @asynccontextmanager
    async def for_account(cls, account: OzonAccount, settings: Settings) -> AsyncIterator[OzonClient]:
        headers = _credentials(account, settings)
        rate_limit = _account_rate_limits.setdefault(headers["Client-Id"], _RateLimit())
        async with httpx.AsyncClient(
            base_url="https://api-seller.ozon.ru",
            headers=headers,
            timeout=10.0,
            transport=httpx.AsyncHTTPTransport(retries=1),
        ) as http:
            yield cls(http, rate_limit=rate_limit)

    async def _post(self, path: str, payload: OzonRow) -> OzonRow:
        mutation = path in {
            IMPORT_PATH, "/v1/product/unarchive", UPDATE_PRICE_PATH,
            "/v1/product/update/offer-id", BARCODE_GENERATE_PATH,
        }
        wait_budget = MAX_RETRY_WAIT_SECONDS
        backoff_until = 0.0
        for attempt in range(3):
            # Another response for this account can extend the pause while we sleep.
            while (delay := max(backoff_until, self._rate_limit.retry_at) - monotonic()) > 0:
                if delay > wait_budget:
                    raise _retry_wait_error(path)
                await sleep(delay)
                wait_budget -= delay
            try:
                response = await self._http.post(path, json=payload)
            except (httpx.RemoteProtocolError, httpx.ReadTimeout) as exc:
                if mutation or attempt == 2:
                    raise OzonError(f"Ozon {path}: {type(exc).__name__}") from None
            except httpx.RequestError as exc:
                raise OzonError(f"Ozon {path}: {type(exc).__name__}") from None
            else:
                if response.is_success:
                    try:
                        data = response.json()
                    except ValueError:
                        data = None
                    if not isinstance(data, dict):
                        raise OzonResponseError(f"Ozon {path}: ожидается объект JSON")
                    return data
                if response.status_code != 429:
                    error = OzonHTTPError(path, response.status_code)
                    if mutation and response.status_code in {400, 409, 422}:
                        try:
                            data = response.json()
                        except ValueError:
                            data = None
                        if isinstance(data, dict):
                            error.data = {k: data[k] for k in ("code", "message", "details", "errors") if k in data}
                    raise error
                retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
                if retry_after is not None:
                    now = monotonic()
                    self._rate_limit.retry_at = max(self._rate_limit.retry_at, now + retry_after)
                    if self._rate_limit.retry_at - now > wait_budget:
                        raise _retry_wait_error(path)
                if attempt == 2:
                    raise OzonHTTPError(path, response.status_code)
            backoff_until = monotonic() + 0.5 * 2**attempt
        raise AssertionError("unreachable")

    async def catalog_pages(self, visibility: Visibility) -> AsyncIterator[list[OzonRow]]:
        path = CATALOG_LIST_PATH
        cursor = ""
        seen_cursors: set[str] = set()
        while True:
            data = await self._post(path, {
                "filter": {"visibility": visibility}, "last_id": cursor, "limit": PRODUCT_BATCH_LIMIT,
            })
            result = data.get("result")
            if not isinstance(result, dict):
                raise OzonResponseError(f"Ozon {path}: отсутствует объект result")
            items = _rows(result.get("items"), path)
            if not items:
                return
            yield items
            cursor = result.get("last_id", "")
            if cursor == "":
                return
            if not isinstance(cursor, str) or cursor in seen_cursors:
                raise OzonResponseError(f"Ozon {path}: курсор не продвигается")
            seen_cursors.add(cursor)

    async def product_info(
        self, *, product_ids: Sequence[int] = (), offer_ids: Sequence[str] = (),
    ) -> list[OzonRow]:
        path = PRODUCT_INFO_PATH
        if bool(product_ids) == bool(offer_ids) or max(len(product_ids), len(offer_ids)) > PRODUCT_BATCH_LIMIT:
            raise ValueError("Укажите один список из 1–1000 product_id или offer_id")
        payload = {"product_id": list(product_ids)} if product_ids else {"offer_id": list(offer_ids)}
        return _rows((await self._post(path, payload)).get("items"), path)

    async def product_attributes(
        self, product_ids: Sequence[int], visibility: Visibility,
    ) -> list[OzonRow]:
        path = PRODUCT_ATTRIBUTES_PATH
        if len(product_ids) > PRODUCT_BATCH_LIMIT:
            raise ValueError(f"Укажите не более {PRODUCT_BATCH_LIMIT} product_id")
        if not product_ids:
            return []
        cursor = ""
        seen_cursors: set[str] = set()
        remaining = set(product_ids)
        items: list[OzonRow] = []
        while remaining:
            result = await self._post(path, {
                "filter": {"product_id": list(product_ids), "visibility": visibility},
                "limit": len(product_ids), "last_id": cursor,
            })
            page = _rows(result.get("result"), path)
            items.extend(page)
            remaining.difference_update(row.get("id") for row in page)
            cursor = result.get("last_id", "")
            if not page or cursor == "":
                break
            if not isinstance(cursor, str) or cursor in seen_cursors:
                raise OzonResponseError(f"Ozon {path}: курсор не продвигается")
            seen_cursors.add(cursor)
        return items

    async def category_tree(self) -> list[OzonRow]:
        data = await self._post(CATEGORY_TREE_PATH, {"language": "DEFAULT"})
        return _rows(data.get("result"), CATEGORY_TREE_PATH)

    async def category_attributes(self, category_id: int, type_id: int) -> list[OzonRow]:
        path = "/v1/description-category/attribute"
        data = await self._post(path, {
            "description_category_id": category_id, "type_id": type_id, "language": "DEFAULT",
        })
        return _rows(data.get("result"), path)

    async def dictionary_page(
        self,
        category_id: int,
        type_id: int,
        attribute_id: int,
        *,
        last_value_id: int = 0,
        limit: int = 200,
    ) -> tuple[list[OzonRow], bool]:
        path = "/v1/description-category/attribute/values"
        data = await self._post(path, {
            "description_category_id": category_id, "type_id": type_id,
            "attribute_id": attribute_id, "language": "DEFAULT",
            "last_value_id": last_value_id, "limit": limit,
        })
        return _rows(data.get("result"), path), bool(data.get("has_next", False))

    async def dictionary_pages(
        self, category_id: int, type_id: int, attribute_id: int,
    ) -> AsyncIterator[list[OzonRow]]:
        path = "/v1/description-category/attribute/values"
        cursor = 0
        while True:
            values, has_next = await self.dictionary_page(
                category_id, type_id, attribute_id, last_value_id=cursor, limit=2000,
            )
            if has_next:
                next_cursor = values[-1].get("id") if values else None
                if type(next_cursor) is not int or next_cursor <= cursor:
                    raise OzonResponseError(f"Ozon {path}: курсор не продвигается")
                cursor = next_cursor
            yield values
            if not has_next:
                return

    async def search_dictionary(
        self, category_id: int, type_id: int, attribute_id: int, text: str,
    ) -> list[OzonRow]:
        path = "/v1/description-category/attribute/values/search"
        data = await self._post(path, {
            "description_category_id": category_id, "type_id": type_id,
            "attribute_id": attribute_id, "language": "DEFAULT", "value": text, "limit": 50,
        })
        return _rows(data.get("result"), path)

    async def key_access(self) -> OzonKeyAccess:
        data = await self._post(ROLES_PATH, {})
        roles = _rows(data.get("roles"), ROLES_PATH)
        granted: set[str] = set()
        role_names: set[str] = set()
        for role in roles:
            methods = role.get("methods")
            if not isinstance(methods, list) or any(not isinstance(method, str) for method in methods):
                raise OzonResponseError(f"Ozon {ROLES_PATH}: отсутствует список методов")
            granted.update(methods)
            name = role.get("name")
            role_names.add(name.strip().casefold().replace("_", " ") if isinstance(name, str) else "")
        raw_expiry = data.get("expires_at")
        expires_at = None
        if isinstance(raw_expiry, str):
            try:
                parsed = datetime.fromisoformat(raw_expiry)
                if parsed.utcoffset() is not None:
                    expires_at = parsed.astimezone(timezone.utc)
            except (ValueError, OverflowError):
                pass
        return OzonKeyAccess(expires_at, frozenset(granted), frozenset(role_names))

    async def can_generate_barcode(self) -> bool:
        """Check the method grant without asking Ozon to create a barcode."""
        return (await self.key_access()).supports_barcode

    async def submit_product(self, product: OzonRow) -> OzonRow:
        return await self._post(IMPORT_PATH, {"items": [product]})

    async def import_status(self, task_id: int) -> OzonRow:
        return await self._post(IMPORT_STATUS_PATH, {"task_id": task_id})

    async def unarchive_product(self, product_id: int) -> OzonRow:
        return await self._post("/v1/product/unarchive", {"product_id": [product_id]})

    async def rename_product(self, old: str, new: str) -> OzonRow:
        return await self._post("/v1/product/update/offer-id", {
            "update_offer_id": [{"offer_id": old, "new_offer_id": new}],
        })

    async def update_price(self, price: OzonRow) -> OzonRow:
        return await self._post(UPDATE_PRICE_PATH, {"prices": [price]})

    async def generate_barcode(self, product_id: int) -> OzonRow:
        return await self._post(BARCODE_GENERATE_PATH, {"product_ids": [product_id]})
