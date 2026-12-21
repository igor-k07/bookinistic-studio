"""Tests for step 9.6: automatic old_price with threshold check and clean omission."""

from __future__ import annotations

import httpx
import pytest

from backend.db.models import Item, OzonAccount, OzonListing, User
from backend.services.item_patch.validation import calculate_old_price
from backend.services.upload_restore import verified_prices
from backend.services.upload_state import resolve_old_price_mode
from backend.tests.test_media_api import studio
from backend.tests.upload_harness import (
    IMPORT, INFO, OFFER, POLL, PRICES, PRODUCT, TASK, cabinet,
)

__all__ = ["cabinet", "studio"]


def _account(*, enabled: bool = True, markup: int = 25) -> OzonAccount:
    return OzonAccount(
        code="TS",
        name="Тестовый",
        is_test=True,
        client_id_env="OZON_TEST_CLIENT_ID",
        api_key_env="OZON_TEST_API_KEY",
        old_price_enabled=enabled,
        old_price_markup_pct=markup,
        old_price_low_threshold_rub=400,
        old_price_min_diff_rub=21,
        old_price_min_discount_pct=5.0,
        old_price_high_threshold_rub=10000,
        old_price_high_min_diff_rub=501,
    )


@pytest.mark.parametrize(("price", "markup", "expected"), [
    # Acceptance pairs & rounding around 25% low-price boundary
    (800, 25, 1000),
    (80, 25, None),
    (81, 25, None),   # 101.25 -> 101 < 102
    (82, 25, 103),    # 102.50 -> 103 >= 103 (ROUND_HALF_UP)
    (83, 25, 104),    # 103.75 -> 104 >= 104
    (504, 25, 630),
    # Around 400 RUB boundary
    (399, 5, None),   # 418.95 -> 419 < 420
    (399, 6, 423),    # 422.94 -> 423 >= 420
    (400, 5, None),   # 420 < 421
    (400, 6, 424),    # 424 >= 421
    (401, 5, None),   # 421.05 -> 421 < 423 (floor(401/0.95)+1)
    (401, 6, 425),    # 425.06 -> 425 >= 423
    # Around 10 000 RUB boundary
    (9999, 5, None),  # 10498.95 -> 10499 < 10526
    (9999, 6, 10599),
    (10000, 5, None), # 10500 < 10527
    (10000, 6, 10600),
    (10001, 5, None), # 10501.05 -> 10501 < 10502
    (10001, 6, 10601),
    (10001, 25, 12501),
])
def test_calculate_old_price_boundaries_and_rounding(price: int, markup: int, expected: int | None):
    assert calculate_old_price(price, _account(markup=markup)) == expected


def test_calculate_old_price_disabled_preserves_markup_setting():
    acct = _account(enabled=False, markup=30)
    assert calculate_old_price(800, acct) is None
    assert acct.old_price_markup_pct == 30


async def test_settings_api_preserves_saved_markup_across_disable_and_reenable(cabinet):
    async with cabinet.factory.begin() as session:
        (await session.get(User, cabinet.user)).role = "admin"
    res = await cabinet.client.get("/api/settings/accounts")
    assert res.status_code == 200
    acct = res.json()[0]
    payload = {
        "name": acct["name"],
        "color_hex": acct["color_hex"],
        "vat_rate": acct["vat_rate"],
        "auto_action_enabled": acct["auto_action_enabled"],
        "auto_generate_barcode": acct["auto_generate_barcode"],
        "old_price_enabled": True,
        "price_warning_pct": acct["price_warning_pct"],
        "old_price_markup_pct": 35,
        "old_price_low_threshold_rub": acct["old_price_low_threshold_rub"],
        "old_price_min_diff_rub": acct["old_price_min_diff_rub"],
        "old_price_min_discount_pct": acct["old_price_min_discount_pct"],
        "old_price_high_threshold_rub": acct["old_price_high_threshold_rub"],
        "old_price_high_min_diff_rub": acct["old_price_high_min_diff_rub"],
        "profile_overrides_json": acct["profile_overrides_json"],
    }
    r1 = await cabinet.client.put(f"/api/settings/accounts/{acct['id']}", json=payload)
    assert r1.status_code == 200 and r1.json()["old_price_markup_pct"] == 35

    r2 = await cabinet.client.put(
        f"/api/settings/accounts/{acct['id']}",
        json={**payload, "old_price_enabled": False},
    )
    assert r2.status_code == 200
    assert r2.json()["old_price_enabled"] is False
    assert r2.json()["old_price_markup_pct"] == 35

    r3 = await cabinet.client.put(
        f"/api/settings/accounts/{acct['id']}",
        json={**payload, "old_price_enabled": True},
    )
    assert r3.status_code == 200
    assert r3.json()["old_price_enabled"] is True
    assert r3.json()["old_price_markup_pct"] == 35


