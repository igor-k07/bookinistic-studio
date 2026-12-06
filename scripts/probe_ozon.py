"""Exploration probe for the 4th (test) Ozon Seller API cabinet (Step 1.1).

Strictly uses ONLY ``OZON_TEST_CLIENT_ID`` and ``OZON_TEST_API_KEY`` from ``.env``
(via ``backend.config.Settings``). Never touches production account credentials
and redacts all secrets before saving anonymized JSON fixtures to
``docs/ozon-samples/``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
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


def flatten_category_tree(
    nodes: list[dict[str, Any]],
    ancestors: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Flatten Ozon description-category tree into leaf type records with parent path."""
    path = ancestors or []
    leaves: list[dict[str, Any]] = []

    for node in nodes:
        if "type_id" in node:
            parent_cat = next(
                (a for a in reversed(path) if "description_category_id" in a),
                None,
            )
            root_cat = path[0] if path else None
            leaves.append(
                {
                    "root_category_id": root_cat["description_category_id"] if root_cat else None,
                    "root_category_name": root_cat["category_name"] if root_cat else None,
                    "description_category_id": parent_cat["description_category_id"] if parent_cat else None,
                    "category_name": parent_cat["category_name"] if parent_cat else None,
                    "type_id": node["type_id"],
                    "type_name": node.get("type_name", ""),
                    "disabled": bool(node.get("disabled", False)),
                    "path": " > ".join(
                        [a.get("category_name", "") for a in path] + [node.get("type_name", "")]
                    ),
                }
            )
        else:
            current = {
                "description_category_id": node.get("description_category_id"),
                "category_name": node.get("category_name", ""),
                "disabled": bool(node.get("disabled", False)),
            }
            children = node.get("children") or []
            leaves.extend(flatten_category_tree(children, [*path, current]))

    return leaves


