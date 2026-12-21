"""Restoration must survive uncertain Ozon responses without repeating destructive steps."""

import asyncio

import httpx
import pytest
from sqlalchemy import select

from backend.db.models import BookDetails, CategoryProfile, Item, OzonListing, SkuAllocation, SkuCounter, SkuHistory, User
from backend.services import assign_sku_to_listing, upload_restore
from backend.services.worker import recover_interrupted_jobs
from backend.tests.test_media_api import studio
from backend.tests.upload_harness import (
    COVER, DOWNLOADED, EXTRA, IMPORT, INFO, LEGACY, OFFER, POLL, PRICES, PROBE, PRODUCT,
    RENAME, TASK, TEMPLATE, UNARCHIVE, cabinet,
)


async def assert_renamed(cabinet, item_id):
    item, listing, logs = await cabinet.state(item_id)
    assert item.workflow_status == "ozon_needs_photos"
    assert not item.field_meta_json.get("restoration")
    assert not item.field_meta_json.get("has_unpublished_changes")
    assert listing.ozon_status == "active" and listing.ozon_product_id == PRODUCT
    assert listing.restore_stage == "none" and listing.pending_offer_id is None
    assert cabinet.product["offer_id"] == listing.offer_id == "TSBK99010"
    assert listing.last_pushed_template_url == TEMPLATE
    assert listing.last_pushed_template_cdn_url == DOWNLOADED
    log, = logs
    assert (log.operation_type, log.offer_id, log.user_id) == ("restore_renamed", listing.offer_id, cabinet.user)
    async with cabinet.factory() as session:
        hist, = (await session.scalars(select(SkuHistory))).all()
        allocation, = (await session.scalars(select(SkuAllocation))).all()
        assert (hist.old_offer_id, hist.new_offer_id, hist.item_id) == (LEGACY, listing.offer_id, item_id)
        assert allocation.offer_id == listing.offer_id and allocation.allocation_reason == "restore_rename"


@pytest.mark.parametrize("already_active", [False, True])
async def test_restore_submits_under_old_offer_and_verifies_task_and_price_before_rename(cabinet, already_active):
    item_id = await cabinet.card(status="archived")
    cabinet.product["is_archived"] = not already_active
    cabinet.price_applied = False
    stages = {}

    def record(path):
        async def handler(data):
            _, listing, logs = await cabinet.state(item_id)
            stages[path] = listing.restore_stage, listing.offer_id, listing.last_task_id, len(logs)
            return httpx.Response(200, json=cabinet.response(path, data))
        return handler

    for path in (IMPORT, POLL, RENAME):
        cabinet.replies[path] = record(path)
    await cabinet.run(item_id, "restore")
    assert stages[IMPORT][:2] == ("unarchived", LEGACY)
    assert stages[POLL] == ("attributes_submitted", LEGACY, TASK, 0)
    assert stages[RENAME][0:2] == ("attributes_submitted", LEGACY) and stages[RENAME][3] == 0
    assert cabinet.bodies(INFO)[0] == {"product_id": [PRODUCT]}
    assert cabinet.paths.count(UNARCHIVE) == int(not already_active)
    assert [p for p in cabinet.paths if p not in {INFO, UNARCHIVE}] == [IMPORT, POLL, PRICES, RENAME]
    assert INFO in cabinet.paths[cabinet.paths.index(POLL) + 1:cabinet.paths.index(PRICES)]
    assert INFO in cabinet.paths[cabinet.paths.index(PRICES) + 1:cabinet.paths.index(RENAME)]
    assert INFO in cabinet.paths[cabinet.paths.index(RENAME) + 1:]
    sent, = cabinet.bodies(IMPORT)[0]["items"]
    assert sent["offer_id"] == LEGACY and sent["images"] == [TEMPLATE] and not sent.get("primary_image")
    assert (sent["price"], sent["old_price"], sent["weight"]) == ("504", "630", 350)
    assert not {"stock", "stocks"} & sent.keys()
    assert cabinet.bodies(PRICES)[0]["prices"][0]["offer_id"] == LEGACY
    await assert_renamed(cabinet, item_id)


