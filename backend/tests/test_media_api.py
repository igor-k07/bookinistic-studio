"""Media and draft API integration tests against the isolated test cabinet."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from backend.config import Settings
from backend.db.models import BookDetails, CategoryProfile, Item, ItemPhoto, OzonAccount, OzonListing
from backend.main import create_app
from backend.services import media
from backend.services.item_patch import apply_worker_fields
from backend.tests.factories import DbEnv, seed_test_account_and_bk_profile


@pytest.fixture()
async def studio(db_env: DbEnv, tmp_path: Path) -> AsyncIterator[tuple[AsyncClient, Settings, int, int]]:
    _, factory, db_path = db_env
    async with factory() as session:
        user, account, profile = await seed_test_account_and_bk_profile(session)
        user_id, account_id = user.id, account.id
        profile.annotation_template = "{annotation_plot}\r\nСостояние: {defects}"
        await session.commit()

    pin = secrets.token_hex(4)
    env_file = tmp_path / ".env"
    env_file.write_text(f"APP_PIN={pin}\n", encoding="utf-8")
    settings = Settings(
        _env_file=env_file,
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        data_dir=tmp_path / "studio",
    )
    app = create_app(settings=settings)
    staging = settings.data_dir / "tmp_uploads" / "photo-interrupted"
    staging.mkdir(parents=True)
    (staging / "incoming").write_bytes(b"partial")
    async with app.router.lifespan_context(app):
        # Queue and media tests inspect queued jobs before dispatch.
        await app.state.worker.stop()
        assert not staging.exists()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            yield client, settings, user_id, account_id


async def login(client: AsyncClient, settings: Settings, user_id: int) -> None:
    result = await client.post("/api/auth/login", json={"pin": settings.app_pin, "user_id": user_id})
    assert result.status_code == 200, result.text


async def create_draft(client: AsyncClient, account_id: int) -> dict:
    response = await client.post("/api/items", json={"account_id": account_id})
    assert response.status_code == 201, response.text
    return response.json()


def picture(
    color: str = "red", *, size: tuple[int, int] = (32, 24), orientation: int | None = None,
    image_format: str = "JPEG",
) -> bytes:
    output = BytesIO()
    with Image.new("RGB", size, color) as image:
        exif = image.getexif()
        if orientation is not None:
            exif[274] = orientation
            exif[36867] = "2026:12:07 10:11:12"
            exif[36881] = "+05:00"
        image.save(output, format=image_format, exif=exif.tobytes())
    return output.getvalue()


async def upload(client: AsyncClient, item_id: str, data: bytes):
    return await client.post(
        f"/api/items/{item_id}/photos", files={"file": ("iphone.bin", data, "application/octet-stream")},
    )


@pytest.mark.parametrize("image_format", ["JPEG", "HEIF"])
async def test_upload_exif_rotation_jpeg_variants_and_concurrent_dedup(studio, image_format):
    client, settings, user_id, account_id = studio
    assert (await client.post("/api/items", json={"account_id": account_id})).status_code == 401
    await login(client, settings, user_id)
    draft = await create_draft(client, account_id)
    assert draft["created_by"] == user_id
    assert draft["listings"] == [{
        "account_id": account_id, "ozon_status": "draft", "offer_id": None, "ozon_product_id": None,
        "price_quarantine": False, "restore_stage": "none", "pending_offer_id": None,
        "last_task_id": None, "can_poll": False, "publication_error": None, "error_field": None,
        "error_details": None, "publication_warning": None, "can_fallback": False, "observed_price": None,
    }]
    data = picture(size=(1800, 900), orientation=6, image_format=image_format)

    first, second = await asyncio.gather(upload(client, draft["id"], data), upload(client, draft["id"], data))
    assert sorted([first.status_code, second.status_code]) == [200, 201], (first.text, second.text)
    photo = first.json()
    assert second.json() == photo
    assert photo["is_cover"] is True
    assert photo["sha256"] == hashlib.sha256(data).hexdigest()
    assert photo["taken_at"] == "2026-12-07T05:11:12Z"

    for field, name, size in (
        ("local_path", "orig.jpg", (900, 1800)),
        ("thumb_path", "thumb.jpg", (200, 400)),
        ("ai_path", "ai.jpg", (800, 1600)),
    ):
        path = Path(photo[field])
        assert path.parts[0] == "uploads"
        assert path.parts[2:] == (photo["id"], name)
        assert not path.is_absolute() and "\\" not in photo[field]
        with Image.open(settings.data_dir / path) as saved:
            assert saved.format == "JPEG"
            assert saved.size == size
            assert saved.getexif().get(274) is None

    assert list((settings.data_dir / "tmp_uploads").iterdir()) == []
    detail = (await client.get(f"/api/items/{draft['id']}")).json()
    assert detail["photos"] == [photo]
    assert detail["photos_hash"] == hashlib.sha256(photo["sha256"].encode("ascii")).hexdigest()
    preview_url = f"/api/photos/{photo['id']}/file/thumb"
    preview = await client.get(preview_url)
    assert preview.status_code == 200 and preview.headers["content-type"] == "image/jpeg"
    assert (await client.post("/api/auth/logout")).status_code == 204
    assert (await client.get(preview_url)).status_code == 401


async def test_move_and_remove_photo_cancel_only_stale_jobs_and_keep_files_until_delete(studio, db_env):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    source = (await create_draft(client, account_id))["id"]
    target = (await create_draft(client, account_id))["id"]
    cover = (await upload(client, source, picture())).json()
    backup = (await upload(client, source, picture("green"))).json()
    target_cover = (await upload(client, target, picture("blue"))).json()

    queued = {}
    for item_id in (source, target):
        path = f"/api/items/{item_id}/recognize"
        a, b = await asyncio.gather(client.post(path), client.post(path))
        assert a.status_code == b.status_code == 202
        job = queued[item_id] = a.json()
        assert job == b.json()
        assert job["triggered_by_user_id"] == user_id
        assert job["account_id"] == account_id
        assert job["status"] == "queued"
        view = (await client.get(f"/api/items/{item_id}")).json()
        assert view["workflow_status"] == "recognizing"
        assert job["payload_json"]["photos_hash"] == view["photos_hash"]

    photo_url = f"/api/photos/{cover['id']}"
    files = [settings.data_dir / cover[field] for field in ("local_path", "thumb_path", "ai_path")]
    stamps = [path.stat().st_mtime_ns for path in files]
    moved = await client.post(f"{photo_url}/move", json={"target_item_id": target})
    assert moved.status_code == 200, moved.text
    assert moved.json()["item_id"] == target
    assert moved.json()["is_cover"] is False
    assert [path.stat().st_mtime_ns for path in files] == stamps

    for item_id, expected_cover in ((source, backup), (target, target_cover)):
        after = (await client.get(f"/api/items/{item_id}")).json()
        assert [p["id"] for p in after["photos"] if p["is_cover"]] == [expected_cover["id"]]
        former = queued[item_id]
        assert after["photos_hash"] != former["payload_json"]["photos_hash"]
        assert after["workflow_status"] == "draft"
        assert (await client.get(f"/api/jobs/{former['id']}")).json()["status"] == "cancelled"
    async with factory() as session:
        stale = await apply_worker_fields(
            session, source, worker_fields={"annotation_plot": "Устаревший результат"},
            expected_photos_hash=queued[source]["payload_json"]["photos_hash"],
        )
    assert stale.discard_reason == "stale_photos_hash"

    # Returning the photo restores the exact hash but cannot revive a cancelled job.
    assert (await client.post(f"{photo_url}/move", json={"target_item_id": source})).status_code == 200
    before = (await client.get(f"/api/items/{source}")).json()
    assert before["photos_hash"] == queued[source]["payload_json"]["photos_hash"]
    async with factory() as session:
        cancelled = await apply_worker_fields(
            session, source, worker_fields={"annotation_plot": "Отменённый результат"},
            recognition_job_id=queued[source]["id"],
        )
    assert cancelled.discard_reason == "recognition_job_inactive"
    assert (await client.post(f"{photo_url}/move", json={"target_item_id": target})).status_code == 200

    job = (await client.post(f"/api/items/{target}/recognize")).json()
    picked = await client.put(f"{photo_url}/cover")
    assert picked.status_code == 200 and picked.json()["is_cover"] is True
    assert (await client.get(f"/api/jobs/{job['id']}")).json()["status"] == "queued"
    assert (await client.delete(photo_url)).status_code == 204
    assert all(not path.exists() for path in files)
    assert not files[0].parent.exists()
    assert (await client.get(f"/api/jobs/{job['id']}")).json()["status"] == "cancelled"
    view = (await client.get(f"/api/items/{target}")).json()
    assert [p["id"] for p in view["photos"] if p["is_cover"]] == [target_cover["id"]]


async def test_draft_creation_replays_the_same_id_and_never_resurrects_trash(studio):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    draft_id = str(uuid4())
    body = {"account_id": account_id, "draft_id": draft_id}
    path = f"/api/items/{draft_id}"

    responses = await asyncio.gather(*(client.post("/api/items", json=body) for _ in range(2)))
    assert [response.status_code for response in responses] == [201, 201]
    assert [response.json()["id"] for response in responses] == [draft_id, draft_id]
    saved = await client.patch(path, json={"base_version": 1, "dirty_fields": {"price": 314}})
    assert saved.status_code == 200
    replay = await client.post("/api/items", json=body)
    assert replay.status_code == 201 and replay.json()["price"] == 314

    assert (await client.delete(path)).status_code == 204
    assert (await client.post("/api/items", json=body)).status_code == 404
    assert (await client.get(path)).status_code == 404


async def test_stale_intake_cannot_change_a_transferred_draft(studio, db_env):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    async with factory() as session:
        target = OzonAccount(
            code="TT", name="Второй тестовый кабинет", is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID", api_key_env="OZON_TEST_API_KEY",
        )
        session.add(target)
        await session.flush()
        target_id = target.id
        await session.commit()

    await login(client, settings, user_id)
    body = {"account_id": account_id, "draft_id": str(uuid4())}
    draft = (await client.post("/api/items", json=body)).json()
    path = f"/api/items/{draft['id']}"
    photo = (await upload(client, draft["id"], picture())).json()
    assert (await client.post(f"{path}/transfer", json={"target_account_id": target_id})).status_code == 200
    query = {"expected_account_id": account_id}
    responses = [
        await client.post("/api/items", json=body),
        await client.patch(path, params=query, json={"base_version": draft["version"], "dirty_fields": {"price": 314}}),
        await client.post(f"{path}/recognize", params=query),
        await client.post(f"{path}/photos", params=query, files={"file": ("sample.jpg", picture("blue"))}),
        await client.put(f"/api/photos/{photo['id']}/cover", params=query),
        await client.delete(f"/api/photos/{photo['id']}", params=query),
    ]
    assert [response.status_code for response in responses] == [409] * len(responses)
    assert all(response.json()["detail"]["reason"] == "account_changed" for response in responses)
    detail = (await client.get(path)).json()
    assert detail["listings"][0]["account_id"] == target_id
    assert detail["price"] is None and [entry["id"] for entry in detail["photos"]] == [photo["id"]]


async def test_intake_move_creates_target_atomically_and_can_be_retried(studio):
    client, settings, user_id, account_id = studio
    await login(client, settings, user_id)
    source = (await create_draft(client, account_id))["id"]
    existing = (await create_draft(client, account_id))["id"]
    photo = (await upload(client, source, picture())).json()
    cover = (await upload(client, source, picture("green"))).json()
    path = f"/api/photos/{photo['id']}"
    params = {"expected_account_id": account_id, "expected_item_id": source}
    new_id = str(uuid4())
    body = {"target_item_id": new_id, "create_target": True}

    conflict = await client.post(f"{path}/move", params={**params, "expected_item_id": existing}, json=body)
    assert conflict.status_code == 409
    assert (await client.get(f"/api/items/{new_id}")).status_code == 404
    first = await client.post(f"{path}/move", params=params, json=body)
    retry = await client.post(f"{path}/move", params=params, json=body)
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json()
    assert first.json()["item_id"] == new_id and first.json()["is_cover"]
    target = (await client.get(f"/api/items/{new_id}")).json()
    assert target["created_by"] == user_id and target["listings"][0]["account_id"] == account_id
    after = (await client.get(f"/api/items/{source}")).json()
    assert after["photos"] == [{**cover, "is_cover": True}]

    assert (await client.delete(path, params=params)).status_code == 409
    assert (await client.post(
        f"{path}/move", params={**params, "expected_item_id": new_id}, json={"target_item_id": existing},
    )).status_code == 200
    drafts = await client.get("/api/items", params={"account_id": account_id, "draft_only": True})
    assert {row["id"] for row in drafts.json()} == {source, existing, new_id}
    assert (await client.get(f"/api/items/{existing}")).json()["photos"][0]["id"] == photo["id"]


async def test_invalid_images_limits_and_move_conflict_leave_card_unchanged(studio, db_env):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    source = (await create_draft(client, account_id))["id"]
    target = (await create_draft(client, account_id))["id"]
    assert (await client.post(f"/api/items/{source}/recognize")).status_code == 422
    assert (await upload(client, source, b"not a photo")).status_code == 422
    missing_upload = await upload(client, "00000000-0000-0000-0000-000000000000", picture())
    assert missing_upload.status_code == 404 and missing_upload.json()["detail"] == "Карточка не найдена"
    assert list((settings.data_dir / "tmp_uploads").iterdir()) == []

    data = picture()
    photo = (await upload(client, source, data)).json()
    assert (await upload(client, target, data)).status_code == 201
    async with factory() as session:
        profile = await session.get(CategoryProfile, "BK")
        profile.max_photos_single = 1
        await session.commit()

    assert (await upload(client, source, data)).status_code == 200
    assert (await upload(client, source, picture("blue"))).status_code == 409
    move = await client.post(f"/api/photos/{photo['id']}/move", json={"target_item_id": target})
    assert move.status_code == 409
    assert (await client.get(f"/api/items/{source}")).json()["photos"] == [photo]
    assert len(list((settings.data_dir / "uploads").rglob("orig.jpg"))) == 2


@pytest.mark.parametrize("legacy_objects", [False, True])
async def test_item_api_reads_both_book_people_formats(studio, db_env, legacy_objects):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    people = {
        field: [{"value": name, "dictionary_value_id": 10911922}] if legacy_objects else [name]
        for field, name in (
            ("authors_json", "Автор"),
            ("translators_json", "Переводчик"),
            ("illustrators_json", "Иллюстратор"),
        )
    }
    async with factory() as session:
        item = Item(
            category_code="BK", book_details=BookDetails(**people),
            listings=[OzonListing(account_id=account_id, ozon_status="draft")],
        )
        session.add(item)
        await session.commit()
        item_id, version = item.id, item.version

    path = f"/api/items/{item_id}"
    detail = await client.get(path)
    assert detail.status_code == 200, detail.text
    page = await client.get("/api/items", params={"account_id": account_id})
    assert page.status_code == 200, page.text
    assert page.json() == [detail.json()]
    edited = await client.patch(path, json={"base_version": version, "dirty_fields": {"pages": 128}})
    assert edited.status_code == 200, edited.text
    for payload in (detail.json(), edited.json()):
        assert {field: payload["book_details"][field] for field in people} == people


async def test_item_api_reads_and_edits_book_with_legacy_imported_year(studio, db_env):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    async with factory() as session:
        item = Item(
            category_code="BK", workflow_status="ready", book_details=BookDetails(year=19850, pages=320),
            listings=[OzonListing(account_id=account_id, ozon_status="active", ozon_product_id=123)],
        )
        session.add(item)
        await session.commit()
        item_id, version = item.id, item.version

    path = f"/api/items/{item_id}"
    detail = await client.get(path)
    assert detail.status_code == 200, detail.text
    assert detail.json()["book_details"]["year"] is None
    assert detail.json()["book_details"]["pages"] == 320
    page = await client.get("/api/items", params={"account_id": account_id, "limit": 1})
    assert page.status_code == 200, page.text
    assert page.json() == [detail.json()]

    edited = await client.patch(path, json={"base_version": version, "dirty_fields": {"pages": 321}})
    assert edited.status_code == 200, edited.text
    assert edited.json()["book_details"]["year"] is None
    assert edited.json()["book_details"]["pages"] == 321
    version = edited.json()["version"]

    async with factory() as session:
        assert (await session.get(BookDetails, item_id)).year == 19850

    invalid = await client.patch(path, json={"base_version": version, "dirty_fields": {"year": 10000}})
    assert invalid.status_code == 422, invalid.text
    saved = await client.patch(path, json={"base_version": version, "dirty_fields": {"year": 9999}})
    assert saved.status_code == 200, saved.text
    assert saved.json()["book_details"]["year"] == 9999
    assert saved.json()["book_details"]["pages"] == 321
    assert "year" in saved.json()["manual_locks_json"]


async def test_patch_archived_item_preserves_legacy_annotation_until_plot_edit(studio, db_env):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    legacy_annotation = "Старая аннотация Ozon\nПрежний текст магазина"
    async with factory() as session:
        item = Item(
            category_code="BK", workflow_status="archived", base_title="Книга", title="Книга",
            annotation_final=legacy_annotation,
            field_meta_json={"annotation_plot": {"status": "yellow", "legacy_ozon_annotation": True}},
            listings=[OzonListing(account_id=account_id, ozon_status="archived", ozon_product_id=123)],
        )
        session.add(item)
        await session.commit()
        item_id, version = item.id, item.version

    path = f"/api/items/{item_id}"
    edited = await client.patch(path, json={
        "base_version": version, "dirty_fields": {"defect_notes": "См. фото"},
    })
    assert edited.status_code == 200, edited.text
    saved = edited.json()
    assert saved["title"] == "Книга (дефект)"
    assert saved["defect_notes"] == "См. фото"
    assert saved["annotation_plot"] is None
    assert saved["annotation_final"] == legacy_annotation
    assert saved["field_meta_json"]["annotation_plot"]["legacy_ozon_annotation"] is True
    persisted = await client.get(path)
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["annotation_final"] == legacy_annotation

    edited = await client.patch(path, json={
        "base_version": saved["version"], "dirty_fields": {"annotation_plot": "Уточнённый сюжет"},
    })
    assert edited.status_code == 200, edited.text
    saved = edited.json()
    assert saved["annotation_final"] == "Уточнённый сюжет\nСостояние: См. фото"

    edited = await client.patch(path, json={
        "base_version": saved["version"], "dirty_fields": {"annotation_final": "Ручной текст"},
    })
    assert edited.status_code == 200, edited.text
    saved = edited.json()
    assert "annotation_final" in saved["manual_locks_json"]

    edited = await client.patch(path, json={
        "base_version": saved["version"], "dirty_fields": {"annotation_plot": None},
    })
    assert edited.status_code == 200, edited.text
    saved = edited.json()
    assert saved["annotation_plot"] is None
    assert saved["annotation_final"] == "Ручной текст"


async def test_patch_templates_existing_field_merge_transfer_and_soft_delete(studio, db_env):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    draft = await create_draft(client, account_id)
    path = f"/api/items/{draft['id']}"
    async with factory() as session:
        cabinet = OzonAccount(
            code="TT", name="Второй локальный кабинет", is_test=True,
            client_id_env="OZON_TEST_CLIENT_ID", api_key_env="OZON_TEST_API_KEY",
        )
        session.add(cabinet)
        await session.commit()
        target_account_id = cabinet.id
        await apply_worker_fields(
            session, draft["id"], worker_fields={"annotation_plot": "Сюжет", "year": 1960},
        )

    patch = await client.patch(path, json={
        "base_version": draft["version"],
        "dirty_fields": {
            "base_title": "Книга", "price": 504, "defect_chips_json": ["пятна"],
            "extra_attributes_json.100": ["данные"],
        },
    })
    assert patch.status_code == 200, patch.text
    saved = patch.json()
    assert saved["merged_over_newer_version"] is True
    assert saved["title"] == "Книга (дефект)"
    assert saved["annotation_final"] == "Сюжет\nСостояние: пятна"
    assert saved["book_details"]["year"] == 1960
    assert saved["price"] == 504
    assert saved["extra_attributes_json"] == {"100": ["данные"]}
    assert (await client.patch(path, json={
        "base_version": draft["version"], "dirty_fields": {"base_title": "Другое название"},
    })).status_code == 409
    for invalid in ({"price": -1}, {"width_mm": None, "is_bundle": None},
                    {"category_code": "INVALID"}, {"created_by": user_id}):
        assert (await client.patch(path, json={
            "base_version": saved["version"], "dirty_fields": invalid,
        })).status_code == 422

    photo = (await upload(client, draft["id"], picture())).json()
    job = (await client.post(f"{path}/recognize")).json()
    moved = await client.post(f"{path}/transfer", json={"target_account_id": target_account_id})
    assert moved.status_code == 200, moved.text
    assert moved.json()["listings"][0]["account_id"] == target_account_id
    assert (await client.get(f"/api/jobs/{job['id']}")).json()["status"] == "cancelled"
    assert (await client.get("/api/items", params={"account_id": account_id})).json() == []
    assert len((await client.get("/api/items", params={"account_id": target_account_id})).json()) == 1

    async with factory() as session:
        listing = await session.get(OzonListing, 1)
        listing.ozon_product_id = 123
        await session.commit()
    assert (await client.post(f"{path}/transfer", json={"target_account_id": account_id})).status_code == 409
    assert (await client.delete(path)).status_code == 204
    assert (await client.get(path)).status_code == 404
    assert (settings.data_dir / photo["local_path"]).is_file()
    async with factory() as session:
        stored = await session.get(Item, draft["id"])
        assert stored.deleted_at is not None and stored.price == 504
        assert await session.get(ItemPhoto, photo["id"]) is not None


async def test_interrupted_operations_reconcile_db_and_disk(studio, db_env, monkeypatch):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    draft = await create_draft(client, account_id)
    photo = (await upload(client, draft["id"], picture())).json()
    relative = Path(photo["local_path"]).parent
    original = settings.data_dir / relative / "orig.jpg"
    marker = media._mark_photo_write(settings.data_dir, relative)
    await media.recover_staged_uploads(factory, settings.data_dir)
    assert original.is_file() and not marker.exists()

    real_unlink = Path.unlink

    def simulate_windows_handle(path, *args, **kwargs):
        if path == original:
            raise PermissionError("open file handle")
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as mock:
        mock.setattr(Path, "unlink", simulate_windows_handle)
        assert (await client.delete(f"/api/photos/{photo['id']}")).status_code == 204
    assert original.is_file()
    await media.recover_staged_uploads(factory, settings.data_dir)
    assert not original.parent.exists()

    commit_failure = AsyncMock(side_effect=RuntimeError("commit failed"))
    async with factory() as session:
        monkeypatch.setattr(session, "commit", commit_failure)
        with pytest.raises(RuntimeError, match="commit failed"):
            await media.ingest_photo(
                session, settings.data_dir, item_id=draft["id"], stream=BytesIO(picture()),
                timezone=ZoneInfo(settings.app_timezone),
            )
    assert not list((settings.data_dir / "uploads").rglob("orig.jpg"))
    assert not list((settings.data_dir / "tmp_uploads").iterdir())


async def test_patch_and_worker_defect_warning_in_annotation(studio, db_env):
    client, settings, user_id, account_id = studio
    _, factory, _ = db_env
    await login(client, settings, user_id)
    warning = "ВНИМАНИЕ! КНИГА НЕ НОВАЯ. Имеются нюансы, см. дополнительные фото."
    async with factory() as session:
        profile = await session.get(CategoryProfile, "BK")
        profile.annotation_template = "{annotation_plot}\n\n{defect_warning}\n\nДоставка в плёнке."
        profile.annotation_defect_warning = warning
        await session.commit()

    draft = await create_draft(client, account_id)
    path = f"/api/items/{draft['id']}"

    # 1. Worker writes plot + arbitrary English AI defect chips -> auto-derives has_defect=True and inserts warning
    async with factory() as session:
        await apply_worker_fields(
            session,
            draft["id"],
            worker_fields={
                "base_title": "Мастер и Маргарита",
                "annotation_plot": "Классический роман.",
                "defect_chips_json": ["worn spine", "yellowed pages"],
            },
        )
    after_ai = (await client.get(path)).json()
    assert after_ai["has_defect"] is True
    assert after_ai["title"] == "Мастер и Маргарита (дефект)"
    assert after_ai["annotation_final"] == f"Классический роман.\n\n{warning}\n\nДоставка в плёнке."
    assert "worn spine" not in after_ai["annotation_final"]

    # 2. Toggling has_defect=False via PATCH removes warning cleanly without double blank lines
    cleared = await client.patch(path, json={
        "base_version": after_ai["version"],
        "dirty_fields": {"has_defect": False},
    })
    assert cleared.status_code == 200, cleared.text
    saved = cleared.json()
    assert saved["has_defect"] is False
    assert saved["title"] == "Мастер и Маргарита"
    assert saved["annotation_final"] == "Классический роман.\n\nДоставка в плёнке."
    assert "\n\n\n" not in saved["annotation_final"]

    # 3. Toggling has_defect=True via PATCH with empty chips/notes adds warning back
    re_enabled = await client.patch(path, json={
        "base_version": saved["version"],
        "dirty_fields": {"has_defect": True, "defect_chips_json": [], "defect_notes": None},
    })
    assert re_enabled.status_code == 200, re_enabled.text
    saved = re_enabled.json()
    assert saved["has_defect"] is True
    assert saved["annotation_final"] == f"Классический роман.\n\n{warning}\n\nДоставка в плёнке."

    # 4. Manual lock on annotation_final preserves custom text across has_defect toggle, unlock rebuilds it
    locked = await client.patch(path, json={
        "base_version": saved["version"],
        "dirty_fields": {"annotation_final": "Собственный текст"},
    })
    assert locked.status_code == 200, locked.text
    saved = locked.json()
    assert "annotation_final" in saved["manual_locks_json"]

    toggled_locked = await client.patch(path, json={
        "base_version": saved["version"],
        "dirty_fields": {"has_defect": False},
    })
    assert toggled_locked.status_code == 200, toggled_locked.text
    saved = toggled_locked.json()
    assert saved["annotation_final"] == "Собственный текст"

    unlocked = await client.patch(path, json={
        "base_version": saved["version"],
        "dirty_fields": {"has_defect": True},
        "unlock_fields": ["annotation_final"],
    })
    assert unlocked.status_code == 200, unlocked.text
    assert unlocked.json()["annotation_final"] == f"Классический роман.\n\n{warning}\n\nДоставка в плёнке."

    # 5. Legacy Ozon annotation stays protected when toggling has_defect via PATCH
    async with factory() as session:
        legacy = Item(
            category_code="BK", workflow_status="archived", base_title="Старая книга", title="Старая книга",
            annotation_final="Исходная аннотация с Ozon",
            field_meta_json={"annotation_plot": {"status": "yellow", "legacy_ozon_annotation": True}},
            listings=[OzonListing(account_id=account_id, ozon_status="archived", ozon_product_id=777)],
        )
        session.add(legacy)
        await session.commit()
        legacy_id, legacy_ver = legacy.id, legacy.version

    legacy_patch = await client.patch(f"/api/items/{legacy_id}", json={
        "base_version": legacy_ver,
        "dirty_fields": {"has_defect": True},
    })
    assert legacy_patch.status_code == 200, legacy_patch.text
    assert legacy_patch.json()["title"] == "Старая книга (дефект)"
    assert legacy_patch.json()["annotation_final"] == "Исходная аннотация с Ozon"

    # 6. Per-account override of annotation_defect_warning applies during PATCH rebuild
    override_warning = "Особое предупреждение этого кабинета."
    async with factory() as session:
        account = await session.get(OzonAccount, account_id)
        account.profile_overrides_json = {"BK": {"annotation_defect_warning": override_warning}}
        await session.commit()
    override_patch = await client.patch(path, json={
        "base_version": unlocked.json()["version"],
        "dirty_fields": {"annotation_plot": "Обновлённый сюжет."},
    })
    assert override_patch.status_code == 200, override_patch.text
    assert override_patch.json()["annotation_final"] == f"Обновлённый сюжет.\n\n{override_warning}\n\nДоставка в плёнке."