async def test_create_upload_pairs_800_and_80_at_custom_25_pct(cabinet):
    id_800 = await cabinet.card(price=800, old_price=None)
    await cabinet.run(id_800)
    sent_800, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent_800["price"] == "800" and sent_800["old_price"] == "1000"
    item_800, _, _ = await cabinet.state(id_800)
    assert item_800.old_price == 1000

    cabinet.product = None
    id_80 = await cabinet.card(price=80, old_price=None)
    await cabinet.run(id_80)
    sent_80, = cabinet.bodies(IMPORT)[1]["items"]
    assert sent_80["price"] == "80" and "old_price" not in sent_80
    item_80, _, _ = await cabinet.state(id_80)
    assert item_80.old_price is None


async def test_batch_upload_handles_mixed_set_and_omit_old_price(cabinet):
    id_800 = await cabinet.card(price=800, old_price=None)
    id_80 = await cabinet.card(price=80, old_price=None)
    queued = await cabinet.queue(id_800, id_80, action="batch")
    assert queued.status_code == 202
    job1, job2 = queued.json()

    await cabinet.execute(job1["id"])
    cabinet.product = None
    await cabinet.execute(job2["id"])

    sent_1, = cabinet.bodies(IMPORT)[0]["items"]
    sent_2, = cabinet.bodies(IMPORT)[1]["items"]
    assert sent_1["price"] == "800" and sent_1["old_price"] == "1000"
    assert sent_2["price"] == "80" and "old_price" not in sent_2


async def test_update_existing_card_omits_old_price_and_records_ozon_result(cabinet):
    item_id = await cabinet.card(status="active", price=80, old_price=1000)
    cabinet.product.update(price="800.00", old_price="1000.00")
    await cabinet.run(item_id)
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent["price"] == "80" and "old_price" not in sent
    item, _, logs = await cabinet.state(item_id)
    assert item.old_price is None and len(logs) == 1
    assert PRICES not in cabinet.paths


@pytest.mark.parametrize(("price", "expected_old"), [(800, "1000"), (80, None)])
async def test_restore_from_archive_sets_or_omits_old_price(cabinet, price: int, expected_old: str | None):
    item_id = await cabinet.card(status="archived", price=price, old_price=1000)
    cabinet.product.update(price="800.00", old_price="1000.00")
    await cabinet.run(item_id, action="restore")
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent["price"] == str(price)
    if expected_old is None:
        assert "old_price" not in sent
    else:
        assert sent["old_price"] == expected_old
    item, listing, logs = await cabinet.state(item_id)
    assert listing.restore_stage == "none" and len(logs) == 1
    assert item.old_price == (int(expected_old) if expected_old else None)


async def test_fallback_price_update_omits_old_price_and_accepts_preserved_value(cabinet):
    item_id = await cabinet.card(status="active", price=80, old_price=None)
    cabinet.product.update(price="800.00", old_price="1000.00")
    cabinet.price_applied = False
    await cabinet.run(item_id)
    assert cabinet.paths == [INFO, IMPORT, POLL, INFO, PRICES, INFO]
    fallback, = cabinet.bodies(PRICES)[0]["prices"]
    assert fallback["price"] == "80" and "old_price" not in fallback
    item, _, logs = await cabinet.state(item_id)
    # Ozon /v1/product/import/prices keeps previous old_price when omitted; Studio records observed value.
    assert item.old_price == 1000 and len(logs) == 1