def summarize_attributes(attrs: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a compact readable summary of category attributes."""
    required = [a for a in attrs if a.get("is_required")]
    dict_attrs = [a for a in attrs if a.get("dictionary_id", 0) > 0]
    collection_attrs = [a for a in attrs if a.get("is_collection")]
    return {
        "total_count": len(attrs),
        "required_count": len(required),
        "dictionary_count": len(dict_attrs),
        "collection_count": len(collection_attrs),
        "required_attributes": [
            {
                "id": a["id"],
                "name": a.get("name"),
                "type": a.get("type"),
                "is_collection": bool(a.get("is_collection")),
                "dictionary_id": a.get("dictionary_id", 0),
                "category_dependent": bool(a.get("category_dependent")),
                "max_value_count": a.get("max_value_count", 0),
            }
            for a in required
        ],
        "all_attributes_brief": [
            {
                "id": a["id"],
                "name": a.get("name"),
                "type": a.get("type"),
                "is_required": bool(a.get("is_required")),
                "is_collection": bool(a.get("is_collection")),
                "dictionary_id": a.get("dictionary_id", 0),
                "max_value_count": a.get("max_value_count", 0),
                "group_name": a.get("group_name", ""),
            }
            for a in attrs
        ],
    }


def diff_attribute_schemas(
    base_attrs: list[dict[str, Any]],
    other_attrs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare two category attribute lists by ID, requiredness, and dictionary_id."""
    base_map = {a["id"]: a for a in base_attrs}
    other_map = {a["id"]: a for a in other_attrs}
    only_in_base = [
        {"id": aid, "name": base_map[aid].get("name"), "is_required": base_map[aid].get("is_required")}
        for aid in sorted(base_map.keys() - other_map.keys())
    ]
    only_in_other = [
        {"id": aid, "name": other_map[aid].get("name"), "is_required": other_map[aid].get("is_required")}
        for aid in sorted(other_map.keys() - base_map.keys())
    ]
    changed = []
    for aid in sorted(base_map.keys() & other_map.keys()):
        a1, a2 = base_map[aid], other_map[aid]
        diffs = {}
        for fld in ("is_required", "is_collection", "dictionary_id", "type", "name"):
            if a1.get(fld) != a2.get(fld):
                diffs[fld] = {"base": a1.get(fld), "other": a2.get(fld)}
        if diffs:
            changed.append({"id": aid, "name": a1.get("name"), "diffs": diffs})
    return {
        "only_in_base": only_in_base,
        "only_in_other": only_in_other,
        "changed_common": changed,
    }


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


def build_probe_book_item(
    *,
    offer_id: str,
    name: str,
    price: str,
    old_price: str | None,
    vat: str = "0",
    images: list[str] | None = None,
    primary_image: str | None = None,
    annotation: str = "Тестовая аннотация букинистического издания.\n\nСостояние: хорошее.\nКомплектация: 1 шт.",
) -> dict[str, Any]:
    """Build a valid /v3/product/import item payload for BK (200001485 / 971445087)."""
    item: dict[str, Any] = {
        "description_category_id": 200001485,
        "type_id": 971445087,
        "offer_id": offer_id,
        "name": name,
        "price": price,
        "currency_code": "RUB",
        "vat": vat,
        "depth": 215,
        "width": 145,
        "height": 25,
        "dimension_unit": "mm",
        "weight": 350,
        "weight_unit": "g",
        "attributes": [
            {"id": 85, "complex_id": 0, "values": [{"dictionary_value_id": 972978037, "value": "ДЕТГИЗ"}]},
            {"id": 7, "complex_id": 0, "values": [{"dictionary_value_id": 426074, "value": "ДЕТГИЗ"}]},
            {"id": 105, "complex_id": 0, "values": [{"dictionary_value_id": 10296497, "value": "Гуннемарк Эрик В."}]},
            {"id": 4182, "complex_id": 0, "values": [{"value": "Александр Пушкин"}]},
            {"id": 4081, "complex_id": 0, "values": [{"value": "1984"}]},
            {"id": 9356, "complex_id": 0, "values": [{"dictionary_value_id": 75706, "value": "Твердый переплет"}]},
            {"id": 9236, "complex_id": 0, "values": [{"dictionary_value_id": 15632820, "value": "Букинистика"}]},
            {"id": 4189, "complex_id": 0, "values": [{"dictionary_value_id": 57294, "value": "Русский"}]},
            {"id": 4051, "complex_id": 0, "values": [{"value": "256"}]},
            {"id": 8857, "complex_id": 0, "values": [{"dictionary_value_id": 28292, "value": "Хорошая"}]},
            {"id": 23273, "complex_id": 0, "values": [{"dictionary_value_id": 972842193, "value": "Проза"}]},
            {
                "id": 22232,
                "complex_id": 0,
                "values": [
                    {
                        "dictionary_value_id": 971398243,
                        "value": "4901990000 - Прочие книги, брошюры, листовки, аналогичные печатные издания, сброшюрованные",
                    }
                ],
            },
            {"id": 4191, "complex_id": 0, "values": [{"value": annotation}]},
            {"id": 4180, "complex_id": 0, "values": [{"value": name}]},
        ],
    }
    if old_price is not None:
        item["old_price"] = old_price
    if images is not None:
        item["images"] = images
    if primary_image is not None:
        item["primary_image"] = primary_image
    return item


# ==============================================================================
# BLOCK 1: Category Tree + Attributes for BK, MG, VN, CS, CD (+ era/media variants)
# ==============================================================================
async def run_block_1(client: OzonProbeClient, secrets: tuple[str, ...]) -> dict[str, Any]:
    print("\n=== BLOCK 1: Category Tree & Attributes (BK, MG, VN, CS, CD + variants) ===")

    tree_res = await client.post("/v1/description-category/tree", {"language": "DEFAULT"})
    if not tree_res.ok:
        raise RuntimeError(f"Tree fetch failed: {tree_res.status_code}")

    tree_roots = tree_res.body.get("result", [])
    leaves = flatten_category_tree(tree_roots)

    branch_leaves: dict[str, list[dict[str, Any]]] = {}
    for root_id in INSPECT_FULL_ROOT_IDS:
        matched = [l for l in leaves if l["root_category_id"] == root_id]
        root_name = matched[0]["root_category_name"] if matched else str(root_id)
        branch_leaves[f"{root_id}:{root_name}"] = matched

    extra_media = [
        l for l in leaves
        if not l["disabled"]
        and l["root_category_id"] not in INSPECT_FULL_ROOT_IDS
        and any(kw in l["type_name"].lower() for kw in ("аудиокассет", "видеокассет", "dvd", "blu-ray", "компакт-диск", "грампласт"))
    ]

    save_sample(
        "01_category_tree_matched.json",
        {
            "probed_at_utc": datetime.now(timezone.utc).isoformat(),
            "tree_stats": {
                "root_count": len(tree_roots),
                "total_leaf_types": len(leaves),
            },
            "selected_targets": {
                code: {
                    "description_category_id": cat_id,
                    "type_id": type_id,
                    "label": label,
                }
                for code, (cat_id, type_id, label) in CATEGORY_ATTRIBUTE_TARGETS.items()
            },
            "inspected_branches": branch_leaves,
            "extra_media_types": extra_media,
        },
        secrets,
    )

    all_attrs_by_code: dict[str, list[dict[str, Any]]] = {}
    summary_by_code: dict[str, dict[str, Any]] = {}

    for code, (cat_id, type_id, label) in CATEGORY_ATTRIBUTE_TARGETS.items():
        res = await client.post(
            "/v1/description-category/attribute",
            {
                "description_category_id": cat_id,
                "type_id": type_id,
                "language": "DEFAULT",
            },
        )
        attrs = res.body.get("result", []) if res.ok and isinstance(res.body, dict) else []
        summary = summarize_attributes(attrs)
        all_attrs_by_code[code] = attrs
        summary_by_code[code] = {
            "description_category_id": cat_id,
            "type_id": type_id,
            "label": label,
            "total": summary["total_count"],
            "required": summary["required_count"],
            "dicts": summary["dictionary_count"],
            "required_names": [f"{a['id']}:{a['name']}" for a in summary["required_attributes"]],
        }
        print(
            f"  {code:10s} (cat={cat_id}, type={type_id}): HTTP {res.status_code} | "
            f"total={summary['total_count']}, req={summary['required_count']}, dicts={summary['dictionary_count']}"
        )
        save_sample(
            f"01_attributes_{code}.json",
            {
                "category_code": code,
                "label": label,
                "description_category_id": cat_id,
                "type_id": type_id,
                "summary": summary,
                "api_call": res.to_dict(),
            },
            secrets,
        )

    # Compare BK (1942-2010) vs BK_modern (2011+) vs BK_antique (<=1941), and inspect media carrier dicts on CD/CD_film
    bk_diff = {
        "BK_1942_2010_vs_BK_modern_2011_plus": diff_attribute_schemas(
            all_attrs_by_code["BK"], all_attrs_by_code["BK_modern"]
        ),
        "BK_1942_2010_vs_BK_antique_pre1941": diff_attribute_schemas(
            all_attrs_by_code["BK"], all_attrs_by_code["BK_antique"]
        ),
        "MG_1942_2010_vs_MG_modern_2011_plus": diff_attribute_schemas(
            all_attrs_by_code["MG"], all_attrs_by_code["MG_modern"]
        ),
    }

    # Check "Носитель" / "Тип носителя" dictionary values on CD, CD_film, VN, CS to see where audio/video cassettes belong
    media_carrier_dicts: dict[str, Any] = {}
    for code in ("CD", "CD_film", "VN", "CS", "CS_video"):
        cat_id, type_id, _ = CATEGORY_ATTRIBUTE_TARGETS[code]
        for attr in all_attrs_by_code[code]:
            name_l = str(attr.get("name", "")).lower()
            if attr.get("dictionary_id", 0) > 0 and any(
                kw in name_l for kw in ("носител", "формат", "тип диск", "вид носител", "тип издани")
            ):
                val_res = await client.post(
                    "/v1/description-category/attribute/values",
                    {
                        "attribute_id": attr["id"],
                        "description_category_id": cat_id,
                        "type_id": type_id,
                        "language": "DEFAULT",
                        "last_value_id": 0,
                        "limit": 200,
                    },
                )
                vals = val_res.body.get("result", []) if val_res.ok and isinstance(val_res.body, dict) else []
                key = f"{code}_{attr['id']}_{attr['name']}"
                media_carrier_dicts[key] = {
                    "category_code": code,
                    "attribute_id": attr["id"],
                    "attribute_name": attr["name"],
                    "is_required": bool(attr.get("is_required")),
                    "count": len(vals),
                    "values": [v.get("value") for v in vals[:50]],
                }
                print(f"  media dict [{code}] {attr['id']} ({attr['name']}): {len(vals)} vals -> {[v.get('value') for v in vals[:8]]}")

    bk_diff["media_carrier_dictionaries"] = media_carrier_dicts
    save_sample("01_bk_variants_and_media_carriers.json", bk_diff, secrets)
    return {"all_attrs_by_code": all_attrs_by_code, "summary_by_code": summary_by_code}


# ==============================================================================
# BLOCK 2: Dictionary Search & Dictionary Sizes
# ==============================================================================
async def run_block_2(
    client: OzonProbeClient,
    bk_attrs: list[dict[str, Any]],
    secrets: tuple[str, ...],
) -> dict[str, Any]:
    print("\n=== BLOCK 2: Dictionary Search & Sizes (BK 200001485 / 971445087) ===")
    bk_cat_id, bk_type_id, _ = CATEGORY_ATTRIBUTE_TARGETS["BK"]

    def find_attr_by_id(aid: int) -> dict[str, Any] | None:
        return next((a for a in bk_attrs if a["id"] == aid), None)

    def find_attr_by_pattern(*patterns: str) -> dict[str, Any] | None:
        for attr in bk_attrs:
            name = str(attr.get("name", "")).lower()
            if attr.get("dictionary_id", 0) > 0 and any(re.search(p, name) for p in patterns):
                return attr
        return None

    author_attr = find_attr_by_id(105) or find_attr_by_pattern(r"^автор$", r"автор")
    publisher_attr = find_attr_by_id(7) or find_attr_by_pattern(r"^издательство$", r"издательств")
    brand_attr = find_attr_by_id(85) or find_attr_by_pattern(r"^бренд$")

    search_probes: dict[str, Any] = {}

    if author_attr:
        aid = author_attr["id"]
        author_queries = [
            ("len_0_empty", ""),
            ("len_1", "П"),
            ("len_2", "Пу"),
            ("len_3", "Пуш"),
            ("case_title", "Пушкин"),
            ("case_lower", "пушкин"),
            ("case_upper", "ПУШКИН"),
            ("fmt_initials", "Пушкин А. С."),
            ("fmt_fio_last_first_pat", "Пушкин Александр Сергеевич"),
            ("fmt_first_last", "Александр Пушкин"),
            ("fmt_first_pat_last", "Александр Сергеевич Пушкин"),
            ("yo_fedorov_e", "Федоров"),
            ("yo_fedorov_yo", "Фёдоров"),
            ("yo_korolev_e", "Королев"),
            ("yo_korolev_yo", "Королёв"),
            ("yo_semenov_e", "Семенов"),
            ("yo_semenov_yo", "Семёнов"),
            ("tolstoy", "Толстой"),
            ("dostoevsky", "Достоевский"),
            ("bulgakov", "Булгаков"),
            ("strugatsky", "Стругацкий"),
            ("nonexistent", "Зыбкошмыгловскийнесуществующий123"),
        ]
        author_res: dict[str, Any] = {}
        for label, q in author_queries:
            res = await client.post(
                "/v1/description-category/attribute/values/search",
                {
                    "attribute_id": aid,
                    "description_category_id": bk_cat_id,
                    "type_id": bk_type_id,
                    "value": q,
                    "limit": 10,
                },
            )
            items = res.body.get("result", []) if res.ok and isinstance(res.body, dict) else []
            print(
                f"  search author[{label:24s}]={q!r}: HTTP {res.status_code}, "
                f"count={len(items)}, top={[i.get('value') for i in items[:3]]}"
            )
            author_res[label] = res.to_dict()
        search_probes["author"] = {
            "attribute_id": aid,
            "name": author_attr["name"],
            "dictionary_id": author_attr.get("dictionary_id"),
            "queries": author_res,
        }

    if publisher_attr:
        pid = publisher_attr["id"]
        pub_res: dict[str, Any] = {}
        for label, q in [
            ("eksmo", "Эксмо"),
            ("eksmo_lower", "эксмо"),
            ("ast", "АСТ"),
            ("nauka", "Наука"),
            ("hudlit", "Художественная литература"),
            ("detgiz", "Детгиз"),
            ("prosveschenie_e", "Просвещение"),
        ]:
            res = await client.post(
                "/v1/description-category/attribute/values/search",
                {
                    "attribute_id": pid,
                    "description_category_id": bk_cat_id,
                    "type_id": bk_type_id,
                    "value": q,
                    "limit": 10,
                },
            )
            items = res.body.get("result", []) if res.ok and isinstance(res.body, dict) else []
            print(
                f"  search publisher[{label:16s}]={q!r}: HTTP {res.status_code}, "
                f"count={len(items)}, top={[i.get('value') for i in items[:3]]}"
            )
            pub_res[label] = res.to_dict()
        search_probes["publisher"] = {
            "attribute_id": pid,
            "name": publisher_attr["name"],
            "dictionary_id": publisher_attr.get("dictionary_id"),
            "queries": pub_res,
        }

    if brand_attr:
        bid = brand_attr["id"]
        brand_res: dict[str, Any] = {}
        for label, q in [("no_brand", "Нет бренда"), ("detgiz", "ДЕТГИЗ"), ("eksmo", "Эксмо")]:
            res = await client.post(
                "/v1/description-category/attribute/values/search",
                {
                    "attribute_id": bid,
                    "description_category_id": bk_cat_id,
                    "type_id": bk_type_id,
                    "value": q,
                    "limit": 10,
                },
            )
            items = res.body.get("result", []) if res.ok and isinstance(res.body, dict) else []
            print(
                f"  search brand[{label:10s}]={q!r}: HTTP {res.status_code}, "
                f"count={len(items)}, top={[i.get('value') for i in items[:3]]}"
            )
            brand_res[label] = res.to_dict()
        search_probes["brand"] = {
            "attribute_id": bid,
            "name": brand_attr["name"],
            "dictionary_id": brand_attr.get("dictionary_id"),
            "queries": brand_res,
        }

    # Measure sizes of ALL dictionary attributes of BK (cap at 3 pages * 2000 = 6000)
    dict_attrs = [a for a in bk_attrs if a.get("dictionary_id", 0) > 0]
    dictionary_sizes: list[dict[str, Any]] = []
    for attr in sorted(dict_attrs, key=lambda x: (not x.get("is_required"), x["id"])):
        aid = attr["id"]
        total_fetched = 0
        pages = 0
        has_next = True
        last_value_id = 0
        first_values: list[dict[str, Any]] = []
        last_status = 0
        max_pages = 3

        while has_next and pages < max_pages:
            res = await client.post(
                "/v1/description-category/attribute/values",
                {
                    "attribute_id": aid,
                    "description_category_id": bk_cat_id,
                    "type_id": bk_type_id,
                    "language": "DEFAULT",
                    "last_value_id": last_value_id,
                    "limit": 2000,
                },
            )
            last_status = res.status_code
            if not res.ok or not isinstance(res.body, dict):
                has_next = False
                break
            chunk = res.body.get("result", [])
            has_next = bool(res.body.get("has_next", False))
            pages += 1
            total_fetched += len(chunk)
            if pages == 1:
                first_values = chunk[:25]
            if not chunk:
                break
            last_value_id = chunk[-1].get("id", 0)

        size_str = f">{total_fetched} (huge)" if has_next else str(total_fetched)
        print(
            f"  dict size attr={aid:5d} req={str(bool(attr.get('is_required'))):5s} "
            f"col={str(bool(attr.get('is_collection'))):5s} ({attr['name']}): {size_str}"
        )
        dictionary_sizes.append(
            {
                "attribute_id": aid,
                "name": attr["name"],
                "dictionary_id": attr.get("dictionary_id"),
                "is_required": bool(attr.get("is_required")),
                "is_collection": bool(attr.get("is_collection")),
                "category_dependent": bool(attr.get("category_dependent")),
                "http_status": last_status,
                "fetched_count": total_fetched,
                "has_next_after_cap": has_next,
                "pages_fetched": pages,
                "sample_values": first_values,
            }
        )

    save_sample(
        "02_dictionary_search.json",
        {
            "probed_at_utc": datetime.now(timezone.utc).isoformat(),
            "description_category_id": bk_cat_id,
            "type_id": bk_type_id,
            "search_probes": search_probes,
        },
        secrets,
    )
    save_sample(
        "02_dictionary_sizes.json",
        {
            "probed_at_utc": datetime.now(timezone.utc).isoformat(),
            "description_category_id": bk_cat_id,
            "type_id": bk_type_id,
            "total_dictionary_attributes": len(dictionary_sizes),
            "dictionaries": dictionary_sizes,
        },
        secrets,
    )
    return {"search_probes": search_probes, "dictionary_sizes": dictionary_sizes}


# ==============================================================================
# BLOCK 3: Batch offer_id occupancy check (active + archived + hidden + nonexistent)
# ==============================================================================
async def run_block_3_offer_id_check(
    client: OzonProbeClient,
    batch_offer_ids: list[str],
    secrets: tuple[str, ...],
) -> dict[str, Any]:
    print(f"\n=== BLOCK 3: Batch offer_id Occupancy Check ({batch_offer_ids}) ===")

    checks: dict[str, ApiCallResult] = {}
    for label, ep, payload in [
        ("v3_list_ALL", "/v3/product/list", {"filter": {"offer_id": batch_offer_ids, "visibility": "ALL"}, "limit": 1000}),
        ("v3_list_ARCHIVED", "/v3/product/list", {"filter": {"offer_id": batch_offer_ids, "visibility": "ARCHIVED"}, "limit": 1000}),
        ("v3_list_INVISIBLE", "/v3/product/list", {"filter": {"offer_id": batch_offer_ids, "visibility": "INVISIBLE"}, "limit": 1000}),
        ("v3_list_NO_VISIBILITY", "/v3/product/list", {"filter": {"offer_id": batch_offer_ids}, "limit": 1000}),
        ("v3_list_ALL_no_offer_filter", "/v3/product/list", {"filter": {"visibility": "ALL"}, "limit": 100}),
        ("v3_list_ARCHIVED_no_offer_filter", "/v3/product/list", {"filter": {"visibility": "ARCHIVED"}, "limit": 100}),
        ("v3_info_list_by_offer_id", "/v3/product/info/list", {"offer_id": batch_offer_ids}),
        ("v4_info_attributes_ALL", "/v4/product/info/attributes", {"filter": {"offer_id": batch_offer_ids, "visibility": "ALL"}, "limit": 100}),
        ("v4_info_attributes_ARCHIVED", "/v4/product/info/attributes", {"filter": {"offer_id": batch_offer_ids, "visibility": "ARCHIVED"}, "limit": 100}),
    ]:
        res = await client.post(ep, payload)
        checks[label] = res
        found: list[str] = []
        if res.ok and isinstance(res.body, dict):
            if "items" in res.body:
                found = [f"{i.get('offer_id')}(arch={i.get('is_archived')})" for i in res.body["items"]]
            elif isinstance(res.body.get("result"), dict) and "items" in res.body["result"]:
                found = [f"{i.get('offer_id')}(arch={i.get('archived')})" for i in res.body["result"]["items"]]
            elif isinstance(res.body.get("result"), list):
                found = [str(i.get("offer_id")) for i in res.body["result"]]
        print(f"  {label:32s}: HTTP {res.status_code}, found={found}")

    out = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "tested_offer_ids": batch_offer_ids,
        "checks": {k: v.to_dict() for k, v in checks.items()},
    }
    save_sample("03_offer_id_check.json", out, secrets)
    return out


