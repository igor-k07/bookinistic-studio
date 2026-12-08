from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone

import httpx
import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import selectinload

from backend.config import PROJECT_ROOT, Settings
from backend.db.models import (
    BackgroundJob, CategoryProfile, Item, ItemPhoto, ItemRawSnapshot, OzonAccount, OzonCategoryAttribute,
    OzonDictionaryCache, OzonDictionaryMiss, OzonListing,
)
from backend.db.session import for_update_if_supported, lock_for_write
from backend.main import create_app
from backend.services import ozon_client
from backend.services.ozon_client import (
    MAX_RETRY_WAIT_SECONDS, PRODUCT_BATCH_LIMIT, OzonClient, OzonHTTPError, OzonResponseError,
)
from backend.services.ozon_sku_check import OzonSkuChecker
from backend.services.ozon_sync import (
    CatalogProduct, CatalogSyncResult, batches, check_photos, importer, read_photo_observation, sync_catalog,
)
from backend.services.templates import build_annotation, rebuild_item_texts
from backend.services.worker import BackgroundWorker, JobExecutionContext, cancel_job, enqueue_job
from backend.tests.factories import seed_test_account_and_bk_profile
from scripts import import_ozon_test


def sample(file):
    return json.loads((PROJECT_ROOT / "docs" / "ozon-samples" / file).read_text(encoding="utf-8"))