async def test_retry_with_saved_omit_checkpoint_and_explicit_clear_distinction(cabinet):
    item_id = await cabinet.card(status="active", price=80, old_price=1000)
    cabinet.product.update(price="800.00", old_price="1000.00")
    cabinet.price_applied = False

    async def lose_poll(data):
        raise httpx.ReadTimeout("lost poll")

    cabinet.replies[POLL] = lose_poll
    await cabinet.run(item_id, expect="failed")
    _, listing, _ = await cabinet.state(item_id)
    pub = listing.last_error_json["publication"]
    assert pub["old_price_mode"] == "omit" and pub["old_price"] is None

    # Resume with manual poll: triggers fallback without sending old_price, succeeds with preserved 1000
    del cabinet.replies[POLL]
    await cabinet.run(item_id, action="poll")
    fallback, = cabinet.bodies(PRICES)[0]["prices"]
    assert "old_price" not in fallback
    item, _, logs = await cabinet.state(item_id)
    assert item.old_price == 1000 and len(logs) == 1


async def test_legacy_clear_checkpoint_still_sends_zero_and_verifies_clear(cabinet):
    item_id = await cabinet.card(status="active", price=504, old_price=999)
    cabinet.product.update(price="504.00", old_price="999.00")
    async with cabinet.factory.begin() as session:
        listing = await session.get(OzonListing, (await cabinet.state(item_id))[1].id)
        item = await session.get(Item, item_id)
        listing.last_task_id = TASK
        listing.ozon_status = "processing"
        listing.last_error_json = {
            "publication": {
                "offer": OFFER, "pid": PRODUCT, "restore": False, "version": item.version,
                "pair": [listing.ozon_category_id, listing.ozon_type_id],
                "price": "504", "old_price": "", "task_id": TASK,
                "user_id": cabinet.user, "operation": "update",
            },
        }
    cabinet.current_offer = OFFER
    await cabinet.run(item_id, action="poll")
    fallback, = cabinet.bodies(PRICES)[0]["prices"]
    assert fallback["old_price"] == "0"
    item, _, logs = await cabinet.state(item_id)
    assert item.old_price is None and len(logs) == 1


def test_old_price_mode_resolution_and_verification_distinguish_all_three_modes():
    assert resolve_old_price_mode({"old_price_mode": "set", "old_price": "1000"}) == "set"
    assert resolve_old_price_mode({"old_price_mode": "omit", "old_price": None}) == "omit"
    assert resolve_old_price_mode({"old_price_mode": "clear", "old_price": ""}) == "clear"
    # Legacy checkpoints without old_price_mode
    assert resolve_old_price_mode({"old_price": "630"}) == "set"
    assert resolve_old_price_mode({"old_price": ""}) == "clear"
    assert resolve_old_price_mode({"old_price": None}) == "omit"

    info_with_old = {"statuses": {"status_failed": ""}, "price": "80.00", "old_price": "1000.00"}
    info_cleared = {"statuses": {"status_failed": ""}, "price": "80.00", "old_price": ""}
    assert verified_prices(info_with_old, {"price": "80", "old_price": None, "old_price_mode": "omit"}) is True
    assert verified_prices(info_cleared, {"price": "80", "old_price": None, "old_price_mode": "omit"}) is True
    assert verified_prices(info_with_old, {"price": "80", "old_price": "", "old_price_mode": "clear"}) is False
    assert verified_prices(info_cleared, {"price": "80", "old_price": "", "old_price_mode": "clear"}) is True
    assert verified_prices(info_with_old, {"price": "80", "old_price": "1000", "old_price_mode": "set"}) is True
    assert verified_prices(info_cleared, {"price": "80", "old_price": "1000", "old_price_mode": "set"}) is False


@pytest.mark.parametrize(("price", "expected"), [(80, None), (102, None), (103, 124), (800, 960), (10001, 12001)])
async def test_twenty_percent_ignores_obsolete_cabinet_limits(cabinet, price, expected):
    async with cabinet.factory.begin() as session:
        account = await session.get(OzonAccount, cabinet.account)
        account.old_price_markup_pct = 20
        account.old_price_min_discount_pct = 20
        account.old_price_min_diff_rub = 100
        account.old_price_high_min_diff_rub = 3000
    item_id = await cabinet.card(price=price)
    await cabinet.run(item_id)
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent["price"] == str(price)
    if expected is None:
        assert "old_price" not in sent
    else:
        assert sent["old_price"] == str(expected)


DISCOUNT_ERROR = {"code": "discount_for_average_price_is_too_small"}