# ==============================================================================
# BLOCK 4 & 5: Permissions, Restore Lifecycle, Media Round-trip, VAT, old_price, Text
# ==============================================================================
async def pick_fresh_probe_offer_ids(client: OzonProbeClient) -> tuple[str, str]:
    """Find two unused TSBK99xxx offer_ids in the test cabinet so re-runs stay isolated."""
    candidates = [f"TSBK99{n:03d}" for n in range(1, 50)]
    res = await client.post("/v3/product/info/list", {"offer_id": candidates})
    existing = set()
    if res.ok and isinstance(res.body, dict):
        existing = {i.get("offer_id") for i in res.body.get("items", [])}
    free = [c for c in candidates if c not in existing]
    if len(free) < 2:
        raise RuntimeError("No free TSBK99xxx offer_ids left for probe")
    return free[0], free[1]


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


async def run_blocks_4_and_5(
    client: OzonProbeClient,
    secrets: tuple[str, ...],
) -> tuple[dict[str, Any], dict[str, Any]]:
    print("\n=== BLOCK 4: Key Permissions & Restore Lifecycle (Create, Prices, Archive, Unarchive, Rename) ===")

    offer_v1, offer_v2 = await pick_fresh_probe_offer_ids(client)
    print(f"  Selected fresh probe offer_ids: {offer_v1} -> {offer_v2}")

    block4: dict[str, Any] = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "probe_offer_id_initial": offer_v1,
        "probe_offer_id_renamed": offer_v2,
    }
    block5: dict[str, Any] = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "probe_offer_id_initial": offer_v1,
        "probe_offer_id_renamed": offer_v2,
    }

    # 4.1 Create probe card with external template_image_url, vat="0", price=504, old_price=630, multiline annotation
    initial_annotation = (
        "Строка 1: тестовый сюжет букинистического издания.\n\n"
        "Состояние: хорошее, лёгкие потёртости обложки.\n"
        "Комплектация: 1 книга."
    )
    create_item = build_probe_book_item(
        offer_id=offer_v1,
        name="Тестовая разведка API: Сборник повестей (1984)",
        price="504",
        old_price="630",
        vat="0",
        images=[EXTERNAL_IMAGE_DIRECT_JPG],
        annotation=initial_annotation,
    )
    create_res = await client.post("/v3/product/import", {"items": [create_item]})
    print(f"  4.1 /v3/product/import (create): HTTP {create_res.status_code}, body={create_res.body}")
    block4["step_4_1_create"] = create_res.to_dict()

    if not create_res.ok or not isinstance(create_res.body, dict) or "task_id" not in create_res.body.get("result", {}):
        save_sample("04_permissions_and_restore.json", block4, secrets)
        raise RuntimeError(f"Failed to create probe card: {create_res.body}")

    task_id = create_res.body["result"]["task_id"]
    poll_create = await poll_import_task(client, task_id)
    block4["step_4_1_create_poll"] = poll_create
    created_items = (
        poll_create["final_response"]["response"].get("result", {}).get("items", [])
        if poll_create["final_response"] and poll_create["final_response"]["ok"]
        else []
    )
    print(f"  4.1 poll task_id={task_id} done in {poll_create['total_elapsed_sec']}s: {created_items}")

    if not created_items or not created_items[0].get("product_id"):
        save_sample("04_permissions_and_restore.json", block4, secrets)
        raise RuntimeError(f"Probe card creation did not yield product_id: {created_items}")

    product_id: int = int(created_items[0]["product_id"])
    block4["product_id"] = product_id
    block5["product_id"] = product_id

    # Wait briefly for Ozon image downloader & check external template_image_url + newline preservation
    img_direct_check = await wait_for_images_settled(client, product_id, timeout_sec=18.0)
    desc_after_nl = await client.post("/v1/product/info/description", {"product_id": product_id})
    attrs_after_nl = await client.post(
        "/v4/product/info/attributes",
        {"filter": {"product_id": [product_id], "visibility": "ALL"}, "limit": 10},
    )
    block5["external_image_direct_placehold"] = {
        "sent_url": EXTERNAL_IMAGE_DIRECT_JPG,
        **img_direct_check,
    }
    block5["annotation_newlines_test"] = {
        "sent_annotation_with_backslash_n": initial_annotation,
        "info_description_response": desc_after_nl.to_dict(),
        "info_attributes_response": attrs_after_nl.to_dict(),
    }

    p_info_after_create = (
        img_direct_check["product_info"]["response"]["items"][0]
        if img_direct_check["product_info"] and img_direct_check["product_info"]["ok"]
        else {}
    )
    print(
        f"  5.1 external image (direct): primary={p_info_after_create.get('primary_image')}, "
        f"images={p_info_after_create.get('images')}, errors={p_info_after_create.get('errors')}"
    )
    print(
        f"  5.3 annotation \\n stored (/v1/product/info/description): HTTP {desc_after_nl.status_code}, "
        f"desc={desc_after_nl.body.get('result', {}).get('description')!r}"
    )

    # 4.2 Price update permission test: /v1/product/import/prices vs /v3/product/import
    price_api_res = await client.post(
        "/v1/product/import/prices",
        {
            "prices": [
                {
                    "offer_id": offer_v1,
                    "product_id": product_id,
                    "price": "554",
                    "old_price": "700",
                    "currency_code": "RUB",
                    "auto_action_enabled": "DISABLED",
                }
            ]
        },
    )
    print(f"  4.2a /v1/product/import/prices: HTTP {price_api_res.status_code}, body={price_api_res.body}")
    await asyncio.sleep(3.0)
    info_after_price_api = await client.post("/v3/product/info/list", {"product_id": [product_id]})
    p_after_price_api = (
        info_after_price_api.body.get("items", [{}])[0] if info_after_price_api.ok else {}
    )
    print(
        f"  4.2a after /v1/product/import/prices -> price={p_after_price_api.get('price')}, "
        f"old_price={p_after_price_api.get('old_price')}"
    )

    # Test price update via /v3/product/import on EXISTING card
    update_price_item = build_probe_book_item(
        offer_id=offer_v1,
        name="Тестовая разведка API: Сборник повестей (1984)",
        price="544",
        old_price="680",
        vat="0",
        images=[EXTERNAL_IMAGE_DIRECT_JPG],
        annotation=initial_annotation,
    )
    import_price_res = await client.post("/v3/product/import", {"items": [update_price_item]})
    poll_import_price = (
        await poll_import_task(client, import_price_res.body["result"]["task_id"])
        if import_price_res.ok and "task_id" in import_price_res.body.get("result", {})
        else None
    )
    await asyncio.sleep(2.0)
    info_after_import_price = await client.post("/v3/product/info/list", {"product_id": [product_id]})
    p_after_import_price = (
        info_after_import_price.body.get("items", [{}])[0] if info_after_import_price.ok else {}
    )
    print(
        f"  4.2b after /v3/product/import (544/680) -> price={p_after_import_price.get('price')}, "
        f"old_price={p_after_import_price.get('old_price')}"
    )
    block4["step_4_2_price_updates"] = {
        "v1_import_prices": price_api_res.to_dict(),
        "product_info_after_v1_import_prices": info_after_price_api.to_dict(),
        "v3_import_price_update": import_price_res.to_dict(),
        "v3_import_price_poll": poll_import_price,
        "product_info_after_v3_import": info_after_import_price.to_dict(),
    }

    # 4.3 Archive probe card + wait for is_archived=True
    t_arch0 = time.monotonic()
    arch_res = await client.post("/v1/product/archive", {"product_id": [product_id]})
    print(f"  4.3 /v1/product/archive: HTTP {arch_res.status_code}, body={arch_res.body}")
    archived_confirmed = False
    arch_wait_sec = 0.0
    for _ in range(15):
        chk = await client.post("/v3/product/info/list", {"product_id": [product_id]})
        arch_wait_sec = round(time.monotonic() - t_arch0, 2)
        if chk.ok and chk.body.get("items") and chk.body["items"][0].get("is_archived"):
            archived_confirmed = True
            break
        await asyncio.sleep(2.0)
    print(f"  4.3 archived_confirmed={archived_confirmed} in {arch_wait_sec}s")
    block4["step_4_3_archive"] = {
        "archive_call": arch_res.to_dict(),
        "archived_confirmed": archived_confirmed,
        "confirmed_in_sec": arch_wait_sec,
    }

    # Run Block 3 right now while our probe card is archived (alongside DP-B-00001, TEST-BOOK-002, DP-B-00001-30, TSBK99999)
    await run_block_3_offer_id_check(
        client,
        ["DP-B-00001", "TEST-BOOK-002", "DP-B-00001-30", offer_v1, "TSBK99999"],
        secrets,
    )

    # 4.4 Attempt update/offer-id WHILE ARCHIVED
    rename_while_archived = await client.post(
        "/v1/product/update/offer-id",
        {"update_offer_id": [{"offer_id": offer_v1, "new_offer_id": offer_v2}]},
    )
    print(
        f"  4.4 /v1/product/update/offer-id WHILE ARCHIVED: HTTP {rename_while_archived.status_code}, "
        f"body={rename_while_archived.body}"
    )
    block4["step_4_4_rename_while_archived"] = rename_while_archived.to_dict()

    # Check whether rename actually happened even while archived!
    chk_after_arch_rename = await client.post("/v3/product/info/list", {"product_id": [product_id]})
    current_offer_id = (
        chk_after_arch_rename.body["items"][0].get("offer_id")
        if chk_after_arch_rename.ok and chk_after_arch_rename.body.get("items")
        else offer_v1
    )
    print(f"  4.4 current offer_id after archived rename attempt: {current_offer_id}")

    # 4.5 Unarchive probe card + measure timing until unarchive reflected & update/offer-id succeeds
    t_unarch0 = time.monotonic()
    unarch_res = await client.post("/v1/product/unarchive", {"product_id": [product_id]})
    print(f"  4.5 /v1/product/unarchive: HTTP {unarch_res.status_code}, body={unarch_res.body}")

    rename_target_old = current_offer_id
    rename_target_new = offer_v2 if current_offer_id == offer_v1 else f"{offer_v2}R"
    rename_attempts: list[dict[str, Any]] = []
    rename_succeeded = False

    for attempt_idx in range(1, 13):
        elapsed = round(time.monotonic() - t_unarch0, 2)
        ren_res = await client.post(
            "/v1/product/update/offer-id",
            {"update_offer_id": [{"offer_id": rename_target_old, "new_offer_id": rename_target_new}]},
        )
        errors_list = ren_res.body.get("errors", []) if ren_res.ok and isinstance(ren_res.body, dict) else ["http_err"]
        rename_attempts.append(
            {
                "attempt": attempt_idx,
                "elapsed_since_unarchive_sec": elapsed,
                "call": ren_res.to_dict(),
            }
        )
        print(
            f"  4.5 rename attempt #{attempt_idx} at +{elapsed}s: HTTP {ren_res.status_code}, "
            f"errors={errors_list}"
        )
        if ren_res.ok and not errors_list:
            rename_succeeded = True
            current_offer_id = rename_target_new
            break
        await asyncio.sleep(2.0)

    info_after_unarch_rename = await client.post("/v3/product/info/list", {"product_id": [product_id]})
    p_after_unarch = (
        info_after_unarch_rename.body.get("items", [{}])[0] if info_after_unarch_rename.ok else {}
    )
    print(
        f"  4.5 after unarchive+rename: offer_id={p_after_unarch.get('offer_id')}, "
        f"is_archived={p_after_unarch.get('is_archived')}"
    )
    block4["step_4_5_unarchive_and_rename"] = {
        "unarchive_call": unarch_res.to_dict(),
        "rename_succeeded": rename_succeeded,
        "rename_attempts": rename_attempts,
        "product_info_after": info_after_unarch_rename.to_dict(),
    }

    # 4.6 Error codes for update/offer-id (collision with existing offer_id, empty new_offer_id)
    rename_collision = await client.post(
        "/v1/product/update/offer-id",
        {"update_offer_id": [{"offer_id": current_offer_id, "new_offer_id": "TEST-BOOK-002"}]},
    )
    rename_empty = await client.post(
        "/v1/product/update/offer-id",
        {"update_offer_id": [{"offer_id": current_offer_id, "new_offer_id": ""}]},
    )
    print(f"  4.6 rename collision: HTTP {rename_collision.status_code}, body={rename_collision.body}")
    print(f"  4.6 rename empty:     HTTP {rename_empty.status_code}, body={rename_empty.body}")

    # 4.7 Check /v1/product/pictures/import permission (legacy endpoint check) + test redirecting URL via /v3/product/import
    pic_import_res = await client.post(
        "/v1/product/pictures/import",
        {"product_id": product_id, "images": [EXTERNAL_IMAGE_REDIRECT_JPG]},
    )
    print(f"  4.7 /v1/product/pictures/import (legacy check): HTTP {pic_import_res.status_code}, body={pic_import_res.body}")
    block4["step_4_6_rename_error_codes"] = {
        "collision_with_existing": rename_collision.to_dict(),
        "empty_new_offer_id": rename_empty.to_dict(),
    }
    block4["step_4_7_pictures_import_permission"] = pic_import_res.to_dict()

    # ==========================================================================
    # BLOCK 5: Media Round-trip, External URLs, VAT, old_price thresholds, Name & Annotation
    # ==========================================================================
    print("\n=== BLOCK 5: CDN Round-trip, External URLs, VAT, old_price, Name Limit, Annotation ===")

    # 5.1b Test redirecting external URL (picsum) via /v3/product/import
    redir_item = build_probe_book_item(
        offer_id=current_offer_id,
        name="Тестовая разведка API: Сборник повестей (1984)",
        price="544",
        old_price="680",
        vat="0",
        images=[EXTERNAL_IMAGE_REDIRECT_JPG],
        annotation=initial_annotation,
    )
    redir_res = await client.post("/v3/product/import", {"items": [redir_item]})
    redir_poll = (
        await poll_import_task(client, redir_res.body["result"]["task_id"])
        if redir_res.ok and "task_id" in redir_res.body.get("result", {})
        else None
    )
    await asyncio.sleep(3.0)
    img_redirect_check = await wait_for_images_settled(client, product_id, timeout_sec=18.0)
    block5["external_image_redirect_picsum"] = {
        "sent_url": EXTERNAL_IMAGE_REDIRECT_JPG,
        "import_call": redir_res.to_dict(),
        "poll": redir_poll,
        **img_redirect_check,
    }
    p_after_redirect = (
        img_redirect_check["product_info"]["response"]["items"][0]
        if img_redirect_check["product_info"] and img_redirect_check["product_info"]["ok"]
        else {}
    )
    print(
        f"  5.1b after redirect URL: primary={p_after_redirect.get('primary_image')}, "
        f"images={p_after_redirect.get('images')}, errors={p_after_redirect.get('errors')}"
    )

    # 5.2 CDN round-trip: extract current Ozon CDN URLs (fallback to DP-B-00001 read-only CDN URL if external did not ingest to ozone.ru)
    def extract_ozone_urls(info_obj: dict[str, Any]) -> tuple[str, list[str]]:
        prim_raw = info_obj.get("primary_image") or []
        imgs_raw = info_obj.get("images") or []
        prim_val = prim_raw[0] if isinstance(prim_raw, list) and prim_raw else (prim_raw if isinstance(prim_raw, str) else "")
        oz_prim = prim_val if "ozone.ru" in prim_val else ""
        oz_imgs = [u for u in imgs_raw if isinstance(u, str) and "ozone.ru" in u]
        return oz_prim, oz_imgs

    cdn_primary, cdn_images_list = extract_ozone_urls(p_after_redirect)
    if not cdn_primary and not cdn_images_list:
        cdn_primary, cdn_images_list = extract_ozone_urls(p_info_after_create)

    used_fallback_cdn = False
    if not cdn_primary and not cdn_images_list:
        # Fallback: borrow real ir.ozone.ru URLs from DP-B-00001 (read-only) to test CDN round-trip
        ref_info = await client.post("/v3/product/info/list", {"offer_id": ["DP-B-00001"]})
        if ref_info.ok and ref_info.body.get("items"):
            ref_p = ref_info.body["items"][0]
            ref_prim, ref_imgs = extract_ozone_urls(ref_p)
            cdn_primary = ref_prim
            cdn_images_list = ref_imgs[:1]
            used_fallback_cdn = True

    print(f"  5.2 CDN round-trip input (fallback={used_fallback_cdn}): primary={cdn_primary!r}, images={cdn_images_list}")

    # Test round-trip passing BOTH primary_image (str) + images (list) + <br> annotation!
    br_annotation = "Абзац 1 (сюжет).<br><br>Состояние: хорошее.<br>Комплектация: 1 шт."
    rt_item = build_probe_book_item(
        offer_id=current_offer_id,
        name="Тестовая разведка API: Сборник повестей (1984)",
        price="544",
        old_price="680",
        vat="0",
        primary_image=cdn_primary if cdn_primary else None,
        images=cdn_images_list if cdn_images_list else ([cdn_primary] if cdn_primary else []),
        annotation=br_annotation,
    )
    rt_res = await client.post("/v3/product/import", {"items": [rt_item]})
    rt_poll = (
        await poll_import_task(client, rt_res.body["result"]["task_id"])
        if rt_res.ok and "task_id" in rt_res.body.get("result", {})
        else None
    )
    await asyncio.sleep(5.0)
    rt_info = await client.post("/v3/product/info/list", {"product_id": [product_id]})
    rt_pics = await client.post("/v2/product/pictures/info", {"product_id": [str(product_id)]})
    desc_after_br = await client.post("/v1/product/info/description", {"product_id": product_id})
    attrs_after_br = await client.post(
        "/v4/product/info/attributes",
        {"filter": {"product_id": [product_id], "visibility": "ALL"}, "limit": 10},
    )

    p_after_rt = rt_info.body.get("items", [{}])[0] if rt_info.ok else {}
    print(
        f"  5.2 CDN round-trip result: task_status={rt_poll['final_response']['response']['result']['items'][0].get('status') if rt_poll else 'ERR'}, "
        f"primary={p_after_rt.get('primary_image')}, images={p_after_rt.get('images')}, errors={p_after_rt.get('errors')}"
    )
    print(
        f"  5.3b annotation <br> stored (/v1/product/info/description): "
        f"desc={desc_after_br.body.get('result', {}).get('description')!r}"
    )

    block5["cdn_round_trip"] = {
        "used_fallback_cdn_url": used_fallback_cdn,
        "sent_primary_image": cdn_primary,
        "sent_images": cdn_images_list if cdn_images_list else ([cdn_primary] if cdn_primary else []),
        "import_call": rt_res.to_dict(),
        "poll": rt_poll,
        "product_info_after": rt_info.to_dict(),
        "pictures_info_after": rt_pics.to_dict(),
    }
    block5["annotation_br_test"] = {
        "sent_annotation_with_br": br_annotation,
        "info_description_response": desc_after_br.to_dict(),
        "info_attributes_response": attrs_after_br.to_dict(),
    }

    # 5.4 Test name length limits (250 chars vs 505 chars) + read back actual stored name & errors
    name_tests: dict[str, Any] = {}
    for nlen in (250, 505):
        long_name = ("Тестовая книга " * 40)[:nlen].strip()
        nt_item = build_probe_book_item(
            offer_id=current_offer_id,
            name=long_name,
            price="544",
            old_price="680",
            vat="0",
            primary_image=cdn_primary if cdn_primary else None,
            images=cdn_images_list if cdn_images_list else ([cdn_primary] if cdn_primary else []),
            annotation=initial_annotation,
        )
        nt_res = await client.post("/v3/product/import", {"items": [nt_item]})
        nt_poll = (
            await poll_import_task(client, nt_res.body["result"]["task_id"])
            if nt_res.ok and "task_id" in nt_res.body.get("result", {})
            else None
        )
        await asyncio.sleep(2.0)
        nt_info = await client.post("/v3/product/info/list", {"product_id": [product_id]})
        stored_item = nt_info.body.get("items", [{}])[0] if nt_info.ok else {}
        nt_items = (
            nt_poll["final_response"]["response"].get("result", {}).get("items", [])
            if nt_poll and nt_poll["final_response"] and nt_poll["final_response"]["ok"]
            else []
        )
        print(
            f"  5.4 name len={len(long_name)}: HTTP {nt_res.status_code}, poll={nt_items}, "
            f"stored_len={len(stored_item.get('name', ''))}, errors={stored_item.get('errors')}"
        )
        name_tests[f"len_{nlen}"] = {
            "actual_len": len(long_name),
            "stored_name_len": len(stored_item.get("name", "")),
            "import_call": nt_res.to_dict(),
            "poll": nt_poll,
            "product_info_after": nt_info.to_dict(),
        }
    block5["name_length_tests"] = name_tests

    # 5.5 Test VAT format variants ("0", "0.0", "NO_VAT")
    vat_tests: dict[str, Any] = {}
    for vat_val in ("0", "0.0", "NO_VAT"):
        vt_item = build_probe_book_item(
            offer_id=current_offer_id,
            name="Тестовая разведка API: Сборник повестей (1984)",
            price="544",
            old_price="680",
            vat=vat_val,
            primary_image=cdn_primary if cdn_primary else None,
            images=cdn_images_list if cdn_images_list else ([cdn_primary] if cdn_primary else []),
            annotation=initial_annotation,
        )
        vt_res = await client.post("/v3/product/import", {"items": [vt_item]})
        vt_poll = (
            await poll_import_task(client, vt_res.body["result"]["task_id"])
            if vt_res.ok and "task_id" in vt_res.body.get("result", {})
            else None
        )
        vt_items = (
            vt_poll["final_response"]["response"].get("result", {}).get("items", [])
            if vt_poll and vt_poll["final_response"] and vt_poll["final_response"]["ok"]
            else []
        )
        print(f"  5.5 vat={vat_val!r}: HTTP {vt_res.status_code}, poll_item={vt_items}")
        vat_tests[vat_val] = {"import_call": vt_res.to_dict(), "poll": vt_poll}
    block5["vat_format_tests"] = vat_tests

    # 5.6 Test old_price thresholds on cheap books!
    # Check if /v1/product/import/prices works; if so, run full matrix on it AND verify key points on /v3/product/import!
    price_endpoint_allowed = price_api_res.ok
    old_price_matrix: list[tuple[str, str, str]] = [
        ("104", "109", "+5 RUB (4.8%)"),
        ("104", "114", "+10 RUB (9.6%)"),
        ("104", "124", "+20 RUB (19.2%)"),
        ("104", "125", "+21 RUB (20.2%)"),
        ("104", "130", "+26 RUB (25.0%)"),
        ("204", "214", "+10 RUB (4.9%)"),
        ("204", "224", "+20 RUB (9.8%)"),
        ("204", "225", "+21 RUB (10.3%)"),
        ("204", "255", "+51 RUB (25.0%)"),
        ("394", "413", "+19 RUB (4.8%)"),
        ("394", "414", "+20 RUB (5.1%)"),
        ("394", "415", "+21 RUB (5.3%)"),
        ("504", "524", "+20 RUB (4.0%)"),
        ("504", "529", "+25 RUB (5.0%)"),
        ("504", "531", "+27 RUB (5.4%)"),
        ("504", "630", "+126 RUB (25.0%)"),
        ("1004", "1050", "+46 RUB (4.6%)"),
        ("1004", "1055", "+51 RUB (5.1%)"),
        ("1004", "1060", "+56 RUB (5.6%)"),
        ("504", "0", "clear old_price with '0'"),
        ("504", "", "clear old_price with ''"),
    ]

    old_price_results: list[dict[str, Any]] = []
    if price_endpoint_allowed:
        print("  5.6 Testing old_price matrix via /v1/product/import/prices:")
        for pr, old_pr, note in old_price_matrix:
            res = await client.post(
                "/v1/product/import/prices",
                {
                    "prices": [
                        {
                            "offer_id": current_offer_id,
                            "product_id": product_id,
                            "price": pr,
                            "old_price": old_pr,
                            "currency_code": "RUB",
                            "auto_action_enabled": "DISABLED",
                        }
                    ]
                },
            )
            r0 = res.body.get("result", [{}])[0] if res.ok and isinstance(res.body, dict) and res.body.get("result") else {}
            print(
                f"    price={pr:4s} old={old_pr:4s} ({note:24s}): "
                f"HTTP {res.status_code}, updated={r0.get('updated')}, "
                f"errors={r0.get('errors')}, warnings={r0.get('warnings')}"
            )
            old_price_results.append(
                {
                    "method": "/v1/product/import/prices",
                    "price": pr,
                    "old_price": old_pr,
                    "note": note,
                    "call": res.to_dict(),
                }
            )

    # Also test key boundary cases via /v3/product/import (in case /v1/product/import/prices is forbidden OR differs!)
    v3_price_cases = [
        ("104", "114", "+10 RUB (9.6%) via v3/import"),
        ("104", "124", "+20 RUB (19.2%) via v3/import"),
        ("104", "125", "+21 RUB (20.2%) via v3/import"),
        ("504", "524", "+20 RUB (4.0%) via v3/import"),
        ("504", "531", "+27 RUB (5.4%) via v3/import"),
        ("504", "", "empty old_price via v3/import"),
    ]
    print("  5.6b Testing old_price boundary cases via /v3/product/import:")
    for pr, old_pr, note in v3_price_cases:
        it = build_probe_book_item(
            offer_id=current_offer_id,
            name="Тестовая разведка API: Сборник повестей (1984)",
            price=pr,
            old_price=old_pr,
            vat="0",
            primary_image=cdn_primary if cdn_primary else None,
            images=cdn_images_list if cdn_images_list else ([cdn_primary] if cdn_primary else []),
            annotation=initial_annotation,
        )
        res = await client.post("/v3/product/import", {"items": [it]})
        poll = (
            await poll_import_task(client, res.body["result"]["task_id"])
            if res.ok and "task_id" in res.body.get("result", {})
            else None
        )
        p_items = (
            poll["final_response"]["response"].get("result", {}).get("items", [])
            if poll and poll["final_response"] and poll["final_response"]["ok"]
            else []
        )
        print(f"    v3 price={pr:4s} old={old_pr!r:6s} ({note}): HTTP {res.status_code}, poll={p_items}")
        old_price_results.append(
            {
                "method": "/v3/product/import",
                "price": pr,
                "old_price": old_pr,
                "note": note,
                "call": res.to_dict(),
                "poll": poll,
            }
        )

    block5["old_price_thresholds"] = old_price_results

    # Cleanup: archive our temporary probe product(s) so the test cabinet remains clean
    probe_list = await client.post("/v3/product/list", {"filter": {"visibility": "ALL"}, "limit": 100})
    probe_pids_to_archive = [
        i["product_id"]
        for i in (probe_list.body.get("result", {}).get("items", []) if probe_list.ok else [])
        if str(i.get("offer_id", "")).startswith("TSBK99") and not i.get("archived")
    ]
    if product_id not in probe_pids_to_archive:
        probe_pids_to_archive.append(product_id)
    cleanup_arch = await client.post("/v1/product/archive", {"product_id": probe_pids_to_archive})
    print(f"  Cleanup archive probe product_ids={probe_pids_to_archive}: HTTP {cleanup_arch.status_code}, body={cleanup_arch.body}")
    block4["cleanup_archive"] = cleanup_arch.to_dict()

    save_sample("04_permissions_and_restore.json", block4, secrets)
    save_sample("05_media_vat_old_price_text.json", block5, secrets)
    return block4, block5