def mock_client(handler):
    return httpx.AsyncClient(base_url="https://api-seller.ozon.ru", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("info", [
    {"primary_image": ["https://ir.ozone.ru/cover.jpg", "https://ir.ozone.ru/back.jpg"]},
    {"primary_image": "https://ir.ozone.ru/cover.jpg", "images": []},
    {"primary_image": [], "images": [None]},
    {"primary_image": [], "images": [" "]},
])
def test_photo_observation_rejects_incomplete_product_info(info):
    assert read_photo_observation(info) is None


def test_photo_readiness_counts_distinct_cdn_urls_and_records_template():
    cover = "https://ir.ozone.ru/cover.jpg"
    back = "https://ir.ozone.ru/back.jpg"
    external_template = "https://shop.example/template.jpg"
    observation = read_photo_observation({"primary_image": [cover], "images": [cover]})
    assert observation is not None
    assert observation.cdn_urls == (cover,)
    assert observation.classify(template_url=None, template_cdn_url=None) == (False, None)
    assert observation.classify(template_url=external_template, template_cdn_url=None) == (False, cover)
    assert observation.classify(template_url=external_template, template_cdn_url=back) == (False, None)

    pair = read_photo_observation({"primary_image": [cover], "images": [cover, back]})
    assert pair is not None
    assert pair.cdn_urls == (cover, back)
    assert pair.classify(template_url=external_template, template_cdn_url=cover) == (True, None)


@pytest.fixture
async def persist_catalog_item(db_env):
    _, factory, _ = db_env
    async with factory() as session:
        _, account, profile = await seed_test_account_and_bk_profile(session)

    context = JobExecutionContext(
        job_id=1, job_type="ozon_catalog_sync", item_id=None, account_id=account.id,
        triggered_by_user_id=None, payload={}, attempts=1, session_factory=factory,
        settings=Settings(_env_file=None), is_cancelled=lambda: asyncio.sleep(0, result=False),
    )
    checks = sample("03_offer_id_check.json")["checks"]
    details = checks["v4_info_attributes_ALL"]["response"]["result"][0]
    info = next(row for row in checks["v3_info_list_by_offer_id"]["response"]["items"] if row["id"] == details["id"])

    async def persist(*, prices=None, measurements=None):
        product = CatalogProduct(
            product_id=info["id"], listed={}, info={**info, **(prices or {})},
            details={**details, **(measurements or {})},
        )
        result = CatalogSyncResult()
        await batches.save_products(context, [product], {"BK": profile}, {}, {}, result)
        assert result.added == 1
        async with factory() as session:
            return (await session.scalars(select(Item))).one()

    return persist


@pytest.mark.parametrize(("price", "old_price", "expected_price", "expected_old_price"), [
    pytest.param("1004.00", "0.00", 1004, None, id="empty-old-price"),
    pytest.param("1004.50", "1406.50", 1005, 1407, id="positive-prices-round-half-up"),
    pytest.param("0.00", "0.49", 0, 0, id="positive-old-price-rounds-to-zero"),
])
async def test_import_prices(persist_catalog_item, price, old_price, expected_price, expected_old_price):
    item = await persist_catalog_item(prices={"price": price, "old_price": old_price, "currency_code": "RUB"})

    assert item.price == expected_price
    assert item.old_price == expected_old_price


@pytest.mark.parametrize(("dimension_unit", "weight", "weight_unit", "expected_dimensions", "expected_weight"), [
    pytest.param("CM", 0.3, "KG", (200, 130, 20), 300, id="uppercase-cm-and-kg"),
    pytest.param(" cM\t", 0.3, "\tKg ", (200, 130, 20), 300, id="mixed-case-and-whitespace"),
    pytest.param(" mM ", 300, " G ", (20, 13, 2), 300, id="millimeters-and-grams"),
    pytest.param("inch", 0.3, "kg", (None, None, None), 300, id="unknown-dimension-unit"),
    pytest.param("cm", 0.3, "lb", (200, 130, 20), None, id="unknown-weight-unit"),
])
async def test_import_measurements(
    persist_catalog_item, dimension_unit, weight, weight_unit, expected_dimensions, expected_weight,
):
    item = await persist_catalog_item(measurements={
        "depth": 20, "width": 13, "height": 2, "dimension_unit": dimension_unit,
        "weight": weight, "weight_unit": weight_unit,
    })

    assert (item.length_mm, item.width_mm, item.height_mm) == expected_dimensions
    assert item.weight_g == expected_weight
    assert item.dimensions_include_packaging is True


@pytest.mark.parametrize(("field", "value"), [
    ("pending_offer_id", "TSBK00002"),
    ("ozon_status", "processing"),
    ("restore_stage", "unarchived"),
    ("job_type", "ozon_poll_task"),
])
async def test_catalog_refresh_uses_state_committed_while_waiting_for_item(db_env, monkeypatch, field, value):
    _, factory, _ = db_env
    async with factory() as session:
        _, account, profile = await seed_test_account_and_bk_profile(session)
        item = Item(title="Книга", workflow_status="archived")
        listing = OzonListing(
            item=item, account_id=account.id, ozon_product_id=712345,
            offer_id="TSBK00001", ozon_status="archived",
        )
        session.add(item)
        await session.commit()
        item_id, account_id, listing_id = item.id, account.id, listing.id

    product = CatalogProduct(
        product_id=712345,
        listed={"product_id": 712345},
        info={"id": 712345, "offer_id": "TSBK00001", "is_archived": False, "primary_image": [], "images": []},
        details={},
    )
    products = [product]
    if field == "pending_offer_id":
        products.append(CatalogProduct(
            product_id=712346, listed={}, info={"id": 712346, "offer_id": value}, details={},
        ))

    async def allow_commit_before_item_lock(_session):
        # Skip only the importer's upfront SQLite write lock to model PostgreSQL's unlocked discovery.
        # Both sessions still run the real lock_for_write helper for their locking reads.
        pass

    lock_queries = []
    cached_listing = None

    async def commit_before_item_lock(session, stmt):
        nonlocal cached_listing
        dialect = postgresql.dialect()
        lock_queries.append(str(for_update_if_supported(stmt, dialect).compile(dialect=dialect)))
        if stmt.column_descriptions[0]["entity"] is Item:
            # Keep an old identity in the importer session to exercise populate_existing.
            cached_listing = await session.get(OzonListing, listing_id)
            async with factory() as writer:
                await lock_for_write(writer, select(Item).where(Item.id == item_id))
                if field == "job_type":
                    await enqueue_job(writer, job_type=value, item_id=item_id, account_id=account_id)
                else:
                    changed = await writer.get(OzonListing, listing_id)
                    setattr(changed, field, value)
                await writer.commit()
            if field != "job_type":
                assert getattr(cached_listing, field) != value
        return await lock_for_write(session, stmt)

    monkeypatch.setattr(batches, "begin_immediate_if_sqlite", allow_commit_before_item_lock)
    monkeypatch.setattr(batches, "lock_for_write", commit_before_item_lock)
    context = JobExecutionContext(
        job_id=1, job_type="ozon_catalog_sync", item_id=None, account_id=account_id,
        triggered_by_user_id=None, payload={}, attempts=1, session_factory=factory,
        settings=Settings(_env_file=None), is_cancelled=lambda: asyncio.sleep(0, result=False),
    )
    result = CatalogSyncResult()
    await batches.save_products(context, products, {"BK": profile}, {}, {}, result)

    assert (result.added, result.refreshed, result.skipped) == (0, 0, len(products))
    item_sql, listing_sql = lock_queries
    assert "ORDER BY items.id FOR UPDATE" in item_sql
    assert "ORDER BY ozon_listings.item_id, ozon_listings.id FOR UPDATE" in listing_sql
    if field != "job_type":
        assert getattr(cached_listing, field) == value
    async with factory() as session:
        saved = await session.get(OzonListing, listing_id)
        item = await session.get(Item, item_id)
        assert saved.synced_at is None
        assert item.workflow_status == "archived"
        assert await session.get(ItemRawSnapshot, item_id) is None


class RetryClock:
    def __init__(self):
        self.seconds = 0.0
        self.waits = []

    def monotonic(self):
        return self.seconds

    async def sleep(self, seconds):
        self.waits.append(seconds)
        self.seconds += seconds


@pytest.fixture
def retry_clock(monkeypatch):
    clock = RetryClock()
    monkeypatch.setattr(ozon_client, "monotonic", clock.monotonic)
    monkeypatch.setattr(ozon_client, "sleep", clock.sleep)
    return clock


async def test_client_retries_protocol_timeout_and_throttle(retry_clock):
    checks = sample("03_offer_id_check.json")["checks"]
    responses = iter([
        httpx.RemoteProtocolError("disconnected"),
        httpx.ReadTimeout("timeout"),
        httpx.Response(200, json=checks["v3_info_list_by_offer_id"]["response"]),
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(200, json=checks["v4_info_attributes_ARCHIVED"]["response"]),
        httpx.Response(403),
    ])

    def handle(request):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    async with mock_client(handle) as http:
        client = OzonClient(http)
        assert isinstance((await client.product_info(offer_ids=["DP-B-00001"]))[0]["primary_image"], list)
        assert isinstance((await client.product_attributes([4876339819], "ARCHIVED"))[0]["primary_image"], str)
        with pytest.raises(OzonHTTPError, match="HTTP 403"):
            await client.can_generate_barcode()
    assert retry_clock.waits == [0.5, 1, 3]


async def test_product_attributes_preserves_request_at_batch_limit():
    ids = list(range(1, PRODUCT_BATCH_LIMIT + 1))
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        assert request.url.path == "/v4/product/info/attributes"
        return httpx.Response(200, json={"result": [{"id": ids[-1]}]})

    async with mock_client(handle) as http:
        assert await OzonClient(http).product_attributes(ids, "ARCHIVED") == [{"id": ids[-1]}]
    assert calls == [{
        "filter": {"product_id": ids, "visibility": "ARCHIVED"},
        "limit": PRODUCT_BATCH_LIMIT, "last_id": "",
    }]


async def test_product_attributes_empty_or_oversized_does_not_send_request():
    def handle(request):
        pytest.fail("product_attributes should not send a request")

    async with mock_client(handle) as http:
        client = OzonClient(http)
        assert await client.product_attributes([], "ALL") == []
        # Repeated IDs still occupy slots in the request payload.
        with pytest.raises(ValueError, match=str(PRODUCT_BATCH_LIMIT)):
            await client.product_attributes([1] * (PRODUCT_BATCH_LIMIT + 1), "ALL")


@pytest.mark.parametrize(("header", "expected"), [
    ("  3  ", 3), (" Wed, 21 Oct 2015 07:28:00 GMT ", 1),
    ("Wed, 21 Oct 2015 07:27:58 GMT", 0.5), ("not a date", 0.5),
    (" 00000000003 ", 3),
])
async def test_client_uses_retry_after_or_backoff(header, expected, retry_clock, monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2015, 10, 21, 7, 27, 59, tzinfo=timezone.utc)

    monkeypatch.setattr(ozon_client, "datetime", FixedDateTime)
    responses = iter([
        httpx.Response(429, headers={"Retry-After": header}),
        httpx.Response(200, json={"items": []}),
    ])
    async with mock_client(lambda request: next(responses)) as http:
        assert await OzonClient(http).product_info(offer_ids=["TS-BK-00001"]) == []
    assert retry_clock.waits == [expected]


@pytest.mark.parametrize("header", [" 11 ", "9" * 5000])
async def test_retry_after_over_budget_fails_without_early_retry(header, retry_clock):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": header})

    async with mock_client(handle) as http:
        client = OzonClient(http)
        with pytest.raises(OzonHTTPError, match="Retry-After.*10 с") as caught:
            await client.product_info(offer_ids=["TS-BK-00001"])
        assert caught.value.status_code == 429
        with pytest.raises(OzonHTTPError, match="Retry-After"):
            await client.can_generate_barcode()
    assert calls == ["/v3/product/info/list"]
    assert retry_clock.waits == []


@pytest.mark.parametrize(("second_pause", "waits"), [(4, [6, 4]), (5, [6])])
async def test_retry_wait_budget_is_cumulative(second_pause, waits, retry_clock):
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "6"}),
        httpx.Response(429, headers={"Retry-After": str(second_pause)}),
        httpx.Response(200, json={"items": []}),
    ])
    async with mock_client(lambda request: next(responses)) as http:
        client = OzonClient(http)
        if sum(waits) == MAX_RETRY_WAIT_SECONDS:
            assert await client.product_info(offer_ids=["TS-BK-00001"]) == []
        else:
            with pytest.raises(OzonHTTPError, match="Retry-After"):
                await client.product_info(offer_ids=["TS-BK-00001"])
            assert next(responses).status_code == 200
    assert retry_clock.waits == waits


async def test_retry_after_survives_reopening_client_for_same_account(retry_clock, monkeypatch):
    calls = []

    def handle(request):
        calls.append((request.headers["Client-Id"], retry_clock.seconds))
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json={"roles": []})

    monkeypatch.setattr(ozon_client, "_account_rate_limits", {})
    monkeypatch.setattr(ozon_client, "_credentials", lambda account, settings: {"Client-Id": str(account.id)})
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(handle))
    settings = Settings(_env_file=None)
    account = OzonAccount(id=1)
    async with OzonClient.for_account(account, settings) as client:
        with pytest.raises(OzonHTTPError, match="Retry-After"):
            await client.product_info(offer_ids=["TS-BK-00001"])
    async with OzonClient.for_account(account, settings) as client:
        with pytest.raises(OzonHTTPError, match="Retry-After"):
            await client.can_generate_barcode()
        async with OzonClient.for_account(OzonAccount(id=2), settings) as other:
            assert await other.can_generate_barcode() is False
        retry_clock.seconds = 25
        assert await client.can_generate_barcode() is False
    assert calls == [("1", 0), ("2", 0), ("1", 30)]
    assert retry_clock.waits == [5]