@pytest.mark.parametrize("stage", ["http", "import", "poll", "info", "prices", "prices_http"])
async def test_discount_only_rejection_retries_once_without_old_price(cabinet, stage):
    item_id = await cabinet.card(status="active", price=800)
    cabinet.product.update(price="500.00", old_price="700.00")
    endpoint = PRICES if stage.startswith("prices") else IMPORT
    cabinet.price_applied = endpoint != PRICES

    async def reject_once(data):
        if stage in ("http", "prices_http"):
            return httpx.Response(400, json=DISCOUNT_ERROR)
        if stage == "import":
            return httpx.Response(200, json={"errors": [DISCOUNT_ERROR]})
        if stage == "prices":
            return httpx.Response(200, json={"result": [{
                "offer_id": OFFER, "product_id": PRODUCT, "updated": False,
                "errors": [{"code": "discount_too_big"}],
            }]})
        result = cabinet.response(POLL, data)
        cabinet.task_id += 1
        if stage == "poll":
            result["result"]["items"][0].update(status="failed", errors=[DISCOUNT_ERROR])
        else:
            cabinet.product["statuses"]["status_failed"] = "imported"
            cabinet.product["errors"] = [DISCOUNT_ERROR]
        return httpx.Response(200, json=result)

    async def dispatch(data):
        if len(cabinet.bodies(endpoint)) == 1:
            return await reject_once(data)
        return httpx.Response(200, json=cabinet.response(endpoint, data))

    async def first_poll(data):
        del cabinet.replies[POLL]
        return await reject_once(data)

    if stage in ("poll", "info"):
        async def submit_again(data):
            if len(cabinet.bodies(IMPORT)) == 2:
                cabinet.product["statuses"]["status_failed"] = ""
                cabinet.product["errors"] = []
            return httpx.Response(200, json=cabinet.response(IMPORT, data))
        cabinet.replies[IMPORT] = submit_again
        cabinet.replies[POLL] = first_poll
    else:
        cabinet.replies[endpoint] = dispatch
    await cabinet.run(item_id)
    key = "prices" if endpoint == PRICES else "items"
    first, second = [body[key][0] for body in cabinet.bodies(endpoint)]
    assert first.pop("old_price") == "1000"
    assert first == second and second["price"] == "800"
    item, _, logs = await cabinet.state(item_id)
    assert item.price == 800 and len(logs) == 1
    assert item.old_price == (700 if endpoint == PRICES else None)


@pytest.mark.parametrize("other", [True, False])
async def test_discount_retry_stops_on_mixed_or_repeated_error(cabinet, other):
    item_id = await cabinet.card()
    errors = [DISCOUNT_ERROR] + ([{"code": "attribute_invalid"}] if other else [])

    async def refuse(data):
        return httpx.Response(200, json={"errors": errors})

    cabinet.replies[IMPORT] = refuse
    await cabinet.run(item_id, expect="failed")
    assert len(cabinet.bodies(IMPORT)) == (1 if other else 2)
    assert not (await cabinet.state(item_id))[2]


@pytest.mark.parametrize("status", ["draft", "active", "archived"])
async def test_resumed_discount_rejection_uses_new_task_and_fresh_photos(cabinet, status):
    item_id = await cabinet.card(status=status, price=800)

    async def lost(data):
        raise httpx.ReadTimeout("poll interrupted")

    cabinet.replies[POLL] = lost
    await cabinet.run(item_id, action="restore" if status == "archived" else "upload", expect="failed")
    fresh = "https://ir.ozone.ru/s3/employee.jpg"
    cabinet.product.update(primary_image=[fresh], images=[])

    async def rejected(data):
        result = cabinet.response(POLL, data)
        result["result"]["items"][0].update(status="failed", errors=[DISCOUNT_ERROR])
        cabinet.task_id += 1
        cabinet.replies[POLL] = lost
        return httpx.Response(200, json=result)

    cabinet.replies[POLL] = rejected
    await cabinet.run(item_id, action="poll", expect="failed")
    _, listing, logs = await cabinet.state(item_id)
    assert not logs and listing.last_task_id == TASK + 1
    assert listing.last_error_json["publication"]["old_price_mode"] == "omit"
    sent = cabinet.bodies(IMPORT)[1]["items"][0]
    assert sent["primary_image"] == fresh and sent["images"] == []
    assert "old_price" not in sent and sent["price"] == "800"
    del cabinet.replies[POLL]
    await cabinet.run(item_id, action="poll")
    item, listing, logs = await cabinet.state(item_id)
    assert len(logs) == 1 and item.price == 800 and item.old_price is None
    assert listing.restore_stage == "none" and len(cabinet.bodies(IMPORT)) == 2
