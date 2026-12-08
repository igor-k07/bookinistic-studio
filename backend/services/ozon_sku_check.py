"""Read-only Ozon lookup used before reserving an Excel SKU range."""

from __future__ import annotations

from collections.abc import Sequence

from fastapi import HTTPException

from backend.config import Settings
from backend.db.models import OzonAccount
from backend.services.ozon_client import (
    CREDENTIAL_SLOTS as CREDENTIAL_SLOTS,
    OzonClient,
    OzonCredentialsError,
    OzonError,
    credential_slot as credential_slot,
    env_names as env_names,
)
from backend.services.sku.formatting import parse_ozon_info_list_matches
from backend.services.sku.types import RemoteSkuMatch


class OzonSkuChecker:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def find_existing_offer_ids(
        self, *, account: OzonAccount, offer_ids: Sequence[str]
    ) -> list[RemoteSkuMatch]:
        try:
            async with OzonClient.for_account(account, self.settings) as client:
                items = await client.product_info(offer_ids=offer_ids)
            if any(not isinstance(item.get("offer_id"), str) or not item["offer_id"].strip() for item in items):
                raise OzonError("Invalid Ozon SKU lookup response")
        except OzonCredentialsError as exc:
            raise HTTPException(503, str(exc)) from None
        except (OzonError, ValueError):
            raise HTTPException(502, "Не удалось проверить диапазон артикулов в Ozon. Повторите попытку.") from None
        return parse_ozon_info_list_matches({"items": items})