async def test_restore_keeps_standard_offer_without_consuming_a_pool_number(cabinet):
    item_id = await cabinet.card(status="archived", offer=OFFER)
    cabinet.task_status = "skipped"
    await cabinet.run(item_id, "restore")
    assert RENAME not in cabinet.paths and POLL in cabinet.paths
    item, listing, logs = await cabinet.state(item_id)
    assert item.workflow_status == "ozon_needs_photos"
    assert listing.restore_stage == "none" and listing.offer_id == OFFER
    assert [(row.operation_type, row.offer_id) for row in logs] == [("restore_kept_sku", OFFER)]
    async with cabinet.factory() as session:
        assert await session.scalar(select(SkuAllocation)) is None
        assert await session.scalar(select(SkuHistory)) is None


@pytest.mark.parametrize("lost", [UNARCHIVE, POLL, RENAME])
async def test_restore_reconciles_product_on_retry_without_replaying_completed_writes(cabinet, lost):
    item_id = await cabinet.card(status="archived")

    async def lose_reply(data):
        cabinet.response(lost, data)
        if lost == POLL:
            raise httpx.ConnectError("offline")
        raise httpx.ReadTimeout("response lost")

    cabinet.replies[lost] = lose_reply
    await cabinet.run(item_id, "restore", expect="failed")
    _, listing, logs = await cabinet.state(item_id)
    assert cabinet.paths.count(lost) == 1
    assert not logs and not (listing.last_error_json or {}).get("fallback")
    assert listing.offer_id == LEGACY
    if lost != UNARCHIVE:
        assert listing.restore_stage == "attributes_submitted"
    if lost == POLL:
        assert listing.last_task_id == TASK and RENAME not in cabinet.paths
    async with cabinet.factory() as session:
        assert await session.scalar(select(SkuHistory)) is None
    before = len(cabinet.calls)
    del cabinet.replies[lost]
    await cabinet.run(item_id, "restore")
    assert cabinet.calls[before] == (INFO, {"product_id": [PRODUCT]})
    for path in (UNARCHIVE, IMPORT, RENAME):
        assert cabinet.paths.count(path) == 1
    await assert_renamed(cabinet, item_id)


@pytest.mark.parametrize("failure", ["task", "postcheck", "rename_reply", "unconfirmed_rename"])
async def test_restore_never_finalizes_from_a_false_success(cabinet, failure):
    item_id = await cabinet.card(status="archived")
    if failure == "task":
        cabinet.task_status = "failed"
        cabinet.task_errors = [{"code": "attribute_invalid", "attribute_id": 4184}]
    elif failure == "postcheck":
        cabinet.product["statuses"]["status_failed"] = "validation"
    else:
        async def fail_rename(data):
            return httpx.Response(200, json={} if failure == "rename_reply" else {"errors": []})

        cabinet.replies[RENAME] = fail_rename

    await cabinet.run(item_id, "restore", expect="failed")
    item, listing, logs = await cabinet.state(item_id)
    assert POLL in cabinet.paths
    assert (RENAME in cabinet.paths) is (failure in {"rename_reply", "unconfirmed_rename"})
    assert not logs and not (listing.last_error_json or {}).get("fallback")
    assert listing.offer_id == LEGACY
    assert item.field_meta_json["has_unpublished_changes"]
    async with cabinet.factory() as session:
        assert await session.scalar(select(SkuHistory)) is None
    denied = await cabinet.client.post(f"/api/uploads/{item_id}/fallback?account_id={cabinet.account}")
    assert denied.status_code == 409, denied.text


