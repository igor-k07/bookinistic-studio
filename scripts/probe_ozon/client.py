"""Ozon test-cabinet credentials, HTTP probe client, anonymization, and polling helpers."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.config import Settings  # noqa: E402

OZON_API_BASE_URL = "https://api-seller.ozon.ru"
SAMPLES_DIR = PROJECT_ROOT / "docs" / "ozon-samples"

# Root category IDs we inspect completely to avoid missing any relevant leaf types.
INSPECT_FULL_ROOT_IDS = {
    200001482,  # Книги
    99999999,   # Кино, музыка, видеоигры, софт
    17027490,   # Антиквариат и коллекционирование
}

# Verified (description_category_id, type_id, human_label) targets for the 5 store categories
# plus era/media variants discovered in the Ozon category tree.
CATEGORY_ATTRIBUTE_TARGETS: dict[str, tuple[int, int, str]] = {
    "BK": (200001485, 971445087, "Книги > Букинистические издания (1942-2010 гг.) > Печатная книга"),
    "BK_modern": (200001483, 971445087, "Книги > Современные печатные издания (с 2011 г.) > Печатная книга"),
    "BK_antique": (200001486, 971445087, "Книги > Антикварные издания (до 1941 г. включительно) > Печатная книга"),
    "MG": (200001485, 971445088, "Книги > Букинистические издания (1942-2010 гг.) > Журнал"),
    "MG_modern": (200001483, 971445088, "Книги > Современные печатные издания (с 2011 г.) > Журнал"),
    "VN": (46590429, 971888493, "Кино, музыка, видеоигры, софт > Пластинка виниловая"),
    "CS": (17028647, 970892542, "Электроника > Аксессуары для фото- и видеотехники > Аудиокассета"),
    "CS_video": (17028647, 970892543, "Электроника > Аксессуары для фото- и видеотехники > Видеокассета"),
    "CD": (46590429, 392547272, "Кино, музыка, видеоигры, софт > Музыкальный диск"),
    "CD_film": (46590429, 392638730, "Кино, музыка, видеоигры, софт > Фильм"),
}

# Public external HTTPS JPEG URLs for testing whether Ozon's image crawler downloads external URLs.
EXTERNAL_IMAGE_DIRECT_JPG = "https://placehold.co/800x800/eeeeee/333333.jpg?text=Test+Book+Cover"
EXTERNAL_IMAGE_REDIRECT_JPG = "https://picsum.photos/id/24/800/800.jpg"


@dataclass(frozen=True)
class OzonTestCredentials:
    """Isolated credentials strictly for the 4th test cabinet."""

    client_id: str
    api_key: str

    @classmethod
    def from_settings(cls, settings: Settings) -> OzonTestCredentials:
        client_id = settings.ozon_test_client_id.strip()
        api_key = settings.ozon_test_api_key.strip()
        if not client_id or not api_key:
            raise RuntimeError(
                "OZON_TEST_CLIENT_ID and OZON_TEST_API_KEY must be set in .env "
                "(production keys are never used by probe_ozon.py)."
            )
        return cls(client_id=client_id, api_key=api_key)

    @property
    def secrets_to_redact(self) -> tuple[str, ...]:
        return (self.client_id, self.api_key)


def anonymize_data(value: Any, secrets: tuple[str, ...]) -> Any:
    """Recursively redact secrets and sensitive header keys from JSON-serializable data."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if key_lower in {"api-key", "api_key", "client-id", "client_id", "authorization"}:
                sanitized[k] = "<REDACTED>"
            else:
                sanitized[k] = anonymize_data(v, secrets)
        return sanitized
    if isinstance(value, list):
        return [anonymize_data(item, secrets) for item in value]
    if isinstance(value, str):
        result = value
        for idx, secret in enumerate(secrets):
            if secret and secret in result:
                placeholder = "<REDACTED_CLIENT_ID>" if idx == 0 else "<REDACTED_API_KEY>"
                result = result.replace(secret, placeholder)
        return result
    return value


