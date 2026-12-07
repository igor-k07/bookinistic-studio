"""Probe Blocks 5 & 5b: Media CDN round-trip, external URLs, VAT, old_price thresholds, and text limits."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from scripts.probe_ozon.client import (
    EXTERNAL_IMAGE_REDIRECT_JPG,
    OzonProbeClient,
    poll_import_task,
    save_sample,
    wait_for_images_settled,
)
from scripts.probe_ozon.helpers import build_probe_book_item


def _extract_ozone_urls(info_obj: dict[str, Any]) -> tuple[str, list[str]]:
    prim_raw = info_obj.get("primary_image") or []
    imgs_raw = info_obj.get("images") or []
    prim_val = prim_raw[0] if isinstance(prim_raw, list) and prim_raw else (prim_raw if isinstance(prim_raw, str) else "")
    oz_prim = prim_val if "ozone.ru" in prim_val else ""
    oz_imgs = [u for u in imgs_raw if isinstance(u, str) and "ozone.ru" in u]
    return oz_prim, oz_imgs


async def run_block_5_media_and_pricing(
    client: OzonProbeClient,
    *,
    product_id: int,
    current_offer_id: str,
    initial_annotation: str,
    p_info_after_create: dict[str, Any],
    price_endpoint_allowed: bool,
    block5: dict[str, Any],
) -> None:
    """Execute Block 5 steps on an existing unarchived probe card and populate ``block5`` in place."""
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
    cdn_primary, cdn_images_list = _extract_ozone_urls(p_after_redirect)
    if not cdn_primary and not cdn_images_list:
        cdn_primary, cdn_images_list = _extract_ozone_urls(p_info_after_create)

    used_fallback_cdn = False
    if not cdn_primary and not cdn_images_list:
        # Fallback: borrow real ir.ozone.ru URLs from DP-B-00001 (read-only) to test CDN round-trip
        ref_info = await client.post("/v3/product/info/list", {"offer_id": ["DP-B-00001"]})
        if ref_info.ok and ref_info.body.get("items"):
            ref_p = ref_info.body["items"][0]
            ref_prim, ref_imgs = _extract_ozone_urls(ref_p)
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

