"""Integration tests for `/api/catalog` search, quick sync, and point photo checks."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.config import Settings
from backend.db.models import (
    BackgroundJob, BookDetails, Item, ItemIsbn, ItemPhoto, OzonAccount, OzonListing, SkuHistory,
)
from backend.db.search import SearchRepository, compose_item_search_text
from backend.main import create_app
from backend.services.ozon_client import OzonClient, OzonCredentialsError, OzonError
from backend.services.worker import enqueue_job
from backend.tests.factories import DbEnv, seed_test_account_and_bk_profile


@pytest.fixture()
async def catalog_studio(db_env: DbEnv, tmp_path: Path) -> AsyncIterator[tuple[AsyncClient, Settings, int, int, DbEnv]]:
    _, factory, db_path = db_env
    async with factory() as session:
        user, account, _ = await seed_test_account_and_bk_profile(session)
        user_id, account_id = user.id, account.id
        await session.commit()

    pin = secrets.token_hex(4)
    env_file = tmp_path / ".env"
    env_file.write_text(f"APP_PIN={pin}\n", encoding="utf-8")
    settings = Settings(
        _env_file=env_file,
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        data_dir=tmp_path / "studio",
    )
    app = create_app(settings=settings, worker_poll_interval_seconds=60.0)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            yield client, settings, user_id, account_id, db_env


async def _login(client: AsyncClient, settings: Settings, user_id: int) -> None:
    response = await client.post("/api/auth/login", json={"pin": settings.app_pin, "user_id": user_id})
    assert response.status_code == 200, response.text


async def test_catalog_endpoints_require_authentication(catalog_studio):
    client, _, _, account_id, _ = catalog_studio
    assert (await client.get(f"/api/catalog?account_id={account_id}")).status_code == 401
    assert (await client.post(f"/api/catalog/sync?account_id={account_id}")).status_code == 401
    assert (await client.post(f"/api/catalog/{uuid4()}/check-photos?account_id={account_id}")).status_code == 401


async def test_catalog_search_filters_and_can_check_photos_visibility(catalog_studio):
    client, settings, user_id, account_id, db_env = catalog_studio
    _, factory, _ = db_env
    await _login(client, settings, user_id)

    async with factory() as session:
        other_account = OzonAccount(
            code="MN", name="Основной", is_test=False,
            client_id_env="OZON_MAIN_CLIENT_ID", api_key_env="OZON_MAIN_API_KEY",
        )
        session.add(other_account)
        await session.flush()

        # 1. Active item needing photos -> can_check_photos=True
        active_book = Item(title="Бабушка на яблоне", workflow_status="ozon_needs_photos")
        active_book.book_details = BookDetails(
            item=active_book, authors_json=["Мира Лобе"], isbn_clean="9785389186125",
            isbn_formatted="978-5-389-18612-5",
        )
        active_book.isbns = [ItemIsbn(isbn_clean="9785389186125", isbn_formatted="978-5-389-18612-5", is_primary=True)]
        active_book.photos = [ItemPhoto(remote_url="https://ir.ozone.ru/apple.jpg", photo_role="ozon_remote", is_cover=True)]
        active_listing = OzonListing(
            item=active_book, account_id=account_id, ozon_product_id=101,
            offer_id="TEST-BOOK-001", ozon_status="active",
        )
        active_book.search_text = compose_item_search_text(
            active_book, book_details=active_book.book_details, isbns=active_book.isbns, listings=(active_listing,),
        )

        # 2. Active item needing photos BUT busy with restore_stage -> can_check_photos=False
        restoring = Item(title="Два капитана", workflow_status="ozon_needs_photos")
        restoring_listing = OzonListing(
            item=restoring, account_id=account_id, ozon_product_id=102,
            offer_id="TEST-BOOK-002", ozon_status="active", restore_stage="unarchived",
        )
        restoring.search_text = compose_item_search_text(restoring, listings=(restoring_listing,))

        # 3. Active item needing photos BUT with pending_offer_id -> can_check_photos=False
        renaming = Item(title="Трёх мушкетёров том", workflow_status="ozon_needs_photos")
        renaming_listing = OzonListing(
            item=renaming, account_id=account_id, ozon_product_id=103,
            offer_id="OLD-003", pending_offer_id="TSBK00003", ozon_status="active",
        )
        renaming.search_text = compose_item_search_text(renaming, listings=(renaming_listing,))

        # 4. Active item needing photos BUT with active ozon_poll_task -> can_check_photos=False
        polling = Item(title="В обработке", workflow_status="ozon_needs_photos")
        polling_listing = OzonListing(
            item=polling, account_id=account_id, ozon_product_id=104,
            offer_id="TSBK00004", ozon_status="active",
        )
        polling.search_text = compose_item_search_text(polling, listings=(polling_listing,))

        # 5. Archived in this account (even if workflow_status="review") with sku_history
        archived_book = Item(id=str(uuid4()), title="Проверка внешнего фото", workflow_status="review")
        archived_listing = OzonListing(
            item=archived_book, account_id=account_id, ozon_product_id=105,
            offer_id="TSBK99001", ozon_status="archived",
        )
        history = SkuHistory(
            item_id=archived_book.id, account_id=account_id, old_offer_id="LEGACY-99001", new_offer_id="TSBK99001",
        )
        archived_book.search_text = compose_item_search_text(
            archived_book, listings=(archived_listing,), sku_history_entries=(history,),
        )

        # 6. Item with workflow_status="archived" in THIS account, but ozon_status="active" -> NOT in only_archived!
        non_archived_listing_item = Item(title="Локально помечена архивной", workflow_status="archived")
        non_archived_listing = OzonListing(
            item=non_archived_listing_item, account_id=account_id, ozon_product_id=106,
            offer_id="TSBK00006", ozon_status="active",
        )
        non_archived_listing_item.search_text = compose_item_search_text(
            non_archived_listing_item, listings=(non_archived_listing,),
        )

        # 7. Item in another account (must never appear for account_id)
        foreign = Item(title="Бабушка на яблоне чужая", workflow_status="archived")
        foreign_listing = OzonListing(
            item=foreign, account_id=other_account.id, ozon_product_id=201,
            offer_id="MNBK00001", ozon_status="archived",
        )
        foreign.search_text = compose_item_search_text(foreign, listings=(foreign_listing,))

        session.add_all([
            active_book, restoring, renaming, polling, archived_book, history, non_archived_listing_item, foreign,
        ])
        await session.flush()
        await enqueue_job(session, job_type="ozon_poll_task", item_id=polling.id, account_id=account_id)
        await SearchRepository(session).ensure_index()
        await session.commit()

        ids = {
            "active": active_book.id,
            "restoring": restoring.id,
            "renaming": renaming.id,
            "polling": polling.id,
            "archived": archived_book.id,
            "non_archived_listing": non_archived_listing_item.id,
            "foreign": foreign.id,
        }

    # Empty query: scoped to account, correct cover_url and can_check_photos flags
    all_resp = await client.get(f"/api/catalog?account_id={account_id}")
    assert all_resp.status_code == 200
    rows_by_id = {row["id"]: row for row in all_resp.json()}
    assert ids["foreign"] not in rows_by_id
    assert rows_by_id[ids["active"]]["cover_url"] == "https://ir.ozone.ru/apple.jpg"
    assert rows_by_id[ids["active"]]["can_check_photos"] is True
    assert rows_by_id[ids["restoring"]]["can_check_photos"] is False
    assert rows_by_id[ids["renaming"]]["can_check_photos"] is False
    assert rows_by_id[ids["polling"]]["can_check_photos"] is False
    assert rows_by_id[ids["archived"]]["can_check_photos"] is False

    # Search by formatted ISBN
    by_isbn = await client.get(f"/api/catalog?account_id={account_id}&q=978-5-389-18612-5")
    assert [row["id"] for row in by_isbn.json()] == [ids["active"]]

    # Search by sku_history old_offer_id
    by_history = await client.get(f"/api/catalog?account_id={account_id}&q=LEGACY-99001")
    assert [row["id"] for row in by_history.json()] == [ids["archived"]]

    # Search with ё/е normalization
    by_yo = await client.get(f"/api/catalog?account_id={account_id}&q=трех+мушкетеров")
    assert [row["id"] for row in by_yo.json()] == [ids["renaming"]]

    # Search with typo (RapidFuzz fallback)
    by_typo = await client.get(f"/api/catalog?account_id={account_id}&q=два+капетана")
    assert [row["id"] for row in by_typo.json()] == [ids["restoring"]]

    # only_archived=true without query and with query uses OzonListing.ozon_status == "archived" for account_id
    only_arch_empty = await client.get(f"/api/catalog?account_id={account_id}&only_archived=true")
    assert [row["id"] for row in only_arch_empty.json()] == [ids["archived"]]

    only_arch_query = await client.get(
        f"/api/catalog?account_id={account_id}&only_archived=true&q=внёшнего+фото",
    )
    assert [row["id"] for row in only_arch_query.json()] == [ids["archived"]]

    only_arch_excluded = await client.get(
        f"/api/catalog?account_id={account_id}&only_archived=true&q=локально+помечена",
    )
    assert only_arch_excluded.json() == []


async def test_catalog_sync_endpoint_idempotency_and_404(catalog_studio, monkeypatch):
    client, settings, user_id, account_id, db_env = catalog_studio
    _, factory, _ = db_env
    await _login(client, settings, user_id)

    missing = await client.post("/api/catalog/sync?account_id=999999")
    assert missing.status_code == 404

    started, release = asyncio.Event(), asyncio.Event()

    class EmptyCatalog:
        async def catalog_pages(self, visibility):
            started.set()
            await release.wait()
            yield []

    @asynccontextmanager
    async def hold_sync(account, settings):
        yield EmptyCatalog()

    monkeypatch.setattr(OzonClient, "for_account", hold_sync)
    first = await client.post(f"/api/catalog/sync?account_id={account_id}")
    assert first.status_code == 202
    first_job = first.json()
    assert first_job["job_type"] == "ozon_catalog_sync"
    assert first_job["account_id"] == account_id
    assert first_job["payload_json"] == {"mode": "quick"}

    # Second click while job is still active returns the same job without creating a duplicate.
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        second = await client.post(f"/api/catalog/sync?account_id={account_id}")
    finally:
        release.set()
    assert second.status_code == 202
    assert second.json()["id"] == first_job["id"]

    async with factory() as session:
        jobs = list(await session.scalars(select(BackgroundJob).where(BackgroundJob.job_type == "ozon_catalog_sync")))
        assert len(jobs) == 1


async def test_catalog_check_photos_endpoint_outcomes_and_errors(catalog_studio, monkeypatch):
    client, settings, user_id, account_id, db_env = catalog_studio
    _, factory, _ = db_env
    await _login(client, settings, user_id)

    async with factory() as session:
        item = Item(title="Книга без фото", workflow_status="ozon_needs_photos")
        listing = OzonListing(
            item=item, account_id=account_id, ozon_product_id=555, offer_id="TSBK00555", ozon_status="active",
        )
        session.add(item)
        await session.commit()
        item_id = item.id

    # 1. OzonCredentialsError -> 409
    @asynccontextmanager
    async def creds_error(account, cfg):
        raise OzonCredentialsError("missing creds")
        yield  # pragma: no cover

    monkeypatch.setattr(OzonClient, "for_account", creds_error)
    resp_409 = await client.post(f"/api/catalog/{item_id}/check-photos?account_id={account_id}")
    assert resp_409.status_code == 409

    # 2. OzonError -> 502
    @asynccontextmanager
    async def network_error(account, cfg):
        raise OzonError("timeout")
        yield  # pragma: no cover

    monkeypatch.setattr(OzonClient, "for_account", network_error)
    resp_502 = await client.post(f"/api/catalog/{item_id}/check-photos?account_id={account_id}")
    assert resp_502.status_code == 502

    # 3. Incomplete photo response -> 200 {"outcome": "incomplete"}, state unchanged
    photo_payload: dict = {"id": 555, "is_archived": False, "primary_image": ["https://ir.ozone.ru/1.jpg"], "images": None}

    @asynccontextmanager
    async def ok_client(account, cfg):
        def handle(request):
            assert request.url.path == "/v3/product/info/list"
            assert json.loads(request.content) == {"product_id": [555]}
            return httpx.Response(200, json={"items": [photo_payload]})

        async with httpx.AsyncClient(
            base_url="https://api-seller.ozon.ru", transport=httpx.MockTransport(handle),
        ) as http:
            yield OzonClient(http)

    monkeypatch.setattr(OzonClient, "for_account", ok_client)
    resp_inc = await client.post(f"/api/catalog/{item_id}/check-photos?account_id={account_id}")
    assert resp_inc.status_code == 200
    assert resp_inc.json() == {"outcome": "incomplete"}

    # 4. Complete response with 2 distinct CDN URLs -> 200 {"outcome": "checked"}, workflow_status="ready"
    photo_payload["images"] = ["https://ir.ozone.ru/2.jpg"]
    resp_ok = await client.post(f"/api/catalog/{item_id}/check-photos?account_id={account_id}")
    assert resp_ok.status_code == 200
    assert resp_ok.json() == {"outcome": "checked"}

    async with factory() as session:
        updated = await session.get(Item, item_id)
        assert updated.workflow_status == "ready"

    # 5. Already ready -> 200 {"outcome": "unavailable"}
    resp_unavail = await client.post(f"/api/catalog/{item_id}/check-photos?account_id={account_id}")
    assert resp_unavail.status_code == 200
    assert resp_unavail.json() == {"outcome": "unavailable"}
