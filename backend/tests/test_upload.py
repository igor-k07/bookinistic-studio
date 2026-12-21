"""End-to-end upload and task checks with the Ozon TS responses, without live requests."""

import asyncio
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from backend.db.models import BackgroundJob, CategoryProfile, Item, OzonAccount, OzonListing, SkuAllocation, SkuCounter
from backend.services.ozon_client import BARCODE_GENERATE_PATH
from backend.tests.test_media_api import studio
from backend.tests.upload_harness import (
    COVER, DOWNLOADED, EXTRA, IMPORT, INFO, OFFER, POLL, PRICES, PRODUCT, TASK, TEMPLATE, cabinet,
)


@pytest.mark.parametrize("final_status", ["imported", "skipped"])
async def test_create_checks_task_then_actual_status_and_quarantine(cabinet, final_status):
    item_id = await cabinet.card(resolve=False)
    cabinet.task_status = final_status
    cabinet.pending_polls = 3
    await cabinet.run(item_id)

    assert cabinet.paths == [INFO, IMPORT, POLL, POLL, POLL, POLL, INFO]
    assert cabinet.waits == [3, 10, 30, 120]
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert cabinet.bodies(INFO)[0] == {"offer_id": [sent["offer_id"]]}
    assert sent["offer_id"] == "TSBK99010"
    assert sent["vat"] == "0" and sent["currency_code"] == "RUB"
    assert sent["price"] == "504" and sent["old_price"] == "630"
    assert sent["promotions"] == [{"is_enabled": False, "type": "REVIEWS_PROMO"}]
    assert not sent.get("barcode") and not {"stocks", "stock"} & sent.keys()
    assert sent["images"] == [TEMPLATE]
    assert (sent["depth"], sent["width"], sent["height"], sent["weight"]) == (225, 155, 35, 380)
    assert next(a for a in sent["attributes"] if a["id"] == 4184)["values"][0]["value"] == "9780306406157"

    item, listing, logs = await cabinet.state(item_id)
    assert item.field_meta_json["dictionaries"]["status"] == "green"
    assert item.workflow_status == "ozon_needs_photos" and item.price == 504
    assert listing.ozon_status == "active" and listing.ozon_product_id == PRODUCT
    assert listing.last_pushed_template_url == TEMPLATE
    assert listing.last_pushed_template_cdn_url == DOWNLOADED and not listing.has_live_photos
    assert listing.last_error_json["price_quarantine"] is True
    log, = logs
    assert (log.operation_type, log.offer_id, log.user_id) == ("create", sent["offer_id"], cabinet.user)
    response = await cabinet.client.get(f"/api/items/{item_id}")
    assert response.json()["listings"][0]["price_quarantine"] is True


@pytest.mark.parametrize(("primary", "images", "others"), [
    ([COVER], [], []), ([], [COVER], []), ([COVER], [COVER, EXTRA, EXTRA], [EXTRA]),
])
async def test_existing_listing_keeps_current_cdn_even_for_one_photo(cabinet, primary, images, others):
    item_id = await cabinet.card(status="active")
    cabinet.product.update(primary_image=primary, images=images, availabilities=[])
    async with cabinet.factory.begin() as session:
        listing = await session.scalar(select(OzonListing))
        listing.last_error_json = {"price_quarantine": True}
        listing.last_pushed_template_url = TEMPLATE
        listing.last_pushed_template_cdn_url = DOWNLOADED

    result = await cabinet.queue(item_id)
    assert result.status_code == 202, result.text
    path = f"/api/catalog?account_id={cabinet.account}"
    check = f"/api/catalog/{item_id}/check-photos?account_id={cabinet.account}"
    assert (await cabinet.client.get(path)).json()[0]["can_check_photos"] is False
    assert (await cabinet.client.post(check)).json() == {"outcome": "unavailable"}
    assert not cabinet.calls
    await cabinet.execute(result.json()[0]["id"])

    assert cabinet.paths == [INFO, IMPORT, POLL, INFO]
    assert cabinet.bodies(INFO)[0] == {"product_id": [PRODUCT]}
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent["primary_image"] == COVER and sent["images"] == others
    assert sent["weight"] == 350 and sent["depth"] == 215
    item, listing, logs = await cabinet.state(item_id)
    assert listing.has_live_photos is bool(others)
    assert listing.last_pushed_template_cdn_url == DOWNLOADED
    assert item.workflow_status == ("ready" if others else "ozon_needs_photos")
    assert not (listing.last_error_json or {}).get("price_quarantine")
    assert not item.field_meta_json.get("has_unpublished_changes")
    assert [row.operation_type for row in logs] == ["update"]
    assert (await cabinet.client.get(path)).json()[0]["can_check_photos"] is (not others)
    if not others:
        cabinet.product.update(primary_image=[COVER], images=[EXTRA])
        assert (await cabinet.client.post(check)).status_code == 200
        assert (await cabinet.state(item_id))[0].workflow_status == "ready"