async def test_final_429_still_sets_retry_after_for_next_call(retry_clock):
    responses = iter([
        httpx.Response(429),
        httpx.Response(429),
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(200, json={"roles": []}),
    ])
    async with mock_client(lambda request: next(responses)) as http:
        client = OzonClient(http)
        with pytest.raises(OzonHTTPError, match=r"HTTP 429$"):
            await client.product_info(offer_ids=["TS-BK-00001"])
        assert retry_clock.waits == [0.5, 1]
        assert await client.can_generate_barcode() is False
    assert retry_clock.waits == [0.5, 1, 3]


async def test_catalog_and_dictionary_reject_stalled_cursors():
    def handle(request):
        if request.url.path == "/v3/product/list":
            return httpx.Response(200, json={"result": {"items": [{"product_id": 1}], "last_id": "same"}})
        return httpx.Response(200, json={"result": [], "has_next": True})

    async with mock_client(handle) as http:
        client = OzonClient(http)
        with pytest.raises(OzonResponseError, match="курсор"):
            _ = [page async for page in client.catalog_pages("ALL")]
        with pytest.raises(OzonResponseError, match="курсор"):
            _ = [page async for page in client.dictionary_pages(200001485, 971445087, 8229)]


async def test_sku_checker_reuses_info_list_and_detects_archived(monkeypatch):
    checks = sample("03_offer_id_check.json")["checks"]

    def handle(request):
        payload = json.loads(request.content)
        assert request.url.path == "/v3/product/info/list"
        assert set(payload) == {"offer_id"}
        options = checks["v3_info_list_by_offer_id"]["response"]["items"]
        return httpx.Response(200, json={"items": [row for row in options if row["offer_id"] in payload["offer_id"]]})

    @asynccontextmanager
    async def for_account(account, settings):
        async with mock_client(handle) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", for_account)
    checker = OzonSkuChecker(Settings(_env_file=None))
    matches = await checker.find_existing_offer_ids(account=OzonAccount(), offer_ids=["DP-B-00001-30"])
    assert matches[0].is_archived and matches[0].offer_id == "DP-B-00001-30"


@pytest.mark.parametrize(("raw_year", "expected_year"), [
    ("-1", None), ("0", 0), ("9999", 9999), ("10000", None), ("19850", None), ("1985.5", None),
])
async def test_import_book_year(db_env, monkeypatch, raw_year, expected_year):
    _, factory, _ = db_env
    checks = sample("03_offer_id_check.json")["checks"]
    details = checks["v4_info_attributes_ALL"]["response"]["result"][0]
    product_id = details["id"]
    info = next(row for row in checks["v3_info_list_by_offer_id"]["response"]["items"] if row["id"] == product_id)
    year_attr = next(row for row in details["attributes"] if row["id"] == 4081)
    year_attr["values"][0]["value"] = raw_year
    details["attributes"] = [year_attr]

    def handle(request):
        path = request.url.path
        if path == "/v3/product/list":
            visibility = json.loads(request.content)["filter"]["visibility"]
            items = [{"product_id": product_id}] if visibility == "ALL" else []
            return httpx.Response(200, json={"result": {"items": items, "last_id": ""}})
        if path == "/v3/product/info/list":
            return httpx.Response(200, json={"items": [info]})
        assert path == "/v4/product/info/attributes"
        return httpx.Response(200, json={"result": [details]})

    @asynccontextmanager
    async def for_account(account, settings):
        assert account.is_test
        async with mock_client(handle) as http:
            yield OzonClient(http)

    async def is_cancelled():
        return False

    monkeypatch.setattr(OzonClient, "for_account", for_account)
    async with factory() as session:
        account = OzonAccount(
            code="TS", name="Тестовый кабинет", is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID", api_key_env="OZON_TEST_API_KEY",
        )
        session.add(account)
        await session.commit()
        account_id = account.id

    context = JobExecutionContext(
        job_id=1, job_type="ozon_catalog_sync", item_id=None, account_id=account_id,
        triggered_by_user_id=None, payload={}, attempts=1, session_factory=factory,
        settings=Settings(_env_file=None), is_cancelled=is_cancelled,
    )
    assert (await sync_catalog(context)).added == 1
    async with factory() as session:
        item = (await session.scalars(select(Item).options(
            selectinload(Item.book_details), selectinload(Item.raw_snapshot),
        ))).one()
        assert item.book_details.year == expected_year
        assert item.raw_snapshot.raw_ozon_payload["attributes"]["attributes"] == [year_attr]


@pytest.mark.parametrize("photo_field", ["primary_image", "images"])
async def test_catalog_requires_two_distinct_cdn_photos(db_env, monkeypatch, photo_field):
    _, factory, _ = db_env
    media_probe = sample("05b_old_price_over_400_and_external_img.json")
    info = media_probe["external_image_settled"]["product_info"]["response"]["items"][0]
    product_id = info["id"]
    template_url = info.pop("primary_image")[0]
    info.pop("images")
    checks = sample("03_offer_id_check.json")["checks"]
    live_url = next(
        row["primary_image"][0] for row in checks["v3_info_list_by_offer_id"]["response"]["items"]
        if row["offer_id"] == "DP-B-00001"
    )
    observed_photos = {"primary_image": [], "images": [], photo_field: [template_url]}

    def handle(request):
        path = request.url.path
        payload = json.loads(request.content)
        if path == "/v3/product/list":
            items = [{"product_id": product_id, "offer_id": info["offer_id"], "archived": False}]
            return httpx.Response(200, json={"result": {
                "items": items if payload["filter"]["visibility"] == "ALL" else [], "last_id": "",
            }})
        if path == "/v3/product/info/list":
            assert payload == {"product_id": [product_id]}
            return httpx.Response(200, json={"items": [{**info, **observed_photos}]})
        assert path == "/v4/product/info/attributes"
        # Attributes agree that a photo exists, but cannot provide the authoritative observation.
        return httpx.Response(200, json={"result": [{"id": product_id, "primary_image": live_url}]})

    @asynccontextmanager
    async def for_account(account, settings):
        assert account.is_test
        async with mock_client(handle) as http:
            yield OzonClient(http)

    async def is_cancelled():
        return False

    monkeypatch.setattr(OzonClient, "for_account", for_account)
    async with factory() as session:
        account = OzonAccount(
            code="TS", name="Тестовый кабинет", is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID", api_key_env="OZON_TEST_API_KEY",
        )
        session.add(account)
        await session.commit()
        account_id = account.id

    context = JobExecutionContext(
        job_id=1, job_type="ozon_catalog_sync", item_id=None, account_id=account_id,
        triggered_by_user_id=None, payload={}, attempts=1, session_factory=factory,
        settings=Settings(_env_file=None), is_cancelled=is_cancelled,
    )
    query = select(OzonListing).options(selectinload(OzonListing.item).selectinload(Item.photos))

    async def assert_photo_state(is_ready, urls):
        async with factory() as session:
            listing = (await session.scalars(query)).one()
            assert listing.item.workflow_status == ("ready" if is_ready else "ozon_needs_photos")
            assert listing.has_live_photos is is_ready
            assert [photo.remote_url for photo in listing.item.photos] == urls

    assert (await sync_catalog(context)).added == 1
    await assert_photo_state(False, [template_url])

    for observed_photos, is_ready, urls in (
        ({"primary_image": [], "images": []}, False, []),
        ({"primary_image": [], "images": [], photo_field: [template_url]}, False, [template_url]),
        ({"primary_image": [template_url], "images": [template_url]}, False, [template_url]),
        ({"primary_image": [template_url], "images": [template_url, live_url]}, True, [template_url, live_url]),
        ({"primary_image": [], "images": [None]}, True, [template_url, live_url]),
        ({"primary_image": [live_url], "images": []}, False, [live_url]),
    ):
        assert (await sync_catalog(context)).refreshed == 1
        await assert_photo_state(is_ready, urls)