@pytest.mark.parametrize("refusal", ["rename", "category"])
async def test_only_explicit_restore_refusal_opens_fallback_with_a_fresh_sku(cabinet, refusal):
    item_id = await cabinet.card(status="archived")
    if refusal == "rename":
        async def reject(data):
            collision = PROBE["step_4_6_rename_error_codes"]["collision_with_existing"]["response"]
            return httpx.Response(200, json=collision)

        cabinet.replies[RENAME] = reject
    else:
        cabinet.task_status = "failed"
        cabinet.task_errors = [{"code": "category_obsolete", "message": "Устаревшая категория"}]
    await cabinet.run(item_id, "restore", expect="failed")
    _, listing, logs = await cabinet.state(item_id)
    assert (RENAME in cabinet.paths) is (refusal == "rename")
    assert listing.last_error_json["fallback"] and not logs
    card = (await cabinet.client.get(f"/api/items/{item_id}")).json()
    assert card["listings"][0]["can_fallback"] is True
    assert listing.offer_id == LEGACY
    before = len(cabinet.calls)
    path = f"/api/uploads/{item_id}/fallback?account_id={cabinet.account}"
    response = await cabinet.client.post(path)
    assert response.status_code in {200, 201}, response.text
    result = response.json()
    assert result["id"] != item_id and result["workflow_status"] == "draft"
    assert (await cabinet.client.post(path)).json()["id"] == result["id"]
    assert result["price"] == 504 and result["book_details"]["isbn_clean"] == "9780306406157"
    new, = result["listings"]
    assert new["ozon_product_id"] is None and new["ozon_status"] == "draft"
    assert new["offer_id"].startswith("TSBK") and new["offer_id"] != listing.pending_offer_id
    _, source, _ = await cabinet.state(item_id)
    assert source.ozon_product_id == PRODUCT and source.offer_id == LEGACY
    assert IMPORT not in cabinet.paths[before:]
    async with cabinet.factory() as session:
        assert await session.scalar(select(SkuHistory)) is None


@pytest.fixture
async def fallback_archive(cabinet):
    item_id = await cabinet.card(status="archived", title="Сборник", review=False, resolve=False)
    async with cabinet.factory.begin() as session:
        (await session.get(Item, item_id)).annotation_final = "Сюжет\n\nСостояние:"
        listing = await session.scalar(select(OzonListing).where(OzonListing.item_id == item_id))
        listing.last_task_id = 55555
        listing.last_error_json = {"fallback": True, "observed_price": "400", "price_quarantine": True}
    return item_id, f"/api/uploads/{item_id}/fallback?account_id={cabinet.account}"


@pytest.mark.parametrize(("locked", "base_title"), [
    pytest.param([], "Сборник", id="automatic"),
    pytest.param(["title"], "Сборник", id="manual-title"),
    pytest.param(["annotation_final"], "Сборник", id="manual-annotation"),
    pytest.param([], None, id="legacy-title"),
])
async def test_fallback_rebuilds_only_unlocked_texts(cabinet, fallback_archive, locked, base_title):
    item_id, path = fallback_archive
    async with cabinet.factory.begin() as session:
        item = await session.get(Item, item_id)
        item.manual_locks_json = locked
        item.base_title = base_title
        if "title" in locked:
            item.title = "Ручной заголовок"
        if "annotation_final" in locked:
            item.annotation_final = "Ручная аннотация"

    response = await cabinet.client.post(path)
    assert response.status_code == 200, response.text
    draft = response.json()
    assert draft["base_title"] == "Сборник" and draft["annotation_plot"] == "Сюжет"
    response = await cabinet.client.patch(f"/api/items/{draft['id']}", json={
        "base_version": draft["version"],
        "dirty_fields": {"defect_chips_json": ["Потёртости"], "annotation_plot": "Новый сюжет"},
    })
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["title"] == ("Ручной заголовок" if "title" in locked else "Сборник (дефект)")
    assert updated["annotation_final"] == (
        "Ручная аннотация" if "annotation_final" in locked else "Новый сюжет\nСостояние: Потёртости"
    )
    assert set(updated["manual_locks_json"]) & {"title", "annotation_final"} == set(locked)


@pytest.mark.parametrize(("field", "expected"), [("observed_price", "400"), ("last_task_id", None)])
async def test_fallback_clears_source_task_and_keeps_observed_price(cabinet, fallback_archive, field, expected):
    item_id, path = fallback_archive
    response = await cabinet.client.post(path)
    assert response.status_code == 200, response.text
    source = await cabinet.client.get(f"/api/items/{item_id}")
    assert source.status_code == 200, source.text
    listing, = source.json()["listings"]
    assert listing[field] == expected
    assert listing["price_quarantine"] is True
    assert listing["can_fallback"] is False and listing["can_poll"] is False