@pytest.mark.parametrize("damage", ["missing_images", "missing_primary", "another_id", "another_offer", "archived"])
async def test_no_update_for_incomplete_or_unexpected_photo_source(cabinet, damage):
    item_id = await cabinet.card(status="active")
    if damage.startswith("missing"):
        del cabinet.product["images" if damage == "missing_images" else "primary_image"]
    elif damage == "another_id":
        cabinet.product["id"] += 1
    elif damage == "another_offer":
        cabinet.product["offer_id"] = "FOREIGN"
    else:
        cabinet.product["is_archived"] = True
    await cabinet.run(item_id, expect="failed")
    assert cabinet.paths == [INFO]
    item, listing, logs = await cabinet.state(item_id)
    assert item.field_meta_json["has_unpublished_changes"] and not logs
    assert listing.offer_id == OFFER and not (listing.last_error_json or {}).get("fallback")


@pytest.mark.parametrize("enabled", [True, False])
async def test_price_fallback_rechecks_actual_prices_and_uses_account_settings(cabinet, enabled):
    item_id = await cabinet.card(status="active")
    async with cabinet.factory.begin() as session:
        account = await session.get(OzonAccount, cabinet.account)
        account.auto_action_enabled = "ENABLED" if enabled else "DISABLED"
        account.old_price_enabled = enabled
        account.old_price_markup_pct = 25
        account.vat_rate = "0.1"
    cabinet.product.update(price="500.00", old_price="800.00")
    cabinet.price_applied = False
    await cabinet.run(item_id)
    assert cabinet.paths == [INFO, IMPORT, POLL, INFO, PRICES, INFO]
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent["vat"] == "0.1"
    if enabled:
        assert sent["old_price"] == "630"
    else:
        assert "old_price" not in sent
    fallback, = cabinet.bodies(PRICES)[0]["prices"]
    assert fallback["price"] == "504"
    if enabled:
        assert fallback["old_price"] == "630"
    else:
        assert "old_price" not in fallback
    assert fallback["auto_action_enabled"] == ("ENABLED" if enabled else "DISABLED")
    assert fallback["offer_id"] == OFFER
    item, _, logs = await cabinet.state(item_id)
    assert item.old_price == (630 if enabled else 800)
    assert not item.field_meta_json.get("has_unpublished_changes") and len(logs) == 1


@pytest.mark.parametrize("response", ["mismatch", "rejection", "other_error", "rate_limit"])
async def test_price_fallback_never_loops_or_confirms_unapplied_price(cabinet, response):
    item_id = await cabinet.card(status="active")
    cabinet.price_applied = False
    cabinet.product.update(price="10.00", old_price="50.00")

    async def refuse(data):
        if response == "rate_limit":
            return httpx.Response(429, headers={"Retry-After": "120"}, json={"code": 8})
        return httpx.Response(200, json={"result": [{
            "product_id": PRODUCT, "offer_id": OFFER, "updated": response == "mismatch",
            "errors": [] if response == "mismatch" else [{
                "code": "discount_for_average_price_is_too_small" if response == "rejection" else "price_invalid",
            }],
        }]})

    cabinet.replies[PRICES] = refuse
    await cabinet.run(item_id, expect="failed")
    assert cabinet.paths.count(PRICES) == (2 if response == "rejection" else 1)
    if response == "rejection":
        assert "old_price" not in cabinet.bodies(PRICES)[1]["prices"][0]
    item, listing, logs = await cabinet.state(item_id)
    assert item.field_meta_json["has_unpublished_changes"] and item.price == 504 and not logs
    assert not (listing.last_error_json or {}).get("fallback")