@pytest.fixture
def catalog_books():
    checks = sample("03_offer_id_check.json")["checks"]
    info = checks["v3_info_list_by_offer_id"]["response"]["items"]
    details = {row["id"]: row for row in checks["v4_info_attributes_ALL"]["response"]["result"]}
    return [(row, details[row["id"]]) for row in info if not row["is_archived"]]


@pytest.fixture
def mock_catalog(monkeypatch):
    def install(products, *, schema=None):
        info_by_id = {info["id"]: info for info, _ in products}
        details_by_id = {details["id"]: details for _, details in products}
        info_requests = []

        def handle(request):
            payload = json.loads(request.content)
            path = request.url.path
            if path == "/v3/product/list":
                items = [
                    {"product_id": key, "offer_id": info["offer_id"], "archived": info["is_archived"]}
                    for key, info in info_by_id.items()
                    if info["is_archived"] == (payload["filter"]["visibility"] == "ARCHIVED")
                ]
                return httpx.Response(200, json={"result": {"items": items, "last_id": ""}})
            if path == "/v3/product/info/list":
                info_requests.append(payload["product_id"])
                return httpx.Response(200, json={"items": [info_by_id[key] for key in payload["product_id"]]})
            if path == "/v4/product/info/attributes":
                assert payload["filter"]["visibility"] == "ALL"
                return httpx.Response(200, json={"result": [
                    details_by_id[key] for key in payload["filter"]["product_id"]
                ]})
            if path == "/v1/description-category/attribute" and schema is not None:
                for field in ("description_category_id", "type_id"):
                    assert payload[field] == schema[field]
                return httpx.Response(200, json=schema["api_call"]["response"])
            if path in {
                "/v1/description-category/attribute/values",
                "/v1/description-category/attribute/values/search",
            }:
                return httpx.Response(200, json={"result": [], "has_next": False})
            pytest.fail(f"Unexpected Ozon request: {path}")

        @asynccontextmanager
        async def for_account(account, settings):
            assert account.is_test and account.code == "TS"
            async with mock_client(handle) as http:
                yield OzonClient(http)

        monkeypatch.setattr(OzonClient, "for_account", for_account)
        return info_requests

    return install


@pytest.fixture
async def catalog_context(db_env, tmp_path):
    _, factory, _ = db_env
    async with factory() as session:
        account = OzonAccount(
            code="TS", name="Тестовый кабинет", is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID", api_key_env="OZON_TEST_API_KEY",
        )
        session.add(account)
        await session.commit()

    async def is_cancelled():
        return False

    return JobExecutionContext(
        job_id=1, job_type="ozon_catalog_sync", item_id=None, account_id=account.id,
        triggered_by_user_id=None, payload={}, attempts=1, session_factory=factory,
        settings=Settings(_env_file=None, data_dir=tmp_path), is_cancelled=is_cancelled,
    )


async def test_catalog_cancelled_between_committed_batches(catalog_context, catalog_books, mock_catalog, monkeypatch):
    ctx = catalog_context
    factory = ctx.session_factory
    first_id = catalog_books[0][0]["id"]
    info_requests = mock_catalog(catalog_books)
    monkeypatch.setattr(importer, "_CATALOG_BATCH_SIZE", 1)

    cancellation_committed = asyncio.Event()
    save_products = importer.save_products

    async def cancel_after_first_batch(context, products, *args, **kwargs):
        await save_products(context, products, *args, **kwargs)
        if products[0].product_id == first_id:
            # The next batch starts only after the real save and this cancellation commit.
            async with factory() as session:
                await cancel_job(session, context.job_id, reason="user_cancelled")
                await session.commit()
            cancellation_committed.set()

    monkeypatch.setattr(importer, "save_products", cancel_after_first_batch)
    async with factory() as session:
        job = await enqueue_job(session, job_type=ctx.job_type, account_id=ctx.account_id)
        await session.commit()
        job_id = job.id

    worker = BackgroundWorker(factory, settings=ctx.settings, handlers={ctx.job_type: sync_catalog})
    await worker.start()
    try:
        await asyncio.wait_for(cancellation_committed.wait(), timeout=5)
    finally:
        await worker.stop()

    assert info_requests == [[first_id]]
    async with factory() as session:
        job = await session.get(BackgroundJob, job_id)
        assert job.status == "cancelled" and job.finished_at is not None
        assert job.error_message == "user_cancelled"
        listing = (await session.scalars(select(OzonListing))).one()
        assert listing.ozon_product_id == first_id
        assert list(await session.scalars(select(Item.id))) == [listing.item_id]
        assert list(await session.scalars(select(ItemRawSnapshot.item_id))) == [listing.item_id]


@pytest.mark.parametrize("conflict_field", [
    "offer_id", "pending_offer_id", pytest.param(None, id="51-characters"),
])
async def test_catalog_skips_invalid_offer_and_keeps_draft(catalog_context, catalog_books, mock_catalog, conflict_field):
    ctx = catalog_context
    draft_offers = {
        "offer_id": "TSBK00001",
        "pending_offer_id": "TSBK00002" if conflict_field == "pending_offer_id" else None,
    }
    bad_offer = draft_offers[conflict_field] if conflict_field else "TSBK" + "1" * 47
    (bad_info, bad_details), (good_info, good_details) = catalog_books
    bad_info["offer_id"] = bad_details["offer_id"] = bad_offer
    if conflict_field is None:
        good_info["offer_id"] = good_details["offer_id"] = "TSBK" + "2" * 46
    info_requests = mock_catalog(catalog_books)
    async with ctx.session_factory() as session:
        draft = Item(title="Локальный черновик", workflow_status="draft", price=234)
        draft_listing = OzonListing(item=draft, account_id=ctx.account_id, ozon_status="draft", **draft_offers)
        session.add(draft)
        await session.commit()
        draft_id, draft_listing_id, version = draft.id, draft_listing.id, draft.version

    result = await sync_catalog(ctx)
    assert (result.added, result.refreshed, result.skipped) == (1, 0, 1)
    assert info_requests == [[bad_info["id"], good_info["id"]]]
    async with ctx.session_factory() as session:
        draft = await session.get(Item, draft_id)
        assert (draft.title, draft.workflow_status, draft.price, draft.version) == (
            "Локальный черновик", "draft", 234, version,
        )
        assert draft.deleted_at is None
        assert await session.get(ItemRawSnapshot, draft_id) is None
        draft_listing = await session.get(OzonListing, draft_listing_id)
        assert draft_listing.item_id == draft_id and draft_listing.ozon_status == "draft"
        assert draft_listing.ozon_product_id is None and draft_listing.synced_at is None
        assert {field: getattr(draft_listing, field) for field in draft_offers} == draft_offers
        imported = (await session.scalars(select(OzonListing).where(OzonListing.id != draft_listing_id))).one()
        assert (imported.ozon_product_id, imported.offer_id) == (good_info["id"], good_info["offer_id"])
        assert set(await session.scalars(select(Item.id))) == {draft_id, imported.item_id}


