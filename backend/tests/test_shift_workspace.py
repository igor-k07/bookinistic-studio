"""Integration coverage for the content manager's account-scoped workspace."""

import asyncio
import json
from datetime import UTC, datetime, time, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

import backend.api.items as items_api
from backend.config import PROJECT_ROOT
from backend.db.models import CategoryProfile, Item, ItemPhoto, OzonAccount, OzonCategoryAttribute, OzonListing, utcnow
from backend.services.ozon_sync import CatalogProduct, CatalogSyncResult, batches
from backend.services.sku import reserve_sku_pool
from backend.services.worker import JobExecutionContext
from backend.tests.factories import create_item_with_listing
from backend.tests.test_media_api import create_draft, login, picture, studio, upload


async def edit(client, card, **fields):
    response = await client.patch(
        f"/api/items/{card['id']}", json={"base_version": card["version"], "dirty_fields": fields},
    )
    assert response.is_success, response.text
    return response.json()


async def test_manual_sku_assignment_uses_configured_format_and_keeps_old_sku(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    factory = db_env[1]
    account_query = {"account_id": account_id}

    async def draft():
        response = await client.post("/api/items", json={**account_query, "category_code": "CS"})
        assert response.status_code == 201, response.text
        return response.json()["id"]

    async def assign(item_id):
        return await client.post(f"/api/items/{item_id}/assign-sku", params=account_query)

    async with factory.begin() as session:
        session.add(CategoryProfile(
            category_code="CS", display_name="Кассеты", sku_code="CS",
            ozon_category_id=17028647, ozon_type_id=970892542,
        ))
    async with factory() as session:
        await reserve_sku_pool(session, account_id=account_id, category_code="CS", start_number=41, count=1)
    old_id = await draft()
    old = await assign(old_id)
    assert old.status_code == 200, old.text
    assert old.json()["listings"][0]["offer_id"] == "TSCS00041"

    async with factory.begin() as session:
        account = await session.get(OzonAccount, account_id)
        account.profile_overrides_json = {"CS": {
            "sku_code": "MC", "sku_shop_separator": "-", "sku_number_separator": "_",
            "sku_previous_prefixes": ["TSCS"],
        }}
        profile = await session.get(CategoryProfile, "CS")
        profile.sku_min_digits = 4
        profile.sku_previous_min_digits_json = [5]
    async with factory() as session:
        await reserve_sku_pool(session, account_id=account_id, category_code="CS", start_number=42, count=2)

    item_id = await draft()
    assignments = await asyncio.gather(assign(item_id), assign(item_id))
    for response in assignments:
        assert response.status_code == 200, response.text
        listing, = response.json()["listings"]
        assert listing["offer_id"] == "TS-MC_0042"
        assert listing["ozon_status"] == "draft" and listing["ozon_product_id"] is None

    pool = f"/api/settings/accounts/{account_id}/pools/CS"
    assert (await client.get(pool)).json()["remainder_start_offer_id"] == "TS-MC_0043"
    summary = await client.get(f"/api/settings/accounts/{account_id}/shift-summary")
    assert "TS-MC_0042" in summary.json()["text"]
    assert "TS-MC_0043" in summary.json()["text"]
    found = await client.get("/api/catalog", params={**account_query, "q": "TSCS00041"})
    assert [(row["id"], row["offer_id"]) for row in found.json()] == [(old_id, "TSCS00041")]

    next_item = await assign(await draft())
    assert next_item.json()["listings"][0]["offer_id"] == "TS-MC_0043"
    empty_id = await draft()
    assert (await assign(empty_id)).status_code == 409
    empty = await client.get(f"/api/items/{empty_id}")
    assert empty.json()["listings"][0]["offer_id"] is None


async def test_clone_copies_only_selected_content_and_starts_independent_dictionary_review(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    source = await edit(
        client, await create_draft(client, account_id),
        base_title="Записки", authors_json=["Александр Пушкин"],
        isbn_formatted="978-0-306-40615-7", price=204, weight_g=151,
        defect_notes="Помята обложка", extra_attributes_json={"4184": "9780306406157", "9236": "Печатная книга"},
    )
    uploaded = await upload(client, source["id"], picture())
    assert uploaded.status_code == 201, uploaded.text

    async with db_env[1].begin() as session:
        item = await session.get(Item, source["id"])
        item.field_meta_json = {
            **item.field_meta_json, "dictionaries": {"status": "green"},
            "dictionary_manual_choices": {"105": [{"dictionary_value_id": 567390}]},
        }

    path = f"/api/items/{source['id']}/clone"
    default = await client.post(path, json={"account_id": account_id})
    assert default.status_code == 201, default.text
    cloned = default.json()
    assert cloned["id"] != source["id"]
    assert cloned["workflow_status"] == "draft"
    assert cloned["book_details"]["authors_json"] == ["Александр Пушкин"]
    assert cloned["weight_g"] == 151
    assert cloned["extra_attributes_json"] == {"9236": "Печатная книга"}
    assert cloned["book_details"]["isbn_clean"] is None
    assert cloned["book_details"]["isbn_formatted"] is None
    assert cloned["price"] is None and cloned["old_price"] is None
    assert cloned["base_title"] is None and cloned["defect_notes"] is None
    assert cloned["photos"] == [] and cloned["photos_hash"] == ""
    listing, = cloned["listings"]
    assert listing["account_id"] == account_id and listing["ozon_status"] == "draft"
    assert listing["offer_id"] is None and listing["ozon_product_id"] is None
    assert "dictionaries" not in cloned["field_meta_json"]
    assert "dictionary_manual_choices" not in cloned["field_meta_json"]

    selected = {
        "account_id": account_id,
        "copy_fields": ["base_title", "price", "defect_notes"],
        "draft_id": str(uuid4()),
    }
    created = await client.post(path, json=selected)
    assert created.status_code == 201, created.text
    chosen = created.json()
    assert chosen["base_title"] == "Записки" and chosen["price"] == 204
    assert chosen["defect_notes"] == "Помята обложка"
    assert chosen["weight_g"] is None and chosen["book_details"] is None
    repeat = await client.post(path, json=selected)
    assert repeat.status_code == 201 and repeat.json() == chosen
    for excluded in ("isbn_clean", "isbn_formatted", "photos", "offer_id"):
        reply = await client.post(path, json={"account_id": account_id, "copy_fields": [excluded]})
        assert reply.status_code == 422, reply.text


@pytest.mark.parametrize(
    ("copy_defects", "legacy"),
    [(False, False), (True, False), (False, True)],
    ids=["title-only", "title-and-defects", "legacy-title"],
)
async def test_clone_rebuilds_title_from_copied_defects(studio, db_env, copy_defects, legacy):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    draft = await create_draft(client, account_id)
    suffix = "(следы хранения)" if legacy else "(дефект)"
    async with db_env[1].begin() as session:
        listing = await session.scalar(select(OzonListing).where(OzonListing.item_id == draft["id"]))
        listing.offer_id = "TSBK00001"
        if legacy:
            profile = await session.scalar(select(CategoryProfile).where(CategoryProfile.category_code == "BK"))
            profile.title_rules_json = {"defect_suffix": suffix}

    source = await edit(
        client, draft,
        **({"title": f"Летопись {suffix}"} if legacy else {"base_title": "Летопись"}),
        authors_json=["Александр Пушкин"], isbn_formatted="978-0-306-40615-7",
        extra_attributes_json={"4184": "9780306406157"},
        defect_chips_json=["Пятно"], defect_notes="Помята обложка",
    )
    assert source["title"] == f"Летопись {suffix}"
    assert source["base_title"] == (None if legacy else "Летопись")
    assert source["has_defect"] is True
    assert source["book_details"]["isbn_clean"] == "9780306406157"
    assert source["listings"][0]["offer_id"] == "TSBK00001"
    uploaded = await upload(client, source["id"], picture())
    assert uploaded.status_code == 201, uploaded.text

    fields = ["base_title", "title", "authors_json", "extra_attributes_json"]
    if copy_defects:
        fields.extend(["defect_chips_json", "defect_notes", "has_defect"])
    response = await client.post(
        f"/api/items/{source['id']}/clone", json={"account_id": account_id, "copy_fields": fields},
    )
    assert response.status_code == 201, response.text
    cloned = response.json()
    assert cloned["has_defect"] is copy_defects
    assert cloned["title"] == (f"Летопись {suffix}" if copy_defects else "Летопись")
    assert cloned["base_title"] == "Летопись"
    assert "title" not in cloned["manual_locks_json"]
    assert cloned["defect_chips_json"] == (["Пятно"] if copy_defects else [])
    assert cloned["defect_notes"] == ("Помята обложка" if copy_defects else None)
    assert cloned["photos"] == [] and cloned["photos_hash"] == ""
    assert cloned["book_details"]["isbn_clean"] is None
    assert cloned["book_details"]["isbn_formatted"] is None
    assert "4184" not in cloned["extra_attributes_json"]
    assert cloned["listings"][0]["offer_id"] is None

    updated = await edit(
        client, cloned, defect_chips_json=[], defect_notes=None if copy_defects else "Надрыв",
    )
    assert updated["has_defect"] is not copy_defects
    assert updated["title"] == ("Летопись" if copy_defects else f"Летопись {suffix}")
    assert updated["base_title"] == "Летопись"
    assert "title" not in updated["manual_locks_json"]


async def test_prepare_restore_moves_local_inputs_once_and_preserves_ozon_binding(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    source = await edit(client, await create_draft(client, account_id), price=304, defect_notes="Надрыв")
    uploaded = await upload(client, source["id"], picture())
    assert uploaded.status_code == 201, uploaded.text
    photo = uploaded.json()

    async with db_env[1].begin() as session:
        archived = Item(
            title="Из архива", price=404, old_price=609, workflow_status="archived",
            manual_locks_json=["old_price"],
            listings=[OzonListing(account_id=account_id, ozon_status="archived", ozon_product_id=123, offer_id="LEGACY")],
            photos=[ItemPhoto(remote_url="https://ir.ozone.ru/cover.jpg", photo_role="ozon_remote", is_cover=True)],
        )
        session.add(archived)
        active = await create_item_with_listing(
            session, account_id=account_id, ozon_product_id=456, ozon_status="active", commit=False,
        )
        await session.flush()
        target_id, active_id = archived.id, active.id

    path = f"/api/items/{source['id']}/prepare-restore"
    body = {"account_id": account_id, "target_item_id": target_id, "base_version": source["version"]}
    stale = await client.post(path, json=body)
    assert stale.status_code == 409, stale.text
    fresh = (await client.get(f"/api/items/{source['id']}")).json()
    body["base_version"] = fresh["version"]
    invalid = await client.post(path, json={**body, "target_item_id": active_id})
    assert invalid.status_code == 409, invalid.text

    response = await client.post(path, json=body)
    assert response.status_code == 200, response.text
    restored = response.json()
    assert restored["id"] == target_id and restored["workflow_status"] == "review"
    assert restored["price"] == 304 and restored["old_price"] == 380
    assert "old_price" not in restored["manual_locks_json"]
    assert restored["defect_notes"] == "Надрыв" and restored["has_defect"]
    assert restored["title"] == "Из архива (дефект)"
    assert restored["dimensions_include_packaging"] is True
    assert restored["review_confirmed"] is False
    listing, = restored["listings"]
    assert (listing["offer_id"], listing["ozon_product_id"], listing["ozon_status"]) == ("LEGACY", 123, "archived")
    local, = [entry for entry in restored["photos"] if entry["id"] == photo["id"]]
    assert local["item_id"] == target_id and local["thumb_path"] == photo["thumb_path"]
    assert any(entry["remote_url"] == "https://ir.ozone.ru/cover.jpg" for entry in restored["photos"])
    assert restored["field_meta_json"]["restoration"]["source_item_id"] == source["id"]
    for field in ("price", "defect_notes", "title", "annotation_final"):
        assert restored["field_meta_json"][field]["status"] == "yellow"
    assert (await client.get(f"/api/items/{source['id']}")).status_code == 404
    repeated = await client.post(path, json=body)
    assert repeated.status_code == 200 and repeated.json() == restored
    recovery = await client.post(f"/api/items/{source['id']}/restore-deleted", params={"account_id": account_id})
    assert recovery.status_code == 409


async def test_shift_filters_and_trash_are_account_scoped_and_catalog_uses_authenticated_cover(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    draft = await edit(client, await create_draft(client, account_id), base_title="Обложка черновика")
    upload_response = await upload(client, draft["id"], picture())
    assert upload_response.status_code == 201, upload_response.text
    cover = upload_response.json()
    deleted = await create_draft(client, account_id)
    async with db_env[1].begin() as session:
        other = OzonAccount(
            code="MN", name="Другой кабинет", is_test=False,
            client_id_env="OZON_MAIN_CLIENT_ID", api_key_env="OZON_MAIN_API_KEY",
        )
        session.add(other)
        await session.flush()
        other_id = other.id
        foreign = await create_item_with_listing(
            session, account_id=other_id, title="Другое", commit=False,
        )
        needs_photos = await create_item_with_listing(
            session, account_id=account_id, workflow_status="ozon_needs_photos",
            ozon_product_id=123, offer_id="LEGACY", ozon_status="active", commit=False,
        )
        needs_photos.updated_at = utcnow() - timedelta(days=2)
        foreign_id, needs_photos_id = foreign.id, needs_photos.id
    deleted_path = f"/api/items/{deleted['id']}"
    assert (await client.delete(deleted_path)).status_code == 204
    assert (await client.delete(f"/api/items/{foreign_id}")).status_code == 204

    async def ids_for(shift_filter, **params):
        response = await client.get(
            "/api/items", params={"account_id": account_id, "shift_filter": shift_filter, **params},
        )
        assert response.is_success, response.text
        return {row["id"] for row in response.json()}

    assert await ids_for("today", since=(utcnow() - timedelta(days=1)).isoformat()) == {draft["id"]}
    assert await ids_for("today") == {draft["id"]}
    assert await ids_for("attention") == {draft["id"]}
    assert await ids_for("photos") == {needs_photos_id}
    assert await ids_for("trash") == {deleted["id"]}
    assert (await client.post(f"{deleted_path}/restore-deleted", params={"account_id": other_id})).status_code == 409
    recovered = await client.post(f"{deleted_path}/restore-deleted", params={"account_id": account_id})
    assert recovered.status_code == 200 and recovered.json()["deleted_at"] is None
    assert await ids_for("trash") == set()
    assert await ids_for("attention") == {draft["id"], deleted["id"]}

    catalog = await client.get("/api/catalog", params={"account_id": account_id, "q": "Обложка черновика"})
    assert catalog.is_success, catalog.text
    catalog_card, = catalog.json()
    assert catalog_card["id"] == draft["id"]
    url = catalog_card["cover_url"]
    assert url == f"/api/photos/{cover['id']}/file/thumb"
    image = await client.get(url)
    assert image.status_code == 200 and image.headers["content-type"] == "image/jpeg"
    assert (await client.post("/api/auth/logout")).status_code == 204
    assert (await client.get(url)).status_code == 401


async def test_quarantine_uses_ozon_availability_reason_and_survives_partial_observation(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    factory = db_env[1]
    fixture = PROJECT_ROOT / "docs" / "ozon-samples" / "05b_old_price_over_400_and_external_img.json"
    snapshot = json.loads(fixture.read_text(encoding="utf-8"))["tsbk99003r_settled_snapshot"]
    assert any(reason["id"] == 17 for row in snapshot["availabilities"] for reason in row["reasons"])

    context = JobExecutionContext(
        job_id=1, job_type="ozon_catalog_sync", item_id=None, account_id=account_id,
        triggered_by_user_id=user_id, payload={}, attempts=1, session_factory=factory,
        settings=settings, is_cancelled=lambda: asyncio.sleep(0, result=False),
    )
    async with factory() as session:
        profile = await session.get(CategoryProfile, "BK")

    async def observe(info):
        product = CatalogProduct(product_id=info["id"], listed={}, info=info, details={})
        outcome = CatalogSyncResult()
        await batches.save_products(context, [product], {"BK": profile}, {}, {}, outcome)
        assert outcome.added + outcome.refreshed == 1
        response = await client.get("/api/items", params={"account_id": account_id})
        assert response.is_success, response.text
        card, = response.json()
        listing, = card["listings"]
        return listing["price_quarantine"]

    assert await observe(snapshot) is True
    availability = snapshot.pop("availabilities")
    assert await observe(snapshot) is True
    snapshot["availabilities"] = [{"reasons": 17}]
    assert await observe(snapshot) is True
    snapshot["availabilities"] = [
        {**row, "reasons": [reason for reason in row["reasons"] if reason["id"] != 17]}
        for row in availability
    ]
    assert await observe(snapshot) is False


async def test_manual_content_edits_mark_only_existing_ozon_cards_as_unpublished(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    draft = await edit(client, await create_draft(client, account_id), base_title="Ручной черновик")
    assert not draft["field_meta_json"].get("has_unpublished_changes")

    async with db_env[1].begin() as session:
        pushed = await create_item_with_listing(
            session, account_id=account_id, title="Отправлена", workflow_status="ready",
            ozon_product_id=123, offer_id="LEGACY", ozon_status="active", commit=False,
        )
        pushed_id = pushed.id

    response = await client.get(f"/api/items/{pushed_id}")
    assert response.is_success, response.text
    control = await edit(client, response.json(), review_confirmed=True)
    assert not control["field_meta_json"].get("has_unpublished_changes")
    changed = await edit(client, control, title="Уточнённое название")
    assert changed["field_meta_json"]["has_unpublished_changes"] is True
    assert changed["listings"][0]["ozon_product_id"] == 123


async def test_category_switch_clears_previous_pair_override_and_keeps_explicit_new_subtype(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    fixtures = PROJECT_ROOT / "docs" / "ozon-samples"

    def target(code):
        response = json.loads((fixtures / f"01_attributes_{code}.json").read_text(encoding="utf-8"))
        return {"ozon_category_id": response["description_category_id"], "ozon_type_id": response["type_id"]}

    async with db_env[1].begin() as session:
        session.add(CategoryProfile(
            category_code="CD", sku_code="CD", display_name="Диски", **target("CD"),
            subtype_profiles_json={"CD_film": target("CD_film")},
        ))
    draft = await create_draft(client, account_id)
    modern = target("BK_modern")
    initial = await edit(client, draft, extra_attributes_json={
        "edition_epoch": f"{modern['ozon_category_id']}:{modern['ozon_type_id']}",
        "subtype": "CD_film",
        "9236": "Печатная книга",
    })
    disks = await edit(client, initial, category_code="CD", **{"extra_attributes_json.subtype": "CD_film"})
    assert disks["extra_attributes_json"] == {"subtype": "CD_film", "9236": "Печатная книга"}
    assert "extra_attributes_json.edition_epoch" not in disks["manual_locks_json"]

    books = await edit(client, disks, category_code="BK")
    assert books["extra_attributes_json"] == {"9236": "Печатная книга"}
    assert "extra_attributes_json.subtype" not in books["manual_locks_json"]


async def test_shift_today_excludes_ozon_import_and_resync_and_preserves_order(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    factory = db_env[1]
    context = JobExecutionContext(
        job_id=1, job_type="ozon_catalog_sync", item_id=None, account_id=account_id,
        triggered_by_user_id=user_id, payload={}, attempts=1, session_factory=factory,
        settings=settings, is_cancelled=lambda: asyncio.sleep(0, result=False),
    )
    async with factory() as session:
        profile = await session.get(CategoryProfile, "BK")

    async def sync_products(*products: CatalogProduct) -> CatalogSyncResult:
        outcome = CatalogSyncResult()
        await batches.save_products(context, list(products), {"BK": profile}, {}, {}, outcome)
        return outcome

    def ozon_product(product_id: int, offer_id: str, title: str, *, archived: bool = False, images: list[str] | None = None):
        pics = images if images is not None else ["https://ir.ozone.ru/a.jpg", "https://ir.ozone.ru/b.jpg"]
        return CatalogProduct(
            product_id=product_id,
            listed={"product_id": product_id, "offer_id": offer_id, "archived": archived},
            info={
                "id": product_id, "offer_id": offer_id, "name": title, "is_archived": archived,
                "price": "504.00", "currency_code": "RUB",
                "primary_image": pics[:1], "images": pics[1:],
            },
            details={"id": product_id, "offer_id": offer_id, "name": title, "attributes": []},
        )

    # 1. Initial import of active, needs-photos, and archived Ozon cards
    first = await sync_products(
        ozon_product(9001, "IMP001", "Импорт активная"),
        ozon_product(9002, "IMP002", "Импорт без фото", images=["https://ir.ozone.ru/only-template.jpg"]),
        ozon_product(9003, "IMP003", "Импорт архив", archived=True),
    )
    assert first.added == 3

    today = await client.get("/api/items", params={"account_id": account_id, "shift_filter": "today"})
    assert today.is_success, today.text
    assert today.json() == []

    # Imported cards are still visible in Catalog and in the Photos tab
    catalog = await client.get("/api/catalog", params={"account_id": account_id})
    assert catalog.is_success and len(catalog.json()) == 3
    photos_tab = await client.get("/api/items", params={"account_id": account_id, "shift_filter": "photos"})
    assert photos_tab.is_success and [row["title"] for row in photos_tab.json()] == ["Импорт без фото"]

    # 2. Repeated Ozon sync updates workflow_status & updated_at on imported card -> still not in Today
    resync = await sync_products(
        ozon_product(9002, "IMP002", "Импорт без фото", images=["https://ir.ozone.ru/only-template.jpg", "https://ir.ozone.ru/live.jpg"]),
    )
    assert resync.refreshed == 1
    today_after_resync = await client.get("/api/items", params={"account_id": account_id, "shift_filter": "today"})
    assert today_after_resync.is_success and today_after_resync.json() == []

    # 3. Card worked on 2 days ago and refreshed by Ozon sync today keeps its old shift_activity_at
    app_tz = ZoneInfo(settings.app_timezone)
    shift_start = datetime.combine(
        items_api.utcnow().astimezone(app_tz).date(), time.min, app_tz,
    ).astimezone(UTC)
    yesterday_t = shift_start - timedelta(days=2)
    async with factory.begin() as session:
        old_item = await create_item_with_listing(
            session, account_id=account_id, title="Позавчерашняя", workflow_status="ozon_needs_photos",
            ozon_product_id=9004, offer_id="TSBK00010", ozon_status="active", commit=False,
        )
        old_item.shift_activity_at = yesterday_t
        old_item.updated_at = yesterday_t
        old_id = old_item.id

    resync_old = await sync_products(
        ozon_product(9004, "TSBK00010", "Позавчерашняя", images=["https://ir.ozone.ru/t.jpg", "https://ir.ozone.ru/live2.jpg"]),
    )
    assert resync_old.refreshed == 1
    old_view = (await client.get(f"/api/items/{old_id}")).json()
    assert old_view["workflow_status"] == "ready"
    assert (await client.get("/api/items", params={"account_id": account_id, "shift_filter": "today"})).json() == []

    # 4. Ordering in Today uses shift_activity_at DESC even if Ozon sync bumps updated_at on an older card
    #    Anchor both timestamps to today's local shift start so the check never crosses midnight.
    t_first = shift_start
    t_second = shift_start + timedelta(seconds=1)
    async with factory.begin() as session:
        card_a = await create_item_with_listing(
            session, account_id=account_id, title="Сделана раньше", workflow_status="ozon_needs_photos",
            ozon_product_id=9005, offer_id="TSBK00011", ozon_status="active", commit=False,
        )
        card_a.shift_activity_at = t_first
        card_a.updated_at = t_first
        card_b = await create_item_with_listing(
            session, account_id=account_id, title="Сделана позже", workflow_status="draft",
            ozon_status="draft", commit=False,
        )
        card_b.shift_activity_at = t_second
        card_b.updated_at = t_second
        card_a_id, card_b_id = card_a.id, card_b.id

    await sync_products(
        ozon_product(9005, "TSBK00011", "Сделана раньше", images=["https://ir.ozone.ru/t.jpg", "https://ir.ozone.ru/live3.jpg"]),
    )
    card_a_view = (await client.get(f"/api/items/{card_a_id}")).json()
    assert card_a_view["workflow_status"] == "ready"
    assert datetime.fromisoformat(card_a_view["shift_activity_at"]) == t_first
    ordered = (await client.get("/api/items", params={"account_id": account_id, "shift_filter": "today"})).json()
    assert [row["id"] for row in ordered] == [card_b_id, card_a_id]

    # 5. Account isolation in Today
    async with factory.begin() as session:
        other = OzonAccount(
            code="MN", name="Другой магазин", is_test=False,
            client_id_env="OZON_MAIN_CLIENT_ID", api_key_env="OZON_MAIN_API_KEY",
        )
        session.add(other)
        await session.flush()
        other_id = other.id
    other_draft = await create_draft(client, other_id)
    assert [row["id"] for row in (await client.get("/api/items", params={"account_id": account_id, "shift_filter": "today"})).json()] == [card_b_id, card_a_id]
    assert [row["id"] for row in (await client.get("/api/items", params={"account_id": other_id, "shift_filter": "today"})).json()] == [other_draft["id"]]


async def test_shift_today_respects_local_midnight_boundary(studio, db_env, monkeypatch):
    """At 00:07 Europe/Moscow, activity before local midnight belongs to yesterday even when UTC date is still Dec 17."""
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    factory = db_env[1]

    moscow_tz = ZoneInfo("Europe/Moscow")
    monkeypatch.setattr(settings, "app_timezone", "Europe/Moscow")
    fixed_now_moscow = datetime(2026, 12, 18, 0, 7, 0, tzinfo=moscow_tz)
    fixed_now_utc = fixed_now_moscow.astimezone(UTC)  # 2026-12-17 21:07:00 UTC
    monkeypatch.setattr(items_api, "utcnow", lambda: fixed_now_utc)

    t_ten_min_ago = (fixed_now_moscow - timedelta(minutes=10)).astimezone(UTC)  # 23:57 yesterday (MSK)
    t_one_sec_before = datetime(2026, 12, 17, 23, 59, 59, tzinfo=moscow_tz).astimezone(UTC)
    t_exact_midnight = datetime(2026, 12, 18, 0, 0, 0, tzinfo=moscow_tz).astimezone(UTC)
    t_five_min_ago = (fixed_now_moscow - timedelta(minutes=5)).astimezone(UTC)  # 00:02 today (MSK)

    async with factory.begin() as session:
        before_10m = await create_item_with_listing(
            session, account_id=account_id, title="Вчера 23:57", workflow_status="ozon_needs_photos",
            ozon_product_id=9101, offer_id="TSBK09101", ozon_status="active", commit=False,
        )
        before_10m.shift_activity_at = t_ten_min_ago
        before_10m.updated_at = t_ten_min_ago

        before_1s = await create_item_with_listing(
            session, account_id=account_id, title="Вчера 23:59:59", workflow_status="draft",
            ozon_status="draft", commit=False,
        )
        before_1s.shift_activity_at = t_one_sec_before
        before_1s.updated_at = t_one_sec_before

        at_midnight = await create_item_with_listing(
            session, account_id=account_id, title="Сегодня 00:00:00", workflow_status="draft",
            ozon_status="draft", commit=False,
        )
        at_midnight.shift_activity_at = t_exact_midnight
        at_midnight.updated_at = t_exact_midnight

        after_midnight = await create_item_with_listing(
            session, account_id=account_id, title="Сегодня 00:02:00", workflow_status="draft",
            ozon_status="draft", commit=False,
        )
        after_midnight.shift_activity_at = t_five_min_ago
        after_midnight.updated_at = t_five_min_ago

        before_10m_id = before_10m.id
        before_1s_id = before_1s.id
        at_midnight_id = at_midnight.id
        after_midnight_id = after_midnight.id

    # Technical Ozon sync on the 23:57 card after midnight must not pull it into Today
    async with factory() as session:
        profile = await session.get(CategoryProfile, "BK")
    context = JobExecutionContext(
        job_id=2, job_type="ozon_catalog_sync", item_id=None, account_id=account_id,
        triggered_by_user_id=user_id, payload={}, attempts=1, session_factory=factory,
        settings=settings, is_cancelled=lambda: asyncio.sleep(0, result=False),
    )
    outcome = CatalogSyncResult()
    await batches.save_products(
        context,
        [CatalogProduct(
            product_id=9101,
            listed={"product_id": 9101, "offer_id": "TSBK09101", "archived": False},
            info={
                "id": 9101, "offer_id": "TSBK09101", "name": "Вчера 23:57", "is_archived": False,
                "price": "504.00", "currency_code": "RUB",
                "primary_image": ["https://ir.ozone.ru/a.jpg"], "images": ["https://ir.ozone.ru/b.jpg"],
            },
            details={"id": 9101, "offer_id": "TSBK09101", "name": "Вчера 23:57", "attributes": []},
        )],
        {"BK": profile}, {}, {}, outcome,
    )
    assert outcome.refreshed == 1

    # Default Today (since omitted -> 2026-12-18 00:00:00+03:00): only >= midnight, sorted DESC
    default_today = await client.get("/api/items", params={"account_id": account_id, "shift_filter": "today"})
    assert default_today.is_success, default_today.text
    assert [row["id"] for row in default_today.json()] == [after_midnight_id, at_midnight_id]

    # Explicit `since` before 23:57 includes all four in shift_activity_at DESC order
    earlier_since = datetime(2026, 12, 17, 23, 55, 0, tzinfo=moscow_tz).isoformat()
    expanded = await client.get(
        "/api/items",
        params={"account_id": account_id, "shift_filter": "today", "since": earlier_since},
    )
    assert expanded.is_success, expanded.text
    assert [row["id"] for row in expanded.json()] == [
        after_midnight_id, at_midnight_id, before_1s_id, before_10m_id,
    ]


async def test_shift_today_tracks_all_employee_activities_and_since_timezone(studio, db_env):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    factory = db_env[1]
    past = utcnow() - timedelta(days=3)

    async def today_ids(**params) -> set[str]:
        response = await client.get("/api/items", params={"account_id": account_id, "shift_filter": "today", **params})
        assert response.is_success, response.text
        return {row["id"] for row in response.json()}

    # Seed imported active, two imported archived, old draft for recognize, old draft for upload, old trashed item
    async with factory.begin() as session:
        imp_active = await create_item_with_listing(
            session, account_id=account_id, title="Импорт активная", workflow_status="ready",
            ozon_product_id=8001, offer_id="IMP8001", ozon_status="active", commit=False,
        )
        imp_viewed = await create_item_with_listing(
            session, account_id=account_id, title="Импорт только просмотр", workflow_status="ready",
            ozon_product_id=8004, offer_id="IMP8004", ozon_status="active", commit=False,
        )
        session.add(OzonCategoryAttribute(
            ozon_category_id=200001485, ozon_type_id=971445087, attribute_id=4180,
            name="Название", attr_type="String", is_required=True,
        ))
        imp_arch_review = await create_item_with_listing(
            session, account_id=account_id, title="Импорт архив 1", workflow_status="archived",
            ozon_product_id=8002, offer_id="IMP8002", ozon_status="archived", commit=False,
        )
        imp_arch_prepare = await create_item_with_listing(
            session, account_id=account_id, title="Импорт архив 2", workflow_status="archived",
            ozon_product_id=8003, offer_id="IMP8003", ozon_status="archived", commit=False,
        )
        old_recognize = await create_item_with_listing(
            session, account_id=account_id, title="Старый черновик ИИ", workflow_status="draft",
            ozon_status="draft", commit=False,
        )
        old_recognize.shift_activity_at = past
        old_recognize.updated_at = past

        old_upload = await create_item_with_listing(
            session, account_id=account_id, title="Старый черновик выгрузки", workflow_status="review",
            ozon_status="draft", commit=False,
        )
        old_upload.shift_activity_at = past
        old_upload.updated_at = past

        old_trashed = await create_item_with_listing(
            session, account_id=account_id, title="Старая в корзине", workflow_status="draft",
            ozon_status="draft", commit=False,
        )
        old_trashed.deleted_at = past
        old_trashed.shift_activity_at = past
        old_trashed.updated_at = past

        imp_active_id = imp_active.id
        imp_viewed_id = imp_viewed.id
        imp_arch_review_id = imp_arch_review.id
        imp_arch_prepare_id = imp_arch_prepare.id
        old_recognize_id = old_recognize.id
        old_upload_id = old_upload.id
        old_trashed_id = old_trashed.id

    # Initially nothing in Today; auto-resolve on opening an imported card does not pull it into Today
    assert await today_ids() == set()
    res_resp = await client.post(
        f"/api/dictionaries/{imp_viewed_id}/resolve", params={"account_id": account_id},
    )
    assert res_resp.status_code == 200, res_resp.text
    assert (await client.get(f"/api/items/{imp_viewed_id}")).json()["shift_activity_at"] is None
    assert await today_ids() == set()

    # 1. Create draft
    created = await create_draft(client, account_id)
    assert created["shift_activity_at"] is not None
    expected = {created["id"]}
    assert await today_ids() == expected

    # 2. Clone draft (even with empty copy_fields)
    clone_resp = await client.post(
        f"/api/items/{created['id']}/clone", json={"account_id": account_id, "copy_fields": []},
    )
    assert clone_resp.status_code == 201, clone_resp.text
    cloned = clone_resp.json()
    expected.add(cloned["id"])
    assert await today_ids() == expected

    # 3. PATCH edit on an imported active card pulls it into Today
    imp_view = (await client.get(f"/api/items/{imp_active_id}")).json()
    assert imp_view["shift_activity_at"] is None
    patched = await edit(client, imp_view, title="Импорт активная (уточнена)")
    assert patched["shift_activity_at"] is not None
    expected.add(imp_active_id)
    assert await today_ids() == expected

    # 4. Recognition start on an old draft pulls it into Today
    rec_resp = await client.post(
        f"/api/items/{old_recognize_id}/recognize",
        params={"expected_account_id": account_id, "mode": "annotation"},
    )
    assert rec_resp.status_code == 202, rec_resp.text
    expected.add(old_recognize_id)
    assert await today_ids() == expected

    # 5. Enqueue upload on an old card pulls it into Today
    up_resp = await client.post(
        "/api/uploads", json={"account_id": account_id, "item_ids": [old_upload_id], "action": "upload"},
    )
    assert up_resp.status_code == 202, up_resp.text
    expected.add(old_upload_id)
    assert await today_ids() == expected

    # 6. Direct archive review (/api/uploads/{id}/review) pulls archived card into Today
    rev_resp = await client.post(f"/api/uploads/{imp_arch_review_id}/review", params={"account_id": account_id})
    assert rev_resp.status_code == 200, rev_resp.text
    expected.add(imp_arch_review_id)
    assert await today_ids() == expected

    # 7. prepare-restore moves draft into archived target (target enters Today, absorbed draft enters Trash)
    prep_source = await edit(client, await create_draft(client, account_id), price=304)
    prep_resp = await client.post(
        f"/api/items/{prep_source['id']}/prepare-restore",
        json={"account_id": account_id, "target_item_id": imp_arch_prepare_id, "base_version": prep_source["version"]},
    )
    assert prep_resp.status_code == 200, prep_resp.text
    expected.add(imp_arch_prepare_id)
    assert await today_ids() == expected

    # 8. Restore from Trash pulls restored card into Today
    rest_resp = await client.post(f"/api/items/{old_trashed_id}/restore-deleted", params={"account_id": account_id})
    assert rest_resp.status_code == 200, rest_resp.text
    expected.add(old_trashed_id)
    assert await today_ids() == expected

    # 9. `since` validation and timezone handling
    naive_resp = await client.get(
        "/api/items", params={"account_id": account_id, "shift_filter": "today", "since": "2026-12-18T00:00:00"},
    )
    assert naive_resp.status_code == 422

    # Pin two known UTC timestamps and query with a non-UTC offset (+03:00)
    boundary_utc = utcnow() - timedelta(hours=1)
    async with factory.begin() as session:
        earlier = await session.get(Item, created["id"])
        later = await session.get(Item, cloned["id"])
        earlier.shift_activity_at = boundary_utc - timedelta(minutes=1)
        later.shift_activity_at = boundary_utc + timedelta(minutes=1)
    tz_plus3 = timezone(timedelta(hours=3))
    since_plus3 = boundary_utc.astimezone(tz_plus3).isoformat()
    filtered = await today_ids(since=since_plus3)
    assert cloned["id"] in filtered
    assert created["id"] not in filtered