@pytest.mark.parametrize("failure", [
    "status_failed", "unknown_status", "task_errors", "missing_errors", "wrong_offer", "wrong_product",
])
async def test_false_success_never_finalizes_or_changes_prices(cabinet, failure):
    item_id = await cabinet.card(status="active")
    cabinet.price_applied = False

    async def poll(data):
        response = cabinet.response(POLL, data)
        row = response["result"]["items"][0]
        if failure == "status_failed":
            cabinet.product["statuses"].update(status_failed="validation", status_tooltip="Ошибка")
        elif failure == "unknown_status":
            del cabinet.product["statuses"]["status_failed"]
        elif failure == "task_errors":
            row.update(status="skipped", errors=[{"code": "attribute_invalid", "attribute_id": 4184}])
        elif failure == "missing_errors":
            del row["errors"]
        elif failure == "wrong_offer":
            row["offer_id"] = "FOREIGN"
        else:
            row["product_id"] = PRODUCT + 1
        return httpx.Response(200, json=response)

    cabinet.replies[POLL] = poll
    await cabinet.run(item_id, expect="failed")
    assert POLL in cabinet.paths and PRICES not in cabinet.paths
    item, listing, logs = await cabinet.state(item_id)
    assert item.field_meta_json["has_unpublished_changes"] and not logs
    assert listing.ozon_product_id == PRODUCT and listing.offer_id == OFFER
    assert not (listing.last_error_json or {}).get("fallback")
    if failure == "task_errors":
        assert "ISBN" in listing.last_error_json["message"]
        assert "attribute_invalid" in str(listing.last_error_json["details"])


@pytest.mark.parametrize(("profile_mapping", "account_mapping", "expected_field"), [
    pytest.param({}, {"4184": "custom_isbn"}, "custom_isbn", id="account-only"),
    pytest.param({"4184": "profile_isbn"}, {"4184": "custom_isbn"}, "custom_isbn", id="account-wins"),
    pytest.param({"4184": "profile_isbn"}, {"4180": "custom_title"}, "profile_isbn", id="profile-retained"),
])
async def test_rejected_attribute_uses_account_mapping(cabinet, profile_mapping, account_mapping, expected_field):
    async with cabinet.factory.begin() as session:
        profile = await session.get(CategoryProfile, "BK")
        profile.attribute_mapping_json = profile_mapping
        account = await session.get(OzonAccount, cabinet.account)
        account.profile_overrides_json = {"BK": {"attribute_mapping_json": account_mapping}}
    item_id = await cabinet.card()
    cabinet.task_status = "failed"
    cabinet.task_errors = [{"code": "attribute_invalid", "attribute_id": 4184}]

    await cabinet.run(item_id, expect="failed")

    response = await cabinet.client.get(f"/api/items/{item_id}")
    assert response.status_code == 200
    listing, = response.json()["listings"]
    assert "Проверьте поле «ISBN»." in listing["publication_error"]
    assert listing["error_field"] == expected_field


@pytest.mark.parametrize("allowed", [True, False])
async def test_automatic_barcode_generation_requires_explicit_method_grant(cabinet, allowed):
    async with cabinet.factory.begin() as session:
        (await session.get(OzonAccount, cabinet.account)).auto_generate_barcode = True
    cabinet.allow_barcode = allowed
    item_id = await cabinet.card()
    await cabinet.run(item_id)
    assert cabinet.paths.count("/v1/roles") == 1
    assert cabinet.paths.count(BARCODE_GENERATE_PATH) == int(allowed)
    if allowed:
        assert cabinet.paths.index(BARCODE_GENERATE_PATH) > cabinet.paths.index("/v1/roles")
        assert cabinet.paths.index(BARCODE_GENERATE_PATH) > cabinet.paths.index(POLL)