async def test_catalog_refresh_replaces_remote_photos_and_preserves_local_cover(
    catalog_context, catalog_books, mock_catalog,
):
    ctx = catalog_context
    info, details = catalog_books[0]
    mock_catalog([(info, details)])
    assert (await sync_catalog(ctx)).added == 1

    async with ctx.session_factory() as session:
        listing = (await session.scalars(select(OzonListing))).one()
        item_id = listing.item_id
        photos = list(await session.scalars(select(ItemPhoto).where(ItemPhoto.item_id == item_id)))
        assert photos and all(photo.photo_role == "ozon_remote" for photo in photos)
        original_urls = {photo.remote_url for photo in photos}
        for photo in photos:
            photo.is_cover = False
        local = ItemPhoto(item_id=item_id, photo_role="raw_source", is_cover=True)
        session.add(local)
        await session.flush()
        local_id = local.id
        file = ctx.settings.data_dir / "uploads" / "2026-01" / local_id / "orig.jpg"
        file.parent.mkdir(parents=True)
        Image.new("RGB", (4, 4), "red").save(file)
        original_bytes = file.read_bytes()
        local_path = file.relative_to(ctx.settings.data_dir).as_posix()
        local.local_path = local_path
        await session.commit()

    checks = sample("03_offer_id_check.json")["checks"]
    archived_info = next(row for row in checks["v3_info_list_by_offer_id"]["response"]["items"] if row["is_archived"])
    new_url = archived_info["primary_image"][0]
    assert new_url not in original_urls
    info.update(primary_image=[new_url], images=[])

    assert (await sync_catalog(ctx)).refreshed == 1
    async with ctx.session_factory() as session:
        photos = list(await session.scalars(select(ItemPhoto).where(ItemPhoto.item_id == item_id)))
        assert len(photos) == 2
        by_role = {photo.photo_role: photo for photo in photos}
        local, remote = by_role["raw_source"], by_role["ozon_remote"]
        assert (local.id, local.local_path, local.is_cover, local.remote_url) == (local_id, local_path, True, None)
        assert (remote.remote_url, remote.local_path, remote.is_cover) == (new_url, None, False)
    assert file.read_bytes() == original_bytes


async def test_catalog_distinguishes_cs_and_cd_by_profile_carrier(catalog_context, catalog_books, mock_catalog):
    ctx = catalog_context
    schema = sample("01_attributes_CD.json")
    target = {key: schema[key] for key in ("description_category_id", "type_id")}
    carrier = sample("01_bk_variants_and_media_carriers.json")["media_carrier_dictionaries"]["CD_9300_Тип носителя"]
    carrier_id = carrier["attribute_id"]
    carriers = {"CS": "Audio MC (кассета)", "CD": "CD"}
    expected = {}
    async with ctx.session_factory() as session:
        for (info, details), (code, value) in zip(catalog_books, carriers.items(), strict=True):
            assert value in carrier["values"]
            info.update(**target, name="Музыкальная запись")
            details.update(**target, attributes=[{"id": carrier_id, "values": [{"value": value}]}])
            expected[info["id"]] = code
            session.add(CategoryProfile(
                category_code=code, sku_code=code, display_name=value,
                ozon_category_id=target["description_category_id"], ozon_type_id=target["type_id"],
                constants_json={str(carrier_id): value},
            ))
        await session.commit()
    mock_catalog(catalog_books, schema=schema)

    assert (await sync_catalog(ctx)).added == 2
    async with ctx.session_factory() as session:
        listings = list(await session.scalars(select(OzonListing).options(selectinload(OzonListing.item))))
        assert {row.ozon_product_id: row.item.category_code for row in listings} == expected
        assert {(row.ozon_category_id, row.ozon_type_id) for row in listings} == {
            (target["description_category_id"], target["type_id"]),
        }