async def test_fallback_does_not_create_book_details_for_vinyl(cabinet):
    async with cabinet.factory.begin() as session:
        profile = CategoryProfile(
            category_code="VN", sku_code="VN", display_name="Винил",
            ozon_category_id=46590429, ozon_type_id=971888493,
        )
        session.add(profile)
        await session.flush()
        session.add(SkuCounter(account_id=cabinet.account, category_code="VN", pool_start=99010, pool_end=99015,
                               last_number=99009))
        item = Item(
            category_code="VN", title="Пластинка", base_title="Пластинка", book_details=None,
            field_meta_json={"restoration": {"from_archive": True}},
            listings=[OzonListing(
                account_id=cabinet.account, ozon_status="archived", ozon_product_id=PRODUCT, offer_id="TSVN99003",
                ozon_category_id=profile.ozon_category_id, ozon_type_id=profile.ozon_type_id,
                last_error_json={"fallback": True},
            )],
        )
        session.add(item)

    response = await cabinet.client.post(f"/api/uploads/{item.id}/fallback?account_id={cabinet.account}")
    assert response.status_code == 200, response.text
    draft = response.json()
    assert draft["category_code"] == "VN" and draft["book_details"] is None
    async with cabinet.factory() as session:
        assert await session.get(BookDetails, draft["id"]) is None


@pytest.mark.parametrize("why", ["legacy", "review"])
async def test_restore_requires_review_and_clean_annotation_before_unarchive(cabinet, why):
    meta = {"annotation_plot": {"legacy_ozon_annotation": True}} if why == "legacy" else {}
    item_id = await cabinet.card(status="archived", review=why == "legacy", field_meta_json=meta)
    if why == "legacy":
        async with cabinet.factory.begin() as session:
            (await session.get(Item, item_id)).annotation_plot = None
    response = await cabinet.queue(item_id, action="restore")
    if response.status_code == 202:
        await cabinet.execute(response.json()[0]["id"], expect="failed")
    else:
        assert response.status_code in {409, 422}, response.text
    assert UNARCHIVE not in cabinet.paths and IMPORT not in cabinet.paths
    item, listing, logs = await cabinet.state(item_id)
    assert item.annotation_final == "Сюжет\nСостояние: хорошее"
    assert listing.restore_stage == "none" and not logs
    assert not (listing.last_error_json or {}).get("fallback")


async def test_restore_when_import_reply_is_lost_preserves_new_live_photo_on_retry(cabinet):
    item_id = await cabinet.card(status="archived")

    async def lose_task_id(data):
        cabinet.response(IMPORT, data)
        raise httpx.RemoteProtocolError("lost task_id")

    cabinet.replies[IMPORT] = lose_task_id
    await cabinet.run(item_id, "restore", expect="failed")
    _, listing, logs = await cabinet.state(item_id)
    assert listing.restore_stage == "unarchived" and not logs
    assert cabinet.paths.count(IMPORT) == 1 and RENAME not in cabinet.paths
    assert not (listing.last_error_json or {}).get("fallback")

    # The first request did reach Ozon. The employee has since replaced the image.
    cabinet.product.update(primary_image=[EXTRA], images=[])
    await cabinet.run(item_id, "restore", expect="failed")
    del cabinet.replies[IMPORT]
    await cabinet.run(item_id, "restore")
    first, second, retried = cabinet.bodies(IMPORT)
    assert second == retried
    assert first["items"][0]["images"] == [TEMPLATE]
    assert retried["items"][0]["primary_image"] == EXTRA
    assert retried["items"][0]["images"] == []
    assert cabinet.paths.count(UNARCHIVE) == 1 and cabinet.paths.count(RENAME) == 1
    _, listing, logs = await cabinet.state(item_id)
    assert listing.restore_stage == "none" and len(logs) == 1