async def test_double_click_and_duplicate_batch_ids_cannot_submit_twice(cabinet):
    item_id = await cabinet.card()
    responses = await asyncio.gather(cabinet.queue(item_id), cabinet.queue(item_id))
    assert 202 in [r.status_code for r in responses]
    assert all(r.status_code in {202, 409} for r in responses)
    duplicate = await cabinet.queue(item_id, item_id, action="batch")
    assert duplicate.status_code in {202, 409, 422}
    async with cabinet.factory() as session:
        job, = (await session.scalars(select(BackgroundJob))).all()
    await cabinet.execute(job.id)
    assert cabinet.paths.count(IMPORT) == 1
    async with cabinet.factory() as session:
        allocation, = (await session.scalars(select(SkuAllocation))).all()
        assert allocation.item_id == item_id


@pytest.mark.parametrize(("color", "confirmed", "action", "allowed"), [
    ("yellow", False, "batch", False),
    ("yellow", True, "batch", True),
    ("yellow", False, "upload", True),
    ("green", False, "batch", True),
    ("red", True, "batch", False),
    ("red", True, "upload", False),
])
async def test_strict_batch_rechecks_each_card(cabinet, color, confirmed, action, allowed):
    item_id = await cabinet.card(review=confirmed, field_meta_json={"annotation_plot": {"status": color}})
    await cabinet.run(item_id, action, expect="done" if allowed else "failed")
    assert cabinet.paths.count(IMPORT) == int(allowed)
    if not allowed:
        async with cabinet.factory() as session:
            assert await session.scalar(select(SkuAllocation)) is None


async def test_confirming_an_older_version_keeps_manual_price_and_dirty_marker(cabinet):
    item_id = await cabinet.card(status="active")

    async def edit_while_waiting(data):
        async with cabinet.factory.begin() as session:
            item = await session.get(Item, item_id)
            item.version += 1
            item.price = 704
            item.field_meta_json = {**item.field_meta_json, "has_unpublished_changes": True}
        return httpx.Response(200, json=cabinet.response(POLL, data))

    cabinet.replies[POLL] = edit_while_waiting
    await cabinet.run(item_id)
    item, _, _ = await cabinet.state(item_id)
    assert item.price == 704 and item.field_meta_json["has_unpublished_changes"] is True
    assert PRICES not in cabinet.paths


async def test_timeout_preserves_task_and_manual_poll_does_not_repeat_import(cabinet):
    item_id = await cabinet.card()
    cabinet.task_status = "pending"
    await cabinet.run(item_id)
    item, listing, logs = await cabinet.state(item_id)
    assert not logs and listing.last_task_id == TASK and item.workflow_status == "ozon_processing"
    row = (await cabinet.client.get(f"/api/items/{item_id}")).json()["listings"][0]
    assert row["can_poll"] and row["last_task_id"] == TASK
    assert cabinet.waits[:3] == [3, 10, 30]
    assert 0 < len(cabinet.waits[3:]) and set(cabinet.waits[3:]) == {120}
    assert 780 < sum(cabinet.waits) <= 900
    cabinet.task_status = "imported"
    await cabinet.run(item_id, action="poll")
    item, listing, logs = await cabinet.state(item_id)
    assert item.workflow_status == "ozon_needs_photos" and len(logs) == 1
    assert cabinet.paths.count(IMPORT) == 1
    assert (await cabinet.queue(item_id, action="poll")).status_code == 409


async def test_lost_create_reply_never_replaces_existing_product_with_template(cabinet):
    item_id = await cabinet.card()

    async def lose_reply(data):
        cabinet.response(IMPORT, data)
        raise httpx.ReadTimeout("task_id lost")

    cabinet.replies[IMPORT] = lose_reply
    await cabinet.run(item_id, expect="failed")
    assert cabinet.paths == [INFO, IMPORT]
    del cabinet.replies[IMPORT]
    cabinet.product.update(primary_image=[EXTRA], images=[])
    await cabinet.run(item_id, expect="failed")
    assert cabinet.paths == [INFO, IMPORT, INFO]
    assert cabinet.bodies(INFO) == [{"offer_id": ["TSBK99010"]}] * 2
    _, listing, logs = await cabinet.state(item_id)
    assert not logs and not listing.ozon_product_id and listing.offer_id == "TSBK99010"
    async with cabinet.factory() as session:
        allocation, = (await session.scalars(select(SkuAllocation))).all()
        assert allocation.offer_id == listing.offer_id