def save_sample(
    filename: str,
    payload: Any,
    secrets: tuple[str, ...],
    output_dir: Path = SAMPLES_DIR,
) -> Path:
    """Save an anonymized JSON sample in UTF-8 with deterministic formatting."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / filename
    clean = anonymize_data(payload, secrets)
    target.write_text(
        json.dumps(clean, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


@dataclass
class ApiCallResult:
    """Captured result of an Ozon Seller API call."""

    endpoint: str
    status_code: int
    ok: bool
    elapsed_ms: int
    body: Any
    request_payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "status_code": self.status_code,
            "ok": self.ok,
            "elapsed_ms": self.elapsed_ms,
            "request_payload": self.request_payload,
            "response": self.body,
        }


class OzonProbeClient:
    """Async httpx client bound strictly to the 4th test Ozon account."""

    def __init__(self, creds: OzonTestCredentials, *, min_delay_sec: float = 0.25) -> None:
        self._creds = creds
        self._min_delay_sec = min_delay_sec
        self._last_call_ts = 0.0
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> OzonProbeClient:
        self._client = httpx.AsyncClient(
            base_url=OZON_API_BASE_URL,
            headers={
                "Client-Id": self._creds.client_id,
                "Api-Key": self._creds.api_key,
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def post(
        self,
        endpoint: str,
        payload: dict[str, Any] | None = None,
        *,
        max_retries_429: int = 3,
    ) -> ApiCallResult:
        if self._client is None:
            raise RuntimeError("Client must be used inside async with context")

        req_body = payload if payload is not None else {}

        for attempt in range(max_retries_429 + 1):
            now = time.monotonic()
            wait = self._min_delay_sec - (now - self._last_call_ts)
            if wait > 0:
                await asyncio.sleep(wait)

            t0 = time.monotonic()
            try:
                resp = await self._client.post(endpoint, json=req_body)
            except (httpx.RemoteProtocolError, httpx.ReadTimeout, httpx.ConnectTimeout):
                if attempt < max_retries_429:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._last_call_ts = time.monotonic()

            try:
                body: Any = resp.json()
            except ValueError:
                body = {"raw_text": resp.text[:2000]}

            if resp.status_code == 429 and attempt < max_retries_429:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue

            return ApiCallResult(
                endpoint=endpoint,
                status_code=resp.status_code,
                ok=200 <= resp.status_code < 300,
                elapsed_ms=elapsed_ms,
                body=body,
                request_payload=req_body,
            )

        raise RuntimeError(f"Unreachable retry state for {endpoint}")


async def poll_import_task(
    client: OzonProbeClient,
    task_id: int,
    *,
    timeout_sec: float = 60.0,
    interval_sec: float = 2.0,
) -> dict[str, Any]:
    """Poll /v1/product/import/info until item status leaves pending/processing."""
    t0 = time.monotonic()
    history: list[dict[str, Any]] = []
    last_res: ApiCallResult | None = None

    while True:
        res = await client.post("/v1/product/import/info", {"task_id": task_id})
        elapsed = round(time.monotonic() - t0, 2)
        last_res = res
        items = res.body.get("result", {}).get("items", []) if res.ok and isinstance(res.body, dict) else []
        statuses = [i.get("status") for i in items]
        history.append({"elapsed_sec": elapsed, "http": res.status_code, "statuses": statuses})

        if not res.ok:
            break
        if items and all(s not in {"pending", "processing", ""} for s in statuses):
            break
        if elapsed >= timeout_sec:
            break
        await asyncio.sleep(interval_sec)

    return {
        "task_id": task_id,
        "total_elapsed_sec": round(time.monotonic() - t0, 2),
        "polls": history,
        "final_response": last_res.to_dict() if last_res else None,
    }


async def wait_for_images_settled(
    client: OzonProbeClient,
    product_id: int,
    *,
    timeout_sec: float = 25.0,
) -> dict[str, Any]:
    """Poll /v2/product/pictures/info and /v3/product/info/list until Ozon finishes ingesting CDN images."""
    t0 = time.monotonic()
    pic_info: ApiCallResult | None = None
    prod_info: ApiCallResult | None = None

    while True:
        pic_info = await client.post("/v2/product/pictures/info", {"product_id": [str(product_id)]})
        prod_info = await client.post("/v3/product/info/list", {"product_id": [product_id]})
        elapsed = round(time.monotonic() - t0, 2)

        items = prod_info.body.get("items", []) if prod_info.ok and isinstance(prod_info.body, dict) else []
        p_item = items[0] if items else {}
        prim = p_item.get("primary_image") or []
        imgs = p_item.get("images") or []
        all_urls = (prim if isinstance(prim, list) else [prim]) + (imgs if isinstance(imgs, list) else [])
        has_ozon_cdn = any("ozone.ru" in str(u) for u in all_urls)
        has_img_err = any(
            e.get("field") == "pictures" or "image" in str(e.get("code", "")).lower()
            for e in p_item.get("errors", [])
        )
        if has_ozon_cdn or has_img_err or elapsed >= timeout_sec:
            break
        await asyncio.sleep(3.0)

    return {
        "waited_sec": round(time.monotonic() - t0, 2),
        "pictures_info": pic_info.to_dict() if pic_info else None,
        "product_info": prod_info.to_dict() if prod_info else None,
    }