async def test_test_account_import_via_cli_and_app_worker(db_env, monkeypatch, tmp_path):
    engine, factory, _ = db_env
    settings = Settings(
        _env_file=None, data_dir=tmp_path, database_url=engine.url.render_as_string(hide_password=False),
    )
    checks = sample("03_offer_id_check.json")["checks"]
    real_info = {row["id"]: row for row in checks["v3_info_list_by_offer_id"]["response"]["items"]}
    details = {
        row["id"]: row for visibility in ("ALL", "ARCHIVED")
        for row in checks[f"v4_info_attributes_{visibility}"]["response"]["result"]
    }
    active = next(key for key, row in real_info.items() if row["offer_id"] == "DP-B-00001")
    archived = next(key for key, row in real_info.items() if row["offer_id"] == "DP-B-00001-30")
    fresh_archive = next(key for key, row in real_info.items() if row["offer_id"] == "TSBK99002")
    unsupported = next(key for key, row in real_info.items() if row["offer_id"] == "TEST-BOOK-002")
    original_details = deepcopy(details[active])
    template_cdn = real_info[active]["primary_image"][0]
    newer_cdn = real_info[archived]["primary_image"][0]
    details[active].update(depth=21.5, width=13, height=2, dimension_unit="cm", weight=0.335, weight_unit="kg")
    real_info[active].update(name="Ёж (ДЕФЕКТ)", images=[template_cdn, "https://shop.example/template.jpg"])
    details[active]["attributes"] = [row for row in details[active]["attributes"] if row["id"] != 4191]
    details[active]["attributes"].append({
        "id": 4191, "values": [{"value": "Сюжет.<br/><br/>Подвал магазина"}],
    })
    unknown_pair = {"description_category_id": 987654321, "type_id": 987654322}
    real_info[unsupported].update(**unknown_pair, barcodes=["OZN123"], primary_image=[], images=[])
    details[unsupported].update(**unknown_pair, primary_image=newer_cdn, images=[template_cdn])
    legacy = sample("05_media_vat_old_price_text.json")["annotation_br_test"]
    legacy_text = legacy["info_description_response"]["response"]["result"]["description"]
    details[archived]["attributes"].append({"id": 4191, "values": [{"value": legacy_text}]})

    book_meta = sample("01_attributes_BK_modern.json")
    book_pair = (book_meta["description_category_id"], book_meta["type_id"])
    magazine = sample("01_attributes_MG.json")
    magazine_pair = (magazine["description_category_id"], magazine["type_id"])
    antique_meta = sample("01_attributes_MG_antique.json")
    antique_magazine = (antique_meta["description_category_id"], antique_meta["type_id"])
    author = next(
        value for row in original_details["attributes"] if row["id"] == 105 for value in row["values"]
    )
    translator = next(
        value for detail in details.values() for row in detail["attributes"]
        if row["id"] == 112 for value in row["values"]
    )
    # Author and illustrator use the same Ozon person dictionary.
    person_attrs = {
        105: [{**author, "value": f" {author['value']} "}, {"value": "  "}],
        112: [{**translator, "value": f" {translator['value']} "}, {"value": ""}],
        118: [author, {"value": None}],
        4182: [{"value": "Имя только на обложке"}],
    }
    cover_attrs = {105: [{"value": "  "}], 4182: [{"value": " Первый автор ; ; Второй автор ; "}]}
    for product_id, attrs in ((active, person_attrs), (fresh_archive, cover_attrs)):
        details[product_id]["attributes"] = [
            row for row in details[product_id]["attributes"] if row["id"] not in attrs
        ] + [{"id": attr_id, "values": values} for attr_id, values in attrs.items()]
    calls = []
    barcode_allowed = True

    def handle(request):
        path = request.url.path
        payload = json.loads(request.content)
        calls.append((path, payload))
        if path == "/v1/roles":
            methods = ["/v1/barcode/generate"] if barcode_allowed else []
            return httpx.Response(200, json={"roles": [{"name": "Product", "methods": methods}]})
        if path == "/v3/product/list":
            visibility = payload["filter"]["visibility"]
            cursor = payload["last_id"]
            pages = {
                ("ALL", ""): ([active, unsupported], "next"),
                ("ALL", "next"): ([fresh_archive], ""),
                ("ARCHIVED", ""): ([archived, active], ""),
            }
            ids, next_cursor = pages[visibility, cursor]
            return httpx.Response(200, json={"result": {
                "items": [
                    {"product_id": key, "offer_id": real_info[key]["offer_id"], "archived": visibility == "ARCHIVED"}
                    for key in ids
                ],
                "last_id": next_cursor,
            }})
        if path == "/v3/product/info/list":
            assert len(payload["product_id"]) == len(set(payload["product_id"]))
            return httpx.Response(200, json={"items": [real_info[key] for key in payload["product_id"]]})
        if path == "/v4/product/info/attributes":
            filters = payload["filter"]
            ids = [key for key in filters["product_id"] if (key == archived) == (filters["visibility"] == "ARCHIVED")]
            return httpx.Response(200, json={"result": [details[key] for key in ids]})
        pair = (payload["description_category_id"], payload["type_id"])
        if path == "/v1/description-category/attribute":
            fixture = {book_pair: book_meta, magazine_pair: magazine, antique_magazine: antique_meta}[pair]
            return httpx.Response(200, json=fixture["api_call"]["response"])
        if path == "/v1/description-category/attribute/values":
            if pair == book_pair and payload["attribute_id"] == 9236:
                last_id = payload["last_value_id"]
                values = [{"id": 15632820, "value": "Букинистика"}] if not last_id else [
                    {"id": 15632821, "value": "Другое"},
                ]
                return httpx.Response(200, json={"result": values, "has_next": not last_id})
            return httpx.Response(200, json={"result": [], "has_next": False})
        assert path == "/v1/description-category/attribute/values/search"
        if pair == book_pair and payload["attribute_id"] == 105 and payload["value"] == author["value"]:
            return httpx.Response(200, json={"result": [
                {"id": author["dictionary_value_id"] + 1, "value": author["value"], "picture": ""},
                {"id": author["dictionary_value_id"], "value": author["value"], "picture": "https://example.test/a.jpg"},
            ]})
        if pair == (unknown_pair["description_category_id"], unknown_pair["type_id"]):
            return httpx.Response(400)
        return httpx.Response(200, json={"result": []})

    @asynccontextmanager
    async def for_account(account, settings):
        assert account.is_test and account.code == "TS"
        async with mock_client(handle) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", for_account)
    monkeypatch.setattr(import_ozon_test, "get_settings", lambda: settings.model_copy(update={
        "ozon_test_client_id": "mock-client", "ozon_test_api_key": "mock-key",
    }))

    async with factory() as session:
        _, account, profile = await seed_test_account_and_bk_profile(session)
        account.auto_generate_barcode = True
        profile.ozon_category_id, profile.ozon_type_id = book_pair
        profile.annotation_template = "{annotation_plot}\n\nПодвал магазина"
        profile.template_image_url = template_cdn
        session.add_all([
            CategoryProfile(
                category_code="MG", sku_code="MG", display_name="Журналы",
                ozon_category_id=magazine_pair[0], ozon_type_id=magazine_pair[1],
                epoch_rules_json={"ranges": [{"ozon_category_id": antique_magazine[0], "ozon_type_id": antique_magazine[1]}]},
            ),
            OzonCategoryAttribute(
                ozon_category_id=book_pair[0], ozon_type_id=book_pair[1],
                attribute_id=4191, name="Старое название", attr_type="String",
            ),
            OzonDictionaryMiss(
                ozon_category_id=book_pair[0], ozon_type_id=book_pair[1],
                attribute_id=105, normalized_query=author["value"].lower(),
            ),
        ])
        await session.commit()

    async def run_import():
        await import_ozon_test.run(check_barcode=False)
        async with asyncio.timeout(5):
            while True:
                async with factory() as session:
                    job = await session.scalar(select(BackgroundJob).order_by(BackgroundJob.id.desc()).limit(1))
                    if job.status in {"done", "failed"}:
                        assert job.status == "done", job.error_message
                        return job.payload_json["result"]
                await asyncio.sleep(0.02)

    def listings_query():
        return select(OzonListing).options(selectinload(OzonListing.item).options(
            selectinload(Item.book_details), selectinload(Item.isbns), selectinload(Item.photos),
            selectinload(Item.raw_snapshot),
        ))

    app = create_app(settings=settings, worker_poll_interval_seconds=0.05)
    async with app.router.lifespan_context(app):
        assert (await run_import()) == {
            "added": 4, "refreshed": 0, "skipped": 0, "without_attributes": 0, "barcode_generation_allowed": True,
        }
        async with factory() as session:
            rows = {row.ozon_product_id: row for row in await session.scalars(listings_query())}
            book = rows[active].item
            assert book.book_details.authors_json == [author["value"]]
            assert book.book_details.translators_json == [translator["value"]]
            assert book.book_details.illustrators_json == [author["value"]]
            fallback_book = rows[fresh_archive].item.book_details
            assert fallback_book.authors_json == ["Первый автор", "Второй автор"]
            snapshot_attrs = {
                row["id"]: row["values"]
                for row in book.raw_snapshot.raw_ozon_payload["attributes"]["attributes"]
            }
            for attr_id, values in person_attrs.items():
                assert book.extra_attributes_json[str(attr_id)] == values
                assert snapshot_attrs[attr_id] == values
            assert book.workflow_status == "ozon_needs_photos"
            assert book.title == "Ёж (ДЕФЕКТ)" and book.base_title == "Ёж" and book.has_defect
            assert book.dimensions_include_packaging
            assert (book.length_mm, book.width_mm, book.height_mm, book.weight_g) == (215, 130, 20, 335)
            assert book.price == 1004 and book.old_price == 1406 and "еж" in book.search_text
            assert book.annotation_plot == "Сюжет." and build_annotation(book, profile) == book.annotation_final
            assert len(book.photos) == 1
            photo = book.photos[0]
            assert photo.photo_role == "ozon_remote" and photo.local_path is None and photo.remote_url == template_cdn
            assert rows[archived].item.workflow_status == rows[fresh_archive].item.workflow_status == "archived"
            legacy_item = rows[archived].item
            assert legacy_item.annotation_plot is None and "<br>" not in legacy_item.annotation_final
            assert legacy_item.field_meta_json["annotation_plot"]["legacy_ozon_annotation"]
            assert "annotation_final" not in rebuild_item_texts(legacy_item, profile, {"title"}, set())
            assert legacy_item.book_details.isbn_clean == "569919648X" and legacy_item.isbns[0].is_primary
            other = rows[unsupported]
            assert (other.ozon_category_id, other.ozon_type_id) == (987654321, 987654322)
            assert other.ozon_barcodes_json == ["OZN123"]
            assert other.item.workflow_status == "ozon_needs_photos" and not other.item.photos
            assert other.item.raw_snapshot.raw_ozon_payload["attributes"]["primary_image"] == newer_cdn
            saved_author = await session.get(OzonDictionaryCache, (*book_pair, 105, author["dictionary_value_id"]))
            assert saved_author.used_in_shop and saved_author.has_picture
            assert await session.get(OzonDictionaryMiss, (*book_pair, 105, author["value"].lower())) is None
            assert (await session.get(OzonCategoryAttribute, (*book_pair, 4191))).name == "Аннотация"
            assert await session.get(OzonCategoryAttribute, (*antique_magazine, 9236)) is not None
            assert await session.get(OzonCategoryAttribute, (*antique_magazine, 22405)) is None
            assert await session.get(OzonDictionaryCache, (*book_pair, 9236, 15632821)) is not None

            book.price = 777
            book.book_details.year = 1985
            manual_people = {
                "authors_json": ["Автор вручную"],
                "translators_json": [],
                "illustrators_json": ["Иллюстратор вручную"],
            }
            for field, names in manual_people.items():
                setattr(book.book_details, field, names)
            book.manual_locks_json = ["price", "year", *manual_people]
            old_book_details = rows[fresh_archive].item.book_details
            assert old_book_details.year == 1984
            old_book_details.year = 19850
            rows[archived].restore_stage = "unarchived"
            rows[active].last_pushed_template_url = "https://shop.example/template.jpg"
            rows[active].last_pushed_template_cdn_url = None
            await session.commit()

        year_attr = next(row for row in details[active]["attributes"] if row["id"] == 4081)
        year_attr["values"][0]["value"] = "19850"
        real_info[active].update(primary_image=[], images=[])
        await run_import()

        barcode_allowed = False
        real_info[archived]["is_archived"] = False
        real_info[active]["primary_image"] = [template_cdn]
        rerun = await run_import()
        assert rerun["added"] == 0 and rerun["skipped"] == 1 and rerun["barcode_generation_allowed"] is False
        assert rerun["refreshed"] == 3
        async with factory() as session:
            rows = {row.ozon_product_id: row for row in await session.scalars(listings_query())}
            assert rows[active].last_pushed_template_cdn_url == template_cdn
            assert rows[active].item.workflow_status == "ozon_needs_photos"

        await run_import()
        async with factory() as session:
            listing = await session.scalar(listings_query().where(OzonListing.ozon_product_id == active))
            assert listing.last_pushed_template_cdn_url == template_cdn
            assert listing.item.workflow_status == "ozon_needs_photos" and not listing.has_live_photos

        real_info[active]["images"] = [newer_cdn]
        await run_import()
        async with factory() as session:
            rows = {row.ozon_product_id: row for row in await session.scalars(listings_query())}
            assert len(rows) == 4 and rows[active].item.price == 777
            book = rows[active].item
            assert book.book_details.year == 1985 and "year" in book.manual_locks_json
            for field, names in manual_people.items():
                assert getattr(book.book_details, field) == names
                assert field in book.manual_locks_json
            assert year_attr in book.raw_snapshot.raw_ozon_payload["attributes"]["attributes"]
            assert rows[fresh_archive].item.book_details.year == 19850
            assert rows[active].item.workflow_status == "ready" and rows[active].has_live_photos
            assert [photo.remote_url for photo in rows[active].item.photos] == [template_cdn, newer_cdn]
            assert rows[archived].item.workflow_status == "archived"
            assert rows[archived].restore_stage == "unarchived"
    assert any(path.endswith("/values") and payload["attribute_id"] == 22405 for path, payload in calls)
    assert not (tmp_path / "uploads").exists()


