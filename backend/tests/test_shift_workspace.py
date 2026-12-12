"""Integration coverage for the content manager's account-scoped workspace."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.config import PROJECT_ROOT
from backend.db.models import CategoryProfile, Item, ItemPhoto, OzonAccount, OzonListing, utcnow
from backend.services.ozon_sync import CatalogProduct, CatalogSyncResult, batches
from backend.services.worker import JobExecutionContext
from backend.tests.factories import create_item_with_listing
from backend.tests.test_media_api import create_draft, login, picture, studio, upload


async def edit(client, card, **fields):
    response = await client.patch(
        f"/api/items/{card['id']}", json={"base_version": card["version"], "dirty_fields": fields},
    )
    assert response.is_success, response.text
    return response.json()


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