async def test_batch_is_queued_per_item_and_late_invalid_card_is_not_sent(cabinet):
    one, two = await cabinet.card(), await cabinet.card()
    response = await cabinet.queue(one, two, action="batch")
    assert response.status_code == 202, response.text
    jobs = response.json()
    assert {row["item_id"] for row in jobs} == {one, two}
    first, second = sorted(jobs, key=lambda row: row["id"])
    async with cabinet.factory.begin() as session:
        (await session.get(Item, second["item_id"])).price = None
    await cabinet.execute(first["id"])
    await cabinet.execute(second["id"], expect="failed")
    assert cabinet.paths.count(IMPORT) == 1
    _, listing, logs = await cabinet.state(second["item_id"])
    assert not logs and not listing.offer_id


async def test_external_template_learns_cdn_only_after_ozon_finishes_download(cabinet):
    item_id = await cabinet.card()

    async def fetching(data):
        result = cabinet.response(IMPORT, data)
        cabinet.product.update(primary_image=[], images=[TEMPLATE])
        return httpx.Response(200, json=result)

    cabinet.replies[IMPORT] = fetching
    await cabinet.run(item_id)
    item, listing, _ = await cabinet.state(item_id)
    assert item.workflow_status == "ozon_needs_photos"
    assert listing.last_pushed_template_url == TEMPLATE and listing.last_pushed_template_cdn_url is None
    cabinet.product.update(primary_image=[DOWNLOADED], images=[])
    cabinet.product["statuses"]["is_created"] = False
    check = f"/api/catalog/{item_id}/check-photos?account_id={cabinet.account}"
    assert (await cabinet.client.post(check)).json() == {"outcome": "checked"}
    item, listing, _ = await cabinet.state(item_id)
    assert listing.last_pushed_template_cdn_url == DOWNLOADED and not listing.has_live_photos
    assert item.workflow_status == "ozon_needs_photos"


async def test_upload_and_fallback_require_authenticated_operator(studio):
    client, _, _, account = studio

    item_id = str(uuid4())
    response = await client.post("/api/uploads", json={
        "account_id": account, "action": "upload", "item_ids": [item_id],
    })
    assert response.status_code == 401
    assert (await client.post(f"/api/uploads/{item_id}/fallback?account_id={account}")).status_code == 401


@pytest.mark.parametrize("reason", ["title", "vat", "pool", "template"])
async def test_invalid_upload_configuration_stops_before_import(cabinet, reason):
    item_id = await cabinet.card(title="Я" * 501 if reason == "title" else "Сборник")
    async with cabinet.factory.begin() as session:
        if reason == "vat":
            (await session.get(OzonAccount, cabinet.account)).vat_rate = "NO_VAT"
        elif reason == "pool":
            (await session.get(SkuCounter, (cabinet.account, "BK"))).last_number = 99015
        elif reason == "template":
            (await session.get(CategoryProfile, "BK")).template_image_url = ""
    await cabinet.run(item_id, expect="failed")
    assert IMPORT not in cabinet.paths
    item, listing, logs = await cabinet.state(item_id)
    assert item.price == 504 and listing.ozon_product_id is None and not logs
    assert not (listing.last_error_json or {}).get("fallback")


async def test_missing_availabilities_preserve_quarantine_until_next_complete_observation(cabinet):
    item_id = await cabinet.card(status="active")
    async with cabinet.factory.begin() as session:
        listing = await session.scalar(select(OzonListing))
        listing.last_error_json = {"price_quarantine": True}
    del cabinet.product["availabilities"]
    cabinet.product["images"] = []
    await cabinet.run(item_id)
    _, listing, _ = await cabinet.state(item_id)
    assert listing.last_error_json["price_quarantine"] is True
    cabinet.product["availabilities"] = [{"reasons": []}]
    check = f"/api/catalog/{item_id}/check-photos?account_id={cabinet.account}"
    assert (await cabinet.client.post(check)).json() == {"outcome": "checked"}
    _, listing, _ = await cabinet.state(item_id)
    assert not (listing.last_error_json or {}).get("price_quarantine")