async def test_worker_serializes_upload_restore_and_poll_in_one_lane(cabinet):
    item_id = await cabinet.card()
    other = await cabinet.card(status="archived")
    result = await cabinet.queue(item_id)
    assert result.status_code == 202
    assert (await cabinet.queue(other, action="restore")).status_code == 202
    # Hold the first handler open. The runner must not dispatch another publication type.
    started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_release(ctx):
        started.set()
        await release.wait()

    cabinet.worker.register_handler("ozon_upload", wait_for_release)
    first = await cabinet.worker.claim_next_job()
    task = cabinet.worker._spawn_job_task(first)
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        response = await cabinet.client.post(f"/api/jobs/{first.id}/cancel")
        assert response.status_code == 409, response.text
        assert await cabinet.worker.claim_next_job() is None
        assert "ozon_poll_task" not in cabinet.worker._eligible_job_types()
    finally:
        release.set()
        await task
    assert (await cabinet.worker.claim_next_job()).job_type == "ozon_restore"


@pytest.mark.parametrize("old_images", [[], [EXTRA]])
async def test_restore_does_not_confirm_previous_copies_images_as_the_reset(cabinet, old_images):
    item_id = await cabinet.card(status="archived")
    cabinet.product["images"] = old_images

    async def delayed_reset(data):
        result = cabinet.response(IMPORT, data)
        cabinet.product.update(primary_image=[COVER], images=old_images)
        return httpx.Response(200, json=result)

    cabinet.replies[IMPORT] = delayed_reset
    await cabinet.run(item_id, "restore")
    item, listing, _ = await cabinet.state(item_id)
    assert item.workflow_status == "ozon_needs_photos" and not listing.has_live_photos
    assert listing.last_pushed_template_cdn_url is None


async def test_open_archive_for_review_preserves_original_until_operator_extracts_plot(cabinet):
    item_id = await cabinet.card(status="archived")
    original = "Описание из старой карточки\nСтарый подвал"
    async with cabinet.factory.begin() as session:
        item = await session.get(Item, item_id)
        item.workflow_status = "archived"
        item.dimensions_include_packaging = False
        item.annotation_plot, item.annotation_final = None, original
        item.field_meta_json = {"annotation_plot": {"legacy_ozon_annotation": True}}
    path = f"/api/uploads/{item_id}/review?account_id={cabinet.account}"
    opened = await cabinet.client.post(path)
    assert opened.status_code == 200, opened.text
    card = opened.json()
    assert card["workflow_status"] == "review" and card["dimensions_include_packaging"] is True
    assert card["review_confirmed"] is False
    listing, = card["listings"]
    assert listing["ozon_status"] == "archived" and listing["restore_stage"] == "none"
    assert listing["offer_id"] == LEGACY and listing["ozon_product_id"] == PRODUCT
    for name in ("price", "title", "annotation_final", "defect_chips_json", "defect_notes"):
        entry = card["field_meta_json"][name]
        assert entry["status"] == "yellow" and entry["restore_review"] is True
    assert card["annotation_final"] == original
    assert (await cabinet.client.post(path)).json() == card
    assert (await cabinet.queue(item_id, action="upload")).status_code == 409
    updated = await cabinet.client.patch(f"/api/items/{item_id}", json={
        "base_version": card["version"], "dirty_fields": {"annotation_plot": "Чистый сюжет"},
    })
    assert updated.status_code == 200, updated.text
    clean = updated.json()
    assert not clean["field_meta_json"]["annotation_plot"].get("legacy_ozon_annotation")
    assert clean["annotation_final"] == "Чистый сюжет\nСостояние:"
    assert not cabinet.calls


@pytest.mark.parametrize("body", [{"result": False}, {"errors": [{"message": "Отказ"}]}, {}])
async def test_unarchive_requires_explicit_success_before_reset_or_rename(cabinet, body):
    item_id = await cabinet.card(status="archived")

    async def deny(data):
        return httpx.Response(200, json=body)

    cabinet.replies[UNARCHIVE] = deny
    await cabinet.run(item_id, "restore", expect="failed")
    item, listing, logs = await cabinet.state(item_id)
    assert cabinet.paths == [INFO, UNARCHIVE]
    assert listing.restore_stage == "none" and listing.offer_id == LEGACY
    assert not logs and not listing.last_error_json.get("fallback")
    assert item.field_meta_json["restoration"] and item.field_meta_json["has_unpublished_changes"]


