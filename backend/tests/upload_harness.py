"""Drive real authenticated API and durable jobs against a scripted TS cabinet."""

import json
from contextlib import asynccontextmanager
from copy import deepcopy
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from backend.db.models import (
    BackgroundJob, BookDetails, CategoryProfile, Item, OzonListing, SkuCounter, WorkLog,
)
from backend.services import upload_restore
from backend.services.ozon_client import BARCODE_GENERATE_PATH, OzonClient
from backend.services.worker import BackgroundWorker
from backend.services.worker.publication import PUBLICATION_HANDLERS
from backend.tests.test_dictionaries import attributes, sample
from backend.tests.test_media_api import login

PROBE = sample("04_permissions_and_restore.json")
MEDIA = sample("05b_old_price_over_400_and_external_img.json")
SNAPSHOT = MEDIA["tsbk99003r_settled_snapshot"]
PRODUCT = SNAPSHOT["id"]
LEGACY = SNAPSHOT["offer_id"]
OFFER = PROBE["probe_offer_id_initial"]
TASK = PROBE["step_4_1_create"]["response"]["result"]["task_id"]
TEMPLATE = MEDIA["external_url_sent"]
COVER, EXTRA = SNAPSHOT["primary_image"][0], SNAPSHOT["images"][0]
DOWNLOADED = "https://ir.ozone.ru/s3/template.jpg"
INFO = "/v3/product/info/list"
IMPORT = "/v3/product/import"
POLL = "/v1/product/import/info"
PRICES = "/v1/product/import/prices"
UNARCHIVE = "/v1/product/unarchive"
RENAME = "/v1/product/update/offer-id"


