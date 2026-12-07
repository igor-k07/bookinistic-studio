"""Read-only Ozon lookup used before reserving an Excel SKU range."""

from __future__ import annotations

from collections.abc import Sequence

import httpx
from fastapi import HTTPException

from backend.config import Settings
from backend.db.models import OzonAccount
from backend.services.sku.formatting import parse_ozon_info_list_matches
from backend.services.sku.types import RemoteSkuMatch

CREDENTIAL_SLOTS = ("test", "main", "owner1", "owner2")


def env_names(slot: str) -> tuple[str, str]:
    prefix = f"OZON_{slot.upper()}"
    return f"{prefix}_CLIENT_ID", f"{prefix}_API_KEY"


def credential_slot(account: OzonAccount) -> str | None:
    for slot in CREDENTIAL_SLOTS:
        if env_names(slot) == (account.client_id_env, account.api_key_env):
            return slot
    return None


class OzonSkuChecker:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def find_existing_offer_ids(
        self, *, account: OzonAccount, offer_ids: Sequence[str]
    ) -> list[RemoteSkuMatch]:
        slot = credential_slot(account)
        if slot is None or (slot == "test") != account.is_test:
            raise HTTPException(503, "Проверьте источник реквизитов кабинета")
        client_id_env, api_key_env = env_names(slot)
        client_id = getattr(self.settings, client_id_env.lower())
        api_key = getattr(self.settings, api_key_env.lower())
        if not client_id or not api_key:
            raise HTTPException(503, "Укажите реквизиты кабинета в .env и перезапустите сервер")

        try:
            async with httpx.AsyncClient(timeout=10.0, transport=httpx.AsyncHTTPTransport(retries=1)) as client:
                response = await client.post(
                    "https://api-seller.ozon.ru/v3/product/info/list",
                    headers={"Client-Id": client_id, "Api-Key": api_key},
                    json={"offer_id": list(offer_ids)},
                )
                response.raise_for_status()
                payload = response.json()
                items = payload.get("items") if isinstance(payload, dict) else None
                if not isinstance(items, list) or any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("offer_id"), str)
                    or not item["offer_id"].strip()
                    for item in items
                ):
                    raise ValueError("Invalid Ozon SKU lookup response")
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "Не удалось проверить диапазон артикулов в Ozon. Повторите попытку.") from None
        return parse_ozon_info_list_matches(payload)