async def test_restart_after_confirmed_rename_only_finalizes_once(cabinet, monkeypatch):
    item_id = await cabinet.card(status="archived")

    async def interruption(*args):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(upload_restore, "finish", interruption)
        with pytest.raises(asyncio.CancelledError):
            await cabinet.run(item_id, "restore")
    _, listing, logs = await cabinet.state(item_id)
    assert listing.restore_stage == "offer_id_updated" and not logs
    assert listing.offer_id == cabinet.product["offer_id"] == "TSBK99010"
    assert listing.pending_offer_id is None and listing.last_task_id == TASK
    report = await recover_interrupted_jobs(cabinet.factory)
    assert len(report.failed_ids) == 1
    before = len(cabinet.calls)
    await cabinet.run(item_id, "restore")
    assert cabinet.calls[before] == (INFO, {"product_id": [PRODUCT]})
    assert cabinet.paths.count(IMPORT) == cabinet.paths.count(RENAME) == 1
    assert cabinet.paths.count(UNARCHIVE) == 1
    await assert_renamed(cabinet, item_id)


async def test_photo_button_ignores_stale_archive_cover_while_waiting_for_template(cabinet):
    item_id = await cabinet.card(status="archived")

    async def waiting_for_download(data):
        result = cabinet.response(IMPORT, data)
        cabinet.product.update(primary_image=[COVER], images=[EXTRA])
        return httpx.Response(200, json=result)

    cabinet.replies[IMPORT] = waiting_for_download
    await cabinet.run(item_id, "restore")
    check = f"/api/catalog/{item_id}/check-photos?account_id={cabinet.account}"
    assert (await cabinet.client.post(check)).json() == {"outcome": "incomplete"}
    item, listing, _ = await cabinet.state(item_id)
    assert item.workflow_status == "ozon_needs_photos" and not listing.has_live_photos
    assert not listing.last_pushed_template_cdn_url
    cabinet.product.update(primary_image=[DOWNLOADED], images=[])
    assert (await cabinet.client.post(check)).json() == {"outcome": "checked"}
    _, listing, _ = await cabinet.state(item_id)
    assert listing.last_pushed_template_cdn_url == DOWNLOADED


@pytest.mark.parametrize("old_offer", [OFFER, LEGACY])
async def test_restore_after_switching_sku_format_keeps_old_standard_or_assigns_next_number(cabinet, old_offer):
    async with cabinet.factory.begin() as session:
        (await session.get(User, cabinet.user)).role = "admin"
        counter = await session.get(SkuCounter, (cabinet.account, "BK"))
        counter.last_number = counter.pool_end = 99_999
    item_id = await cabinet.card(status="archived", offer=old_offer)
    path = f"/api/settings/accounts/{cabinet.account}"
    changed = await cabinet.client.put(path, json={
        "name": "Тестовый кабинет",
        "profile_overrides_json": {"BK": {
            "sku_code": "BOOK", "sku_shop_separator": "-", "sku_number_separator": "_",
        }},
    })
    assert changed.is_success, changed.text
    # Repeat a settings save before restore to verify that public round trips retain history.
    unchanged = await cabinet.client.put(path, json={
        "name": "Тестовый кабинет", "profile_overrides_json": changed.json()["profile_overrides_json"],
    })
    assert unchanged.is_success

    pool = await cabinet.client.post(f"{path}/pools/BK", json={"count": 2})
    assert pool.is_success, pool.text
    assert pool.json()["remainder_start_offer_id"] == "TS-BOOK_100000"
    await cabinet.run(item_id, "restore")

    _, listing, logs = await cabinet.state(item_id)
    if old_offer == OFFER:
        assert RENAME not in cabinet.paths
        assert listing.offer_id == old_offer
        assert logs[0].operation_type == "restore_kept_sku"
    else:
        assert cabinet.bodies(RENAME)[0]["update_offer_id"] == [
            {"offer_id": old_offer, "new_offer_id": "TS-BOOK_100000"},
        ]
        assert listing.offer_id == "TS-BOOK_100000"
        assert logs[0].operation_type == "restore_renamed"

    # The fixture keeps one remote product at a time. Start the new-card scenario with an empty cabinet.
    cabinet.product = None
    draft_id = await cabinet.card()
    expected_number = 100_000 if old_offer == OFFER else 100_001
    expected_offer = f"TS-BOOK_{expected_number}"
    if old_offer == OFFER:
        async with cabinet.factory() as session:
            assigned = await assign_sku_to_listing(session, item_id=draft_id, account_id=cabinet.account)
            assert (assigned.number, assigned.offer_id) == (expected_number, expected_offer)
    await cabinet.run(draft_id, "upload")
    assert cabinet.bodies(IMPORT)[-1]["items"][0]["offer_id"] == expected_offer