async def run_block_5b_over400_and_external_img(
    client: OzonProbeClient,
    secrets: tuple[str, ...],
) -> dict[str, Any]:
    """Block 5b: finish old_price thresholds for price > 400 + verify external URL download to Ozon CDN."""
    print("\n=== BLOCK 5b: old_price (>400 RUB) + External Image Ingestion Verification ===")

    # Use TSBK99001 (our earlier archived probe card) so we have a fresh per-item price rate-limit quota
    info = await client.post("/v3/product/info/list", {"offer_id": ["TSBK99001", "TSBK99003R"]})
    items_by_offer = {
        i["offer_id"]: i
        for i in (info.body.get("items", []) if info.ok and isinstance(info.body, dict) else [])
    }

    out: dict[str, Any] = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "tsbk99003r_settled_snapshot": items_by_offer.get("TSBK99003R"),
    }

    target = items_by_offer.get("TSBK99001")
    if not target:
        print("  TSBK99001 not found; skipping 5b.")
        return out

    pid = int(target["id"])
    # Unarchive TSBK99001, fix required 22232 + send direct external JPEG (no query string!) to test Ozon crawler
    await client.post("/v1/product/unarchive", {"product_id": [pid]})
    ext_url_clean = "https://placehold.co/800x800/eeeeee/333333.jpg"
    fix_item = build_probe_book_item(
        offer_id="TSBK99001",
        name="Тестовая разведка API: Проверка внешнего фото и old_price",
        price="504",
        old_price="630",
        vat="0",
        images=[ext_url_clean],
        annotation="Проверка загрузки внешнего template_image_url роботом Ozon.",
    )
    fix_res = await client.post("/v3/product/import", {"items": [fix_item]})
    fix_poll = (
        await poll_import_task(client, fix_res.body["result"]["task_id"])
        if fix_res.ok and "task_id" in fix_res.body.get("result", {})
        else None
    )
    print(f"  5b fix TSBK99001 + external URL: HTTP {fix_res.status_code}, poll={fix_poll['final_response']['response']['result']['items'] if fix_poll else 'ERR'}")

    # Test old_price thresholds for price > 400 (8 calls total, under 10/item/hour limit!)
    over400_cases = [
        ("394", "414", "+20 RUB (5.1%) at price=394 <= 400"),
        ("394", "415", "+21 RUB (5.3%) at price=394 <= 400"),
        ("504", "524", "+20 RUB (4.0%) at price=504 > 400"),
        ("504", "529", "+25 RUB (5.0%) at price=504 > 400"),
        ("504", "531", "+27 RUB (5.4%) at price=504 > 400"),
        ("1004", "1054", "+50 RUB (5.0%) at price=1004"),
        ("1004", "1058", "+54 RUB (5.4%) at price=1004"),
        ("504", "0", "clear old_price with '0'"),
    ]
    price_results: list[dict[str, Any]] = []
    for pr, old_pr, note in over400_cases:
        res = await client.post(
            "/v1/product/import/prices",
            {
                "prices": [
                    {
                        "offer_id": "TSBK99001",
                        "product_id": pid,
                        "price": pr,
                        "old_price": old_pr,
                        "currency_code": "RUB",
                        "auto_action_enabled": "DISABLED",
                    }
                ]
            },
        )
        r0 = res.body.get("result", [{}])[0] if res.ok and isinstance(res.body, dict) and res.body.get("result") else {}
        print(
            f"    price={pr:4s} old={old_pr:4s} ({note:36s}): "
            f"HTTP {res.status_code}, updated={r0.get('updated')}, "
            f"errors={r0.get('errors')}, warnings={r0.get('warnings')}"
        )
        price_results.append({"price": pr, "old_price": old_pr, "note": note, "call": res.to_dict()})

    # Wait up to 90s for Ozon to finish creating TSBK99001 and download the external JPEG to ir.ozone.ru
    print("  5b waiting up to 90s for Ozon card creation & external image ingestion to ir.ozone.ru...")
    img_settled = await wait_for_images_settled(client, pid, timeout_sec=90.0)
    p_final = (
        img_settled["product_info"]["response"]["items"][0]
        if img_settled["product_info"] and img_settled["product_info"]["ok"]
        else {}
    )
    print(
        f"  5b external image after {img_settled['waited_sec']}s: "
        f"status={p_final.get('statuses', {}).get('status')}, "
        f"is_created={p_final.get('statuses', {}).get('is_created')}, "
        f"primary={p_final.get('primary_image')}, images={p_final.get('images')}, "
        f"errors={p_final.get('errors')}"
    )

    # Re-archive TSBK99001 cleanly
    arch = await client.post("/v1/product/archive", {"product_id": [pid]})
    print(f"  5b cleanup archive TSBK99001: HTTP {arch.status_code}, body={arch.body}")

    out.update(
        {
            "external_url_sent": ext_url_clean,
            "fix_import_poll": fix_poll,
            "old_price_over_400_tests": price_results,
            "external_image_settled": img_settled,
            "cleanup_archive": arch.to_dict(),
        }
    )
    save_sample("05b_old_price_over_400_and_external_img.json", out, secrets)
    return out


