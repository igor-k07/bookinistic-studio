"""Probe Block 4: Key permissions, create/price/archive/unarchive/rename lifecycle, and orchestration with Block 5."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from scripts.probe_ozon.block_catalog import run_block_3_offer_id_check
from scripts.probe_ozon.block_media_pricing import run_block_5_media_and_pricing
from scripts.probe_ozon.client import (
    EXTERNAL_IMAGE_DIRECT_JPG,
    EXTERNAL_IMAGE_REDIRECT_JPG,
    OzonProbeClient,
    poll_import_task,
    save_sample,
    wait_for_images_settled,
)
from scripts.probe_ozon.helpers import build_probe_book_item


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

    # Delegate Block 5 checks on the active probe card
    await run_block_5_media_and_pricing(
        client,
        product_id=product_id,
        current_offer_id=current_offer_id,
        initial_annotation=initial_annotation,
        p_info_after_create=p_info_after_create,
        price_endpoint_allowed=price_api_res.ok,
        block5=block5,
    )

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