@pytest.mark.parametrize("old_offer", ["TS-MC_00042", "LEGACY-CS-9"])
async def test_restore_and_upload_use_four_digit_cassette_min_digits_and_keep_old_five_digit(
    cabinet, old_offer,
):
    from backend.db.models import CategoryProfile, OzonAccount

    async with cabinet.factory.begin() as session:
        (await session.get(User, cabinet.user)).role = "admin"
        account = await session.get(OzonAccount, cabinet.account)
        account.profile_overrides_json = {
            "CS": {
                "sku_code": "MC",
                "sku_shop_separator": "-",
                "sku_number_separator": "_",
                "sku_previous_prefixes": ["TSCS"],
            },
        }
        cs = await session.get(CategoryProfile, "CS")
        if cs is None:
            cs = CategoryProfile(
                category_code="CS",
                sku_code="CS",
                sku_min_digits=4,
                sku_previous_min_digits_json=[5],
                display_name="Кассеты",
                ozon_category_id=200001485,
                ozon_type_id=971445087,
                template_image_url=TEMPLATE,
            )
            session.add(cs)
        else:
            cs.sku_min_digits = 4
            cs.sku_previous_min_digits_json = [5]
            cs.ozon_category_id = 200001485
            cs.ozon_type_id = 971445087
            cs.template_image_url = TEMPLATE

    item_id = await cabinet.card(category_code="CS", status="archived", offer=old_offer)

    if old_offer == "TS-MC_00042":
        # Legacy 5-digit `TS-MC_00042` occupies number 42 and blocks reserving 42..43.
        blocked_pool = await cabinet.client.post(
            f"/api/settings/accounts/{cabinet.account}/pools/CS",
            json={"start_number": 42, "count": 2},
        )
        assert blocked_pool.status_code == 409
        pool = await cabinet.client.post(
            f"/api/settings/accounts/{cabinet.account}/pools/CS",
            json={"start_number": 43, "count": 2},
        )
        assert pool.is_success, pool.text
        assert pool.json()["remainder_start_offer_id"] == "TS-MC_0043"
    else:
        pool = await cabinet.client.post(
            f"/api/settings/accounts/{cabinet.account}/pools/CS",
            json={"start_number": 42, "count": 2},
        )
        assert pool.is_success, pool.text
        assert pool.json()["remainder_start_offer_id"] == "TS-MC_0042"

    await cabinet.run(item_id, "restore")

    _, listing, logs = await cabinet.state(item_id)
    if old_offer == "TS-MC_00042":
        assert RENAME not in cabinet.paths
        assert listing.offer_id == "TS-MC_00042"
        assert logs[0].operation_type == "restore_kept_sku"
    else:
        assert cabinet.bodies(RENAME)[0]["update_offer_id"] == [
            {"offer_id": old_offer, "new_offer_id": "TS-MC_0042"},
        ]
        assert listing.offer_id == "TS-MC_0042"
        assert logs[0].operation_type == "restore_renamed"

    cabinet.product = None
    draft_id = await cabinet.card(category_code="CS")
    await cabinet.run(draft_id, "upload")
    assert cabinet.bodies(IMPORT)[-1]["items"][0]["offer_id"] == "TS-MC_0043"