async def main_async(args: argparse.Namespace) -> int:
    settings = Settings()
    creds = OzonTestCredentials.from_settings(settings)
    secrets = creds.secrets_to_redact

    summary: dict[str, Any] = {
        "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        "blocks_executed": sorted(args.blocks),
    }

    async with OzonProbeClient(creds) as client:
        bk_attrs: list[dict[str, Any]] = []

        if "1" in args.blocks:
            b1 = await run_block_1(client, secrets)
            bk_attrs = b1["all_attrs_by_code"]["BK"]
            summary["block_1_categories"] = b1["summary_by_code"]

        if "2" in args.blocks:
            if not bk_attrs:
                cat_id, type_id, _ = CATEGORY_ATTRIBUTE_TARGETS["BK"]
                res = await client.post(
                    "/v1/description-category/attribute",
                    {"description_category_id": cat_id, "type_id": type_id, "language": "DEFAULT"},
                )
                bk_attrs = res.body.get("result", []) if res.ok else []
            await run_block_2(client, bk_attrs, secrets)

        if "4" in args.blocks or "5" in args.blocks:
            await run_blocks_4_and_5(client, secrets)
        elif "3" in args.blocks:
            await run_block_3_offer_id_check(
                client,
                ["DP-B-00001", "TEST-BOOK-002", "DP-B-00001-30", "TSBK99999"],
                secrets,
            )

        if "5b" in args.blocks:
            await run_block_5b_over400_and_external_img(client, secrets)

    if "1" in args.blocks:
        save_sample("00_probe_summary.json", summary, secrets)
    print("\n=== Probe complete! Anonymized samples saved to docs/ozon-samples/ ===")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Explore the 4th test Ozon Seller API cabinet (Step 1.1).",
    )
    parser.add_argument(
        "--blocks",
        default="1,2,3,4,5",
        help="Comma-separated block numbers to run (default: 1,2,3,4,5).",
    )
    ns = parser.parse_args(argv)
    ns.blocks = {b.strip() for b in ns.blocks.split(",") if b.strip()}
    return ns


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async(parse_args())))