async def test_quick_sync_fetches_only_new_archive_details_and_preserves_restore(
    catalog_context, catalog_books, mock_catalog, monkeypatch,
):
    ctx = replace(catalog_context, payload={"mode": "quick"})
    products = deepcopy(catalog_books[:2])
    active, archived = (info for info, _ in products)
    archived["is_archived"] = True
    existing_archive_id = archived["id"]
    factory = ctx.session_factory
    archive_item = Item(title="Уже импортирована", workflow_status="archived")
    restore_item = Item(title="Локальный черновик восстановления", workflow_status="review", price=775)

    async with factory() as session:
        session.add_all([
            OzonListing(item=archive_item, account_id=ctx.account_id, ozon_product_id=existing_archive_id,
                        offer_id=archived["offer_id"], ozon_status="archived"),
            OzonListing(item=restore_item, account_id=ctx.account_id, ozon_product_id=active["id"],
                        offer_id=active["offer_id"], ozon_status="archived", restore_stage="unarchived"),
        ])
        await session.commit()

    new_info, new_attrs = deepcopy(products[1])
    new_id = new_info["id"] + 100
    new_info.update(id=new_id, offer_id="TSBK00100")
    new_attrs.update(id=new_id, offer_id="TSBK00100")
    info_requests = mock_catalog([*products, (new_info, new_attrs)])
    attribute_requests = []
    original = OzonClient.product_attributes

    async def record_attributes(client, product_ids, visibility):
        attribute_requests.extend(product_ids)
        return await original(client, product_ids, visibility)

    monkeypatch.setattr(OzonClient, "product_attributes", record_attributes)
    for expected_archive_ids in ([new_id], []):
        result = await sync_catalog(ctx)
        assert result.added == len(expected_archive_ids)
        assert result.skipped == 1
        assert info_requests[-1] == [active["id"], *expected_archive_ids]
        assert attribute_requests == [active["id"], *expected_archive_ids]
        attribute_requests.clear()

    async with factory() as session:
        saved = await session.get(Item, restore_item.id)
        assert (saved.title, saved.workflow_status, saved.price) == (restore_item.title, "review", 775)
        listings = {row.ozon_product_id: row for row in await session.scalars(select(OzonListing))}
        assert listings[existing_archive_id].synced_at is None
        assert listings[new_id].ozon_status == "archived"
        assert listings[active["id"]].restore_stage == "unarchived"


async def test_point_photo_check_reads_one_product_and_persists_only_complete_observations(
    catalog_context, catalog_books, mock_catalog,
):
    ctx = catalog_context
    info, details = deepcopy(catalog_books[0])
    cover, back = "https://ir.ozone.ru/cover.jpg", "https://ir.ozone.ru/back.jpg"
    info["primary_image"] = [cover]
    info_requests = mock_catalog([(info, details)])
    factory = ctx.session_factory

    item = Item(workflow_status="ozon_needs_photos")
    listing = OzonListing(
        item=item, account_id=ctx.account_id, ozon_product_id=info["id"], ozon_status="active",
        last_pushed_template_url="https://shop.example/template.jpg",
    )
    async with factory() as session:
        session.add(listing)
        await session.commit()

    for images, outcome, status in (
        ([], "checked", "ozon_needs_photos"),
        ([cover], "checked", "ozon_needs_photos"),
        (None, "incomplete", "ozon_needs_photos"),
        ([back], "checked", "ready"),
    ):
        info["images"] = images
        assert await check_photos(factory, ctx.settings, item.id, ctx.account_id) == outcome
        async with factory() as session:
            current = await session.get(Item, item.id)
            saved = await session.get(OzonListing, listing.id)
            urls = list(await session.scalars(select(ItemPhoto.remote_url)
                        .where(ItemPhoto.item_id == item.id).order_by(ItemPhoto.sort_order)))
            assert saved.last_pushed_template_cdn_url == cover
            assert current.workflow_status == status
            assert saved.has_live_photos == (status == "ready")
            assert urls == ([cover, back] if status == "ready" else [cover])

    assert info_requests == [[info["id"]]] * 4
    assert await check_photos(factory, ctx.settings, item.id, ctx.account_id) == "unavailable"
    assert len(info_requests) == 4


