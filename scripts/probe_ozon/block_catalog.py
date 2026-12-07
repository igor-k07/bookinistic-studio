"""Probe Blocks 1–3: Category tree/attributes, dictionary search/sizes, and offer_id occupancy."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from scripts.probe_ozon.client import (
    CATEGORY_ATTRIBUTE_TARGETS,
    INSPECT_FULL_ROOT_IDS,
    ApiCallResult,
    OzonProbeClient,
    save_sample,
)
from scripts.probe_ozon.helpers import (
    diff_attribute_schemas,
    flatten_category_tree,
    summarize_attributes,
)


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