@pytest.mark.parametrize(("price", "markup", "expected"), [
    (400, 5, None), (400, 6, "424"),
    (401, 5, None), (401, 6, "425"),
    (10000, 5, None), (10000, 6, "10600"),
    (10001, 5, None), (10001, 6, "10601"),
])
async def test_old_price_skips_when_below_ozon_minima_even_with_lower_account_settings(cabinet, price, markup, expected):
    item_id = await cabinet.card(title="Я" * 500)
    async with cabinet.factory.begin() as session:
        (await session.get(Item, item_id)).price = price
        account = await session.get(OzonAccount, cabinet.account)
        account.old_price_markup_pct = markup
        account.old_price_min_diff_rub = 20
        account.old_price_min_discount_pct = 0
        account.old_price_high_min_diff_rub = 500
    await cabinet.run(item_id, expect="done")
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent["price"] == str(price) and sent["name"] == "Я" * 500
    if expected is None:
        assert "old_price" not in sent
    else:
        assert sent["old_price"] == expected


@pytest.mark.parametrize("applied", [True, False])
async def test_manual_poll_after_lost_price_reply_only_rechecks_the_price(cabinet, applied):
    item_id = await cabinet.card(status="active")
    cabinet.price_applied = False
    cabinet.product.update(price="10.00", old_price="50.00")

    async def lose_reply(data):
        if applied:
            cabinet.response(PRICES, data)
        raise httpx.ReadTimeout("price reply lost")

    cabinet.replies[PRICES] = lose_reply
    await cabinet.run(item_id, expect="failed")
    _, listing, logs = await cabinet.state(item_id)
    assert not logs and listing.last_task_id == TASK and not listing.last_error_json.get("fallback")
    del cabinet.replies[PRICES]
    await cabinet.run(item_id, action="poll", expect="done" if applied else "failed")
    item, _, logs = await cabinet.state(item_id)
    assert cabinet.paths.count(PRICES) == 1 and cabinet.paths.count(IMPORT) == 1
    assert cabinet.paths[-2:] == [POLL, INFO]
    assert len(logs) == int(applied)
    assert bool(item.field_meta_json.get("has_unpublished_changes")) is (not applied)


async def test_http_price_rejection_keeps_the_accepted_task_available_for_verification(cabinet):
    item_id = await cabinet.card()
    cabinet.price_applied = False

    async def invalid_price(data):
        return httpx.Response(400, json={"code": "discount_for_average_price_is_too_small"})

    cabinet.replies[PRICES] = invalid_price
    await cabinet.run(item_id, expect="failed")
    _, listing, logs = await cabinet.state(item_id)
    assert not logs and listing.last_task_id == TASK
    assert "discount_for_average_price_is_too_small" in str(listing.last_error_json["details"])
    # The operator has now corrected the price in Ozon. Confirm the original product.
    cabinet.product.update(price="504.00", old_price="630.00")
    await cabinet.run(item_id, action="poll")
    _, listing, logs = await cabinet.state(item_id)
    assert listing.ozon_product_id == PRODUCT and len(logs) == 1
    assert cabinet.paths.count(IMPORT) == 1 and cabinet.paths.count(PRICES) == 2
    assert "old_price" not in cabinet.bodies(PRICES)[1]["prices"][0]


async def test_lost_poll_blocks_edits_until_the_accepted_task_is_verified(cabinet):
    item_id = await cabinet.card()

    async def lost_status(data):
        raise httpx.ReadTimeout("status reply lost")

    cabinet.replies[POLL] = lost_status
    await cabinet.run(item_id, expect="failed")
    item, listing, _ = await cabinet.state(item_id)
    assert listing.last_task_id == TASK
    patch = await cabinet.client.patch(f"/api/items/{item_id}", json={
        "base_version": item.version, "dirty_fields": {"price": 604},
    })
    assert patch.status_code == 409 and "ozon_in_flight" in patch.text
    del cabinet.replies[POLL]
    await cabinet.run(item_id, action="poll")
    item, listing, logs = await cabinet.state(item_id)
    assert listing.ozon_status == "active" and item.price == 504
    assert len(logs) == 1 and cabinet.paths.count(IMPORT) == 1