async def test_quick_sync_skips_dictionary_search_for_cached_values_and_resolves_new(
    catalog_context, catalog_books, monkeypatch,
):
    ctx = replace(catalog_context, payload={"mode": "quick"})
    factory = ctx.session_factory
    info, details = deepcopy(catalog_books[0])
    pair = (details["description_category_id"], details["type_id"])
    cached_value = {"dictionary_value_id": 1001, "value": "Кэшированный автор"}
    new_value = {"dictionary_value_id": 1002, "value": "Новый автор"}
    details["attributes"] = [{"id": 105, "values": [cached_value, new_value]}]

    async with factory() as session:
        session.add(OzonDictionaryCache(
            ozon_category_id=pair[0], ozon_type_id=pair[1], attribute_id=105,
            dictionary_value_id=1001, value_text="Кэшированный автор",
            normalized_text="кэшированный автор", used_in_shop=True, has_picture=True,
        ))
        await session.commit()

    search_queries = []
    products = {info["id"]: (info, details)}

    def handle(request):
        path = request.url.path
        payload = json.loads(request.content)
        if path == "/v3/product/list":
            items = [
                {"product_id": row["id"], "offer_id": row["offer_id"], "archived": False}
                for row, _ in products.values()
            ]
            return httpx.Response(200, json={"result": {
                "items": items if payload["filter"]["visibility"] == "ALL" else [], "last_id": "",
            }})
        if path == "/v3/product/info/list":
            return httpx.Response(200, json={"items": [products[pid][0] for pid in payload["product_id"]]})
        if path == "/v4/product/info/attributes":
            return httpx.Response(200, json={"result": [
                products[pid][1] for pid in payload["filter"]["product_id"]
            ]})
        if path == "/v1/description-category/attribute/values/search":
            search_queries.append((payload["attribute_id"], payload["value"]))
            return httpx.Response(200, json={"result": [
                {"id": 1002, "value": "Новый автор", "picture": "https://example.test/p.jpg"},
            ]})
        pytest.fail(f"Unexpected Ozon request: {path}")

    @asynccontextmanager
    async def for_account(account, settings):
        async with mock_client(handle) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", for_account)

    result = await sync_catalog(ctx)
    assert result.added == 1
    assert search_queries == [(105, "Новый автор")]

    # Second quick sync must not query /values/search for either cached value.
    search_queries.clear()
    result2 = await sync_catalog(ctx)
    assert result2.refreshed == 1
    assert search_queries == []

    async with factory() as session:
        cached_row = await session.get(OzonDictionaryCache, (*pair, 105, 1001))
        new_row = await session.get(OzonDictionaryCache, (*pair, 105, 1002))
        assert cached_row is not None and cached_row.has_picture is True and cached_row.used_in_shop is True
        assert new_row is not None and new_row.has_picture is True and new_row.used_in_shop is True

    # An explicit picture in a later batch must override an earlier decision to reuse the DB flag.
    later_info, later_details = deepcopy((info, details))
    later_info.update(id=info["id"] + 1, offer_id="TSBK00100")
    later_details.update(id=later_info["id"], offer_id=later_info["offer_id"])
    later_details["attributes"][0]["values"][0]["picture"] = ""
    products[later_info["id"]] = later_info, later_details
    monkeypatch.setattr(importer, "_CATALOG_BATCH_SIZE", 1)

    result3 = await sync_catalog(ctx)
    assert (result3.added, result3.refreshed) == (1, 1)
    assert search_queries == []
    async with factory() as session:
        cached_row = await session.get(OzonDictionaryCache, (*pair, 105, 1001))
        assert cached_row is not None and cached_row.has_picture is False


async def test_quick_sync_known_archived_without_attributes_count_and_new_archive_retry(
    catalog_context, catalog_books, monkeypatch,
):
    ctx = replace(catalog_context, payload={"mode": "quick"})
    factory = ctx.session_factory
    known_info, known_details = deepcopy(catalog_books[0])
    known_info["is_archived"] = True
    new_info, new_details = deepcopy(catalog_books[1])
    new_info["is_archived"] = True

    async with factory() as session:
        item = Item(title="Была активна", workflow_status="ready")
        session.add(OzonListing(
            item=item, account_id=ctx.account_id, ozon_product_id=known_info["id"],
            offer_id=known_info["offer_id"], ozon_status="active",
        ))
        await session.commit()

    return_new_attrs = False
    attr_calls = []

    def handle(request):
        path = request.url.path
        payload = json.loads(request.content)
        if path == "/v3/product/list":
            items = [
                {"product_id": row["id"], "offer_id": row["offer_id"], "archived": True}
                for row in (known_info, new_info)
            ] if payload["filter"]["visibility"] == "ARCHIVED" else []
            return httpx.Response(200, json={"result": {"items": items, "last_id": ""}})
        if path == "/v3/product/info/list":
            by_id = {known_info["id"]: known_info, new_info["id"]: new_info}
            return httpx.Response(200, json={"items": [by_id[pid] for pid in payload["product_id"]]})
        if path == "/v4/product/info/attributes":
            attr_calls.append((payload["filter"]["visibility"], payload["filter"]["product_id"]))
            if return_new_attrs and new_info["id"] in payload["filter"]["product_id"]:
                return httpx.Response(200, json={"result": [new_details]})
            return httpx.Response(200, json={"result": []})
        if path == "/v1/description-category/attribute/values/search":
            return httpx.Response(200, json={"result": []})
        pytest.fail(f"Unexpected Ozon request: {path}")

    @asynccontextmanager
    async def for_account(account, settings):
        async with mock_client(handle) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", for_account)

    # First quick sync: known active->archived refreshes cleanly without counting without_attributes;
    # brand-new archived without details is skipped so it retries next time.
    first = await sync_catalog(ctx)
    assert (first.added, first.refreshed, first.skipped, first.without_attributes) == (0, 1, 1, 1)
    assert all(known_info["id"] not in pids for _, pids in attr_calls)

    # Second quick sync: known archived is now stable_archive (bypassed); new archive gets details and imports.
    return_new_attrs = True
    attr_calls.clear()
    second = await sync_catalog(ctx)
    assert (second.added, second.refreshed, second.skipped, second.without_attributes) == (1, 0, 0, 0)
    assert attr_calls == [("ALL", [new_info["id"]])]


async def test_quick_sync_skips_item_modified_concurrently(
    catalog_context, catalog_books, mock_catalog, monkeypatch,
):
    ctx = replace(catalog_context, payload={"mode": "quick"})
    factory = ctx.session_factory
    info, details = deepcopy(catalog_books[0])
    info["primary_image"] = ["https://ir.ozone.ru/a.jpg"]
    info["images"] = ["https://ir.ozone.ru/b.jpg"]
    mock_catalog([(info, details)])

    async with factory() as session:
        item = Item(title="Книга", workflow_status="ozon_needs_photos")
        listing = OzonListing(
            item=item, account_id=ctx.account_id, ozon_product_id=info["id"],
            offer_id=info["offer_id"], ozon_status="active",
        )
        session.add(item)
        await session.commit()
        item_id = item.id

    original_save = importer.save_products

    async def bump_version_before_save(*args, **kwargs):
        async with factory() as writer:
            locked = await writer.get(Item, item_id)
            locked.version += 1
            await writer.commit()
        return await original_save(*args, **kwargs)

    monkeypatch.setattr(importer, "save_products", bump_version_before_save)

    result = await sync_catalog(ctx)
    assert (result.added, result.refreshed, result.skipped) == (0, 0, 1)
    async with factory() as session:
        saved = await session.get(Item, item_id)
        assert saved.workflow_status == "ozon_needs_photos"