class Cabinet:
    def __init__(self, studio, db_env):
        self.client, settings, self.user, self.account = studio
        self.engine, self.factory, _ = db_env
        self.worker = BackgroundWorker(
            self.factory, settings=settings,
            handlers=PUBLICATION_HANDLERS,
        )
        self.calls = []
        self.open_connections = []
        self.waits = []
        self.replies = {}
        self.product = None
        self.task_status = "imported"
        self.task_errors = []
        self.pending_polls = 0
        self.allow_barcode = False
        self.price_applied = True
        self.current_offer = None
        self.task_id = TASK

    async def card(self, *, status="draft", offer=None, review=True, resolve=True, **fields):
        """Create the local row and, for an existing listing, the remote product."""
        existing = status != "draft"
        restoring = status == "archived"
        meta = {}
        if existing:
            offer = offer or (LEGACY if restoring else OFFER)
            self.product = dict(deepcopy(SNAPSHOT), offer_id=offer, is_archived=restoring)
            meta["has_unpublished_changes"] = True
        if restoring:
            meta["restoration"] = {"source_item_id": str(uuid4())}
            meta["title"] = {"status": "yellow", "restore_review": True}
        listing = OzonListing(
            account_id=self.account, ozon_status=status, ozon_product_id=PRODUCT if existing else None,
            offer_id=offer, ozon_category_id=SNAPSHOT["description_category_id"], ozon_type_id=SNAPSHOT["type_id"],
        )
        title = fields.pop("title", SNAPSHOT["name"])
        price = fields.pop("price", 504)
        old_price = fields.pop("old_price", 999)
        item = Item(
            title=title, base_title=title, price=price, old_price=old_price,
            annotation_plot="Сюжет", annotation_final="Сюжет\nСостояние: хорошее",
            weight_g=350, length_mm=215, width_mm=145, height_mm=25,
            dimensions_include_packaging=existing, created_by=self.user,
            book_details=BookDetails(year=1984, isbn_clean="9780306406157"), listings=[listing],
            workflow_status="ozon_needs_photos" if status == "active" else "review",
            field_meta_json={**meta, **fields.pop("field_meta_json", {})}, **fields,
        )
        async with self.factory.begin() as session:
            session.add(item)
        if resolve:
            result = await self.client.post(f"/api/dictionaries/{item.id}/resolve?account_id={self.account}")
            assert result.status_code == 200, result.text
        if review:
            async with self.factory.begin() as session:
                (await session.get(Item, item.id)).review_confirmed = True
        return item.id

    async def state(self, item_id):
        async with self.factory() as session:
            item = await session.get(Item, item_id)
            listing = await session.scalar(select(OzonListing).where(OzonListing.item_id == item_id))
            logs = (await session.scalars(select(WorkLog).where(WorkLog.item_id == item_id))).all()
            return item, listing, logs

    async def queue(self, *ids, action="upload"):
        return await self.client.post("/api/uploads", json={
            "item_ids": list(ids), "account_id": self.account, "action": action,
        })

    async def run(self, item_id, action="upload", *, expect="done"):
        result = await self.queue(item_id, action=action)
        assert result.status_code == 202, result.text
        job, = result.json()
        return await self.execute(job["id"], expect=expect)

    async def execute(self, job_id, *, expect="done"):
        job = await self.worker.claim_next_job()
        assert job and job.id == job_id
        await self.worker._execute_claimed_job(job)
        assert not any(self.open_connections)
        async with self.factory() as session:
            result = await session.get(BackgroundJob, job_id)
            assert result.status == expect, (result.status, result.error_message, self.calls)
            return result

    @property
    def paths(self):
        return [path for path, _ in self.calls]

    def bodies(self, path):
        return [payload for endpoint, payload in self.calls if endpoint == path]

    async def sleep(self, seconds):
        self.waits.append(seconds)
        assert len(self.waits) < 20, "Polling must stop after 15 minutes"

    async def respond(self, request):
        # The worker must release even its DB read session before making a network request.
        self.open_connections.append(self.engine.pool.checkedout())
        path, data = request.url.path, json.loads(request.content)
        self.calls.append((path, data))
        if path in self.replies:
            return await self.replies[path](data)
        return httpx.Response(200, json=self.response(path, data))

    def response(self, path, data):
        if path == INFO:
            row = self.product
            if row is None or not (
                row["id"] in data.get("product_id", []) or row["offer_id"] in data.get("offer_id", [])
            ):
                return {"items": []}
            return {"items": [row]}
        if path == UNARCHIVE:
            assert data == {"product_id": [PRODUCT]}
            self.product["is_archived"] = False
            return {"result": True}
        if path == IMPORT:
            payload, = data["items"]
            self.current_offer = payload["offer_id"]
            if self.product is None:
                self.product = dict(deepcopy(SNAPSHOT), offer_id=self.current_offer, is_archived=False)
            assert self.product["offer_id"] == self.current_offer
            if TEMPLATE in [payload.get("primary_image"), *payload.get("images", [])]:
                self.product.update(primary_image=[DOWNLOADED], images=[])
            if self.price_applied:
                raw_old = payload.get("old_price")
                self.product.update(
                    price=f"{payload['price']}.00",
                    old_price=f"{raw_old}.00" if raw_old else "",
                )
            return {"result": {"task_id": self.task_id}}
        if path == POLL:
            assert data == {"task_id": self.task_id}
            result = deepcopy(PROBE["step_4_1_create_poll"]["final_response"]["response"])
            status = self.task_status
            if self.pending_polls:
                status = "pending"
                self.pending_polls -= 1
            result["result"]["items"][0].update(
                offer_id=self.current_offer, status=status, errors=self.task_errors,
            )
            return result
        if path == PRICES:
            change, = data["prices"]
            self.product["price"] = f"{change['price']}.00"
            if "old_price" in change:
                self.product["old_price"] = f"{change['old_price']}.00"
            result = deepcopy(PROBE["step_4_2_price_updates"]["v1_import_prices"]["response"])
            result["result"][0]["offer_id"] = self.current_offer
            return result
        if path == RENAME:
            change, = data["update_offer_id"]
            assert change["offer_id"] == self.product["offer_id"]
            self.product["offer_id"] = change["new_offer_id"]
            return {"errors": []}
        if path == "/v1/roles":
            return {"roles": [{"methods": [BARCODE_GENERATE_PATH] if self.allow_barcode else []}]}
        if path == BARCODE_GENERATE_PATH:
            assert self.allow_barcode
            return {"errors": []}
        raise AssertionError(f"Unexpected Ozon request {path}")


@pytest.fixture
async def cabinet(studio, db_env, monkeypatch):
    client, settings, user, account = studio
    await login(client, settings, user)
    shop = Cabinet(studio, db_env)
    async with shop.factory.begin() as session:
        profile = await session.get(CategoryProfile, "BK")
        profile.template_image_url = TEMPLATE
        attributes(session, 4180, 4081, 4184)
        session.add(SkuCounter(
            account_id=account, category_code="BK", pool_start=99010, pool_end=99015, last_number=99009,
        ))

    @asynccontextmanager
    async def ozon(actual, settings):
        assert actual.id == account and actual.is_test
        async with httpx.AsyncClient(
            base_url="https://ozon.invalid", transport=httpx.MockTransport(shop.respond),
        ) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", ozon)
    monkeypatch.setattr(upload_restore, "sleep", shop.sleep)
    return shop
